"""Read-only HTTP API for the local readings store (Sub-project 1) and
the signed-command endpoint (island mode SP1, Task 5).

The Sub-project 2 panel consumes the read endpoints.  Each read view
authorizes on an authenticated HA session OR a valid ``X-Island-Key``
header so the mobile app can read over the LAN without a full HA session.

The control endpoint (``SvitgridCommandsView``) uses the island key ONLY
(no HA session bypass) and additionally requires a valid admin ECDSA
signature over the command payload.

Auth logic (``_BaseView._authorize``):
- ``requires_auth = False`` removes HA's automatic middleware gate.
- ``_authorize`` fetches the island key from the keystore (stored at
  ``hass.data["svitgrid"]["keystore"]``) then delegates to
  ``island_request_authorized``, which accepts either an authenticated HA
  session *or* a matching ``X-Island-Key`` header.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from datetime import UTC, datetime

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from . import island_lan, local_pairing, signed_requests
from .api_client import async_integration_version
from .bms_lan import BMS_LAN_VIEWS
from .board_lan import BOARD_LAN_VIEWS
from .bundled_presets import list_bundled_presets
from .command_auth import verify_signed_command
from .const import (
    DOMAIN,
    INTEGRATION_COMMANDS,
    LEGACY_ISLAND_DEVICE_ID,
    MAX_INVERTERS,
    SET_CLOUD_INGEST_COMMAND,
)
from .edge_api import EDGE_VIEWS
from .entry_reload import update_entry_skipping_listener_reload
from .eybond_at.smg_settings import WINDOW_BASE
from .eybond_at.spi import SPI_MODEL
from .harvest.event_evaluator import is_event_in_window, is_quick_override
from .harvest.event_scheduler_loop import (
    REMOVAL_DELETE,
    REMOVAL_DISABLE,
    REMOVAL_KEY,
    request_removal,
    settle_removal,
)
from .harvest.read_now import find_triggers
from .hourly_energy import per_hour_deltas, to_local_hour_rows
from .island_auth import island_key_present_and_valid, island_request_authorized
from .island_lan import (
    ACTION_TRUST_KEY,
    ISLAND_LAN_VIEWS,
    accepts_event_metrics,
    revoke_signed_key,
    signed_lan_request,
    signed_write_freshness_error,
)
from .local_time import local_day_of, local_hour_index
from .operations_journal import (
    DEFAULT_LIMIT as DEFAULT_OPERATIONS_LIMIT,
)
from .operations_journal import (
    RETENTION_BY_SOURCE,
    SOURCE_INVERTER,
    now_iso,
    record_safely,
)
from .settings_sync import (
    SMG_IDENTITY_CONFLICT,
    find_edge_settings_snapshot,
    find_known_inverter,
    find_settings_snapshot,
    known_inverter_model_id,
    missing_snapshot_error,
    seed_onboarding_settings,
    settings_snapshot_response,
)
from .signing import compute_key_id, public_key_from_hex, verify_payload
from .telemetry_sensors import SvitgridTelemetryEntitiesView
from .tuya_lan import TUYA_LAN_VIEWS
from .zigbee_lan import ZIGBEE_LAN_VIEWS, rule_socket_switcher

_LOGGER = logging.getLogger(__name__)

_DEDUPE_TTL_S = 300  # 5 minutes


def _utc_now_iso() -> str:
    """The current instant as a UTC ISO string. Seam for tests to pin "now"."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hass_tz(request) -> str | None:
    """The household's configured timezone, or None if unset.

    This is the ONLY place the user's wall clock enters the read path; every
    day/hour a caller sees downstream is derived from it.
    """
    hass = request.app["hass"]
    return getattr(hass.config, "time_zone", None)


def _today(tz_name: str | None = None) -> str:
    """Today's calendar date in the household's timezone (UTC if unset)."""
    return local_day_of(_utc_now_iso(), tz_name)


def _current_month(tz_name: str | None = None) -> str:
    return _today(tz_name)[:7]


def _with_local_hour(rows: list[dict], tz_name: str | None) -> list[dict]:
    """Annotate intraday buckets with the LOCAL hour they belong to.

    The ``hour`` field stays the UTC bucket key (an absolute instant, and the
    wire contract the mobile bucket mapper relies on); ``localHour`` is the
    0-23 index the Day chart plots at. The panel used to derive that itself by
    slicing the UTC string, which drew every Kyiv household's solar curve
    three hours early.
    """
    out = []
    for row in rows:
        hour = row.get("hour")
        annotated = dict(row)
        if isinstance(hour, str):
            local_hour = local_hour_index(hour, tz_name)
            if local_hour is not None:
                annotated["localHour"] = local_hour
        out.append(annotated)
    return out


class _BaseView(HomeAssistantView):
    # Disable HA's automatic session-only gate; we enforce auth ourselves.
    requires_auth = False

    def __init__(self, store) -> None:
        self._store = store

    async def _authorize(self, request) -> bool:
        """Return True iff the request is authorised (HA session OR island key).

        The keystore is looked up from ``hass.data[DOMAIN]["keystore"]``.  If
        the keystore is absent (e.g. integration not yet fully set up), the
        island key path is disabled (``island_keys=[]``) and only an
        authenticated HA session grants access.
        """
        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        island_keys: list[str] = (
            await keystore.async_get_island_keys() if keystore is not None else []
        )
        return island_request_authorized(request, island_keys)


def _quick_journey_event(event: dict, now: datetime, tz: str) -> dict | None:
    """Expose only the dashboard fields of a current island override."""
    if not is_quick_override(event) or not event.get("enabled", True):
        return None
    state = event.get("executionState") or {}
    if state.get(REMOVAL_KEY) or not is_event_in_window(event["schedule"], now, tz):
        return None
    status = state.get("status", "idle")
    # A save confirms delivery to Home Assistant. The scheduler records
    # active only after the inverter's dispatcher succeeds.
    card = {
        "id": event["id"],
        "inverterId": event["inverterId"],
        "source": event["source"],
        "mode": event["mode"],
        "status": status,
    }
    if status == "active":
        card.update(stage="running", progress="confirmed")
    elif state.get("dispatchFailures"):
        error = state.get("lastCommandError") or {}
        card.update(stage="failed", progress="failed", result={"error": error.get("reason")})
    elif status == "idle":
        card.update(stage="starting", progress="delivered")
    else:
        return None
    target = (event.get("config") or {}).get("targetSoc")
    if event["mode"] == "battery_charge" and type(target) in (int, float) and 0 < target <= 100:
        card["driving"] = {"metric": "soc", "direction": "up", "target": target}
    return card


class SvitgridLiveView(_BaseView):
    url = "/api/svitgrid/live"
    name = "api:svitgrid:live"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        response = {"inverters": await self._store.live_snapshot()}
        event_store = request.app["hass"].data.get(DOMAIN, {}).get("event_store")
        if event_store is None or getattr(self._store, "cloud_ingest_enabled", True):
            return self.json(response)
        try:
            events = await event_store.async_list_events()
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Cannot read island event progress", exc_info=True)
            return self.json(response)

        now, tz = datetime.now(UTC), _hass_tz(request) or "UTC"
        cards = []
        for event in events:
            try:
                card = _quick_journey_event(event, now, tz)
            except (KeyError, TypeError, ValueError, AttributeError):
                # One malformed schedule must not hide the other live data.
                continue
            if card is not None:
                cards.append(card)
        if cards:
            journey = {"events": cards}
            if any(card["stage"] == "starting" for card in cards):
                journey["pollHint"] = {"pollEverySec": 15, "reason": "starting"}
            response["journey"] = journey
        return self.json(response)


class SvitgridTodayView(_BaseView):
    url = "/api/svitgrid/today"
    name = "api:svitgrid:today"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        tz_name = _hass_tz(request)
        day = _today(tz_name)
        return self.json({"day": day, "inverters": await self._store.today_summary(day, tz_name)})


def _unmeasured(hass, inverter_id: str) -> dict[str, bool]:
    """`{"gaps": True}` for an inverter that measures no grid power and no load,
    an Anern SPI (svitgrid D-3743). The panel then draws no 0 for them. It can't
    tell by the values: other charts count a missing one as 0."""
    known = find_known_inverter(hass, inverter_id)
    is_spi = known is not None and known_inverter_model_id(known) == SPI_MODEL
    return {"gaps": True} if is_spi else {}


class SvitgridHistoryView(_BaseView):
    url = "/api/svitgrid/history"
    name = "api:svitgrid:history"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        q = request.query
        inverter_id = q.get("inverter_id", "")
        tz_name = _hass_tz(request)
        gaps = _unmeasured(request.app["hass"], inverter_id)

        # The intraday `day=` window is OPT-IN local (`local_day=1`).
        #
        # It is a shared contract. The panel ships inside the add-on and moves
        # in lockstep with it, but the mobile app is a separate release train
        # (app-store review, then user updates) while the add-on updates
        # whenever its owner installs the release from HACS -- so either side
        # can land first, by days, and any change requiring both sides to move
        # together leaves a long window of broken clients.
        #
        # The app already compensates for the UTC window client-side: it
        # enumerates the UTC days its local range spans and merges them.
        # Reinterpreting `day` as local silently changes what those labels
        # mean, and it then under-requests at the recent end -- blank Day
        # charts, hour drill-downs and voltage charts every night between
        # 00:00 and 03:00 for a UTC+3 household. So the app keeps the UTC
        # window until it opts in on its own schedule.
        #
        # `localHour` is emitted either way: it is additive and derived per
        # bucket from that bucket's own UTC key, so it is correct under both
        # windows and the app can adopt it without a coordinated release.
        window_tz = tz_name if q.get("local_day") == "1" else None

        if q.get("granularity") == "hourly":
            day = q.get("day", _today(window_tz))
            rows = await self._store.hourly_range_live(inverter_id, day, window_tz)
            return self.json(
                {
                    "inverter_id": inverter_id,
                    "hours": _with_local_hour(rows, tz_name),
                    **gaps,
                }
            )
        if q.get("granularity") == "5min":
            # Fine-grained (5-minute) buckets for the Day charts, computed live
            # from readings_raw (14-day retention). Same wire shape as hourly.
            day = q.get("day", _today(window_tz))
            rows = await self._store.five_min_range_live(inverter_id, day, window_tz)
            return self.json(
                {
                    "inverter_id": inverter_id,
                    "hours": _with_local_hour(rows, tz_name),
                    **gaps,
                }
            )
        # The daily branch needs no gate: `readings_daily` is local-keyed at
        # rest now, the key space is unchanged (YYYY-MM-DD), and only a few
        # hours of content shift across midnight. There is no
        # window-misalignment failure mode here the way there is for `day=`.
        start = q.get("start", _today(tz_name))
        end = q.get("end", _today(tz_name))
        return self.json(
            {
                "inverter_id": inverter_id,
                "days": await self._store.history_range_live(inverter_id, start, end, tz_name),
                **gaps,
            }
        )


class SvitgridSyncStatusView(_BaseView):
    url = "/api/svitgrid/sync-status"
    name = "api:svitgrid:sync-status"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        status = dict(await self._store.sync_status())
        status["last_attempt"] = _last_attempt(request.app["hass"])
        return self.json(status)


def _last_attempt(hass) -> dict | None:
    """The most recent read attempt, so the panel can say why nothing was sent.

    ``status`` is ``ok``, ``skipped`` (reading incomplete, see
    ``missing_fields``) or ``error`` (see ``reason``). None before any attempt.
    """
    for state in (hass.data.get(DOMAIN) or {}).values():
        activity = state.get("activity") if isinstance(state, dict) else None
        if activity is None or activity.last_ingest_status is None:
            continue
        recent = list(activity.recent_ingests())
        last = recent[-1] if recent else {}
        return {
            "status": activity.last_ingest_status,
            "at": activity.last_ingest_at.isoformat() if activity.last_ingest_at else None,
            "reason": last.get("reason"),
            "missing_fields": list(last.get("missing_fields") or []),
        }
    return None


# Longest the read-now endpoint waits for the poll it triggered. A Solarman
# read retries its connection and each failing range, so allow for that.
_READ_NOW_TIMEOUT_S = 45


class SvitgridReadNowView(_BaseView):
    """POST /api/svitgrid/read-now — one immediate poll of direct-harvest inverters.

    Body ``{"inverter_id": str}`` targets one inverter; an empty body targets
    all of them. Waits for each poll and returns
    ``{"results": [{"inverterId", "outcome", "missingFields", "detail"}]}``,
    where ``outcome`` is ``stored`` (reading taken and queued for sending),
    ``incomplete``, ``unreachable``, ``failed``, ``no_spec``, ``busy`` (a poll
    was already in flight) or ``timeout``. With no direct-harvest inverter,
    ``results`` is empty and ``reason`` is ``no_direct_harvest``.

    Auth: island key OR authenticated HA session (``_BaseView._authorize``).
    """

    url = "/api/svitgrid/read-now"
    name = "api:svitgrid:read-now"

    async def post(self, request):  # noqa: D102
        if not await self._authorize(request):
            return web.Response(status=401)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 — an empty body means "all inverters"
            body = {}
        target = body.get("inverter_id") if isinstance(body, dict) else None
        triggers = find_triggers(request.app["hass"], target if isinstance(target, str) else None)
        if not triggers:
            return self.json({"results": [], "reason": "no_direct_harvest"})

        pending = {inv_id: trigger.request() for inv_id, trigger in triggers.items()}
        results = []
        for inv_id, fut in pending.items():
            base = {"inverterId": inv_id, "missingFields": [], "detail": ""}
            if fut is None:
                results.append({**base, "outcome": "busy"})
                continue
            try:
                outcome = await asyncio.wait_for(fut, _READ_NOW_TIMEOUT_S)
            except TimeoutError:
                results.append({**base, "outcome": "timeout"})
                continue
            results.append(
                {
                    **base,
                    "outcome": outcome.get("outcome"),
                    "missingFields": list(outcome.get("missingFields") or []),
                    "detail": outcome.get("detail") or "",
                }
            )
        return self.json({"results": results})


class SvitgridSettingsView(_BaseView):
    """GET /api/svitgrid/settings?inverter_id=<id> — the inverter's last settings read.

    Serves the settings-sync loop's cache, so it works in island mode with
    cloud ingest off, where the settings never leave the house. Answers the
    settings snapshot (``settings_sync.settings_snapshot_response``): for a
    Deye-family inverter ``{"inverterId", "modelId", "startRegister",
    "registers", "readAt"}``, for LuxPower, MUST, SMG II and Solis the same
    three ids plus the brand body. 400 ``missing_inverter_id`` without the
    query parameter; 404 ``unknown_inverter`` for an id no config entry
    lists; 404 ``nothing_to_configure`` for a listed inverter whose model has
    no settings; 404 ``not_read_yet`` for one with settings and no
    successful read. The mobile app consumes these field names. An
    inverter an adopted edge box lists is served what the box posted to
    ``sync-settings`` (``settings_sync.find_edge_settings_snapshot``).

    Auth: island key OR authenticated HA session (``_BaseView._authorize``).
    """

    url = "/api/svitgrid/settings"
    name = "api:svitgrid:settings"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        inverter_id = request.query.get("inverter_id")
        if not inverter_id:
            return self.json({"error": "missing_inverter_id"}, status_code=400)
        hass = request.app["hass"]
        # Adoption takes precedence over any earlier native read, including
        # a previous inverter of another brand with the same ID.
        snapshot, error = await find_edge_settings_snapshot(hass, inverter_id)
        if snapshot is None and error is None:
            snapshot = find_settings_snapshot(hass, inverter_id)
        if snapshot is None:
            if error == SMG_IDENTITY_CONFLICT:
                error = "not_read_yet"
            error = error or missing_snapshot_error(hass, inverter_id)
            return self.json({"error": error}, status_code=404)
        return self.json(settings_snapshot_response(snapshot))


class SvitgridOnboardingSnapshotView(_BaseView):
    """POST /api/svitgrid/onboarding-snapshot?inverter_id=<id> — settings the app read during onboarding.

    The body is the API's own onboarding snapshot:
    ``{"settings": {"modelId", "startRegister", "registers", "readAt"}, "reading"?}``.
    An island station with cloud sync off sends it here instead, so the
    settings view answers straight after pairing, without waiting for the
    settings loop's first read. See ``seed_onboarding_settings`` for the rules.

    Answers the API route's shape, ``{"settings": {"ok", "error"?}, "reading": null}``,
    so the app reads both with one parser. A refused block is a 200 with
    ``ok: false``. 400 ``missing_inverter_id`` or ``invalid_body``; 404
    ``unknown_inverter`` for an inverter no entry harvests.

    The reading is ignored: it would go into ``readings_raw``, which is queued
    for the cloud and feeds the rollups, and the add-on's own first reading
    already retries fast after setup.

    Auth: island key OR authenticated HA session (``_BaseView._authorize``).
    """

    url = "/api/svitgrid/onboarding-snapshot"
    name = "api:svitgrid:onboarding-snapshot"

    async def post(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        inverter_id = request.query.get("inverter_id")
        if not inverter_id:
            return self.json({"error": "missing_inverter_id"}, status_code=400)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 — any unreadable body is a bad request
            body = None
        settings = body.get("settings") if isinstance(body, dict) else None
        if not isinstance(settings, dict):
            return self.json({"error": "invalid_body"}, status_code=400)
        refusal = await seed_onboarding_settings(
            request.app["hass"],
            inverter_id,
            model_id=settings.get("modelId"),
            start_register=settings.get("startRegister"),
            registers=settings.get("registers"),
            read_at=settings.get("readAt"),
            settings=settings,
        )
        if refusal == "unknown_inverter":
            return self.json({"error": "unknown_inverter"}, status_code=404)
        return self.json(
            {
                "settings": {"ok": True} if refusal is None else {"ok": False, "error": refusal},
                "reading": None,
            }
        )


class SvitgridHealthView(_BaseView):
    url = "/api/svitgrid/health"
    name = "api:svitgrid:health"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        return self.json(await self._store.get_lifecycle())


class SvitgridHelloView(HomeAssistantView):
    """GET /api/svitgrid/hello — the one view an UNPAIRED caller may read.

    The Svitgrid app sweeps the LAN for port 8123 during onboarding. That
    finds a Home Assistant and tells it nothing else: every other view here
    refuses a caller with no HA session and no island key, which is exactly
    the caller doing the onboarding. So the owner retypes a code the add-on
    already has, and the app cannot tell an add-on that carries several
    inverters from one that would accept them and poll only the first.

    Deliberately unauthenticated, and deliberately thin. Nothing here is a
    secret from someone already on this network and already talking to this
    port: version and instance name sit on the login page HA serves them, and
    the pairing code is on the screen of the machine they are standing at.

    The code is the one field that is not merely descriptive, so it is fenced
    twice: it is returned ONLY while a pairing is pending, and the flow clears
    that the instant the pairing is claimed, cancelled or expires. It is
    single-use and minutes-lived either way.
    """

    url = "/api/svitgrid/hello"
    name = "api:svitgrid:hello"
    requires_auth = False

    async def get(self, request):
        hass = request.app["hass"]
        data = hass.data.get(DOMAIN) or {}
        pending = data.get("pending_pairing") or {}
        # ONLY the code. `pending` is the flow's own working state and carries
        # the pairing secret, the API key and the private key beside it —
        # returning the dict would publish all of them to the LAN.
        code = pending.get("code") if isinstance(pending, dict) else None

        return self.json(
            {
                "service": "svitgrid",
                "version": await async_integration_version(hass),
                "instanceName": hass.config.location_name,
                # Asked of Home Assistant rather than tracked in a counter of
                # our own: a paired add-on is the household's existing station,
                # not a fresh one to onboard, and a counter that drifts would
                # offer a working station for re-onboarding.
                "paired": bool(hass.config_entries.async_entries(DOMAIN)),
                "maxInverters": MAX_INVERTERS,
                "pairingPending": bool(code),
                **({"code": code} if code else {}),
                # What answers here. The app's LAN scan finds phone stations
                # too, and needs to tell the two apart.
                "kind": "home_assistant",
                # POST /api/svitgrid/pair-local and GET
                # /api/svitgrid/local-presets exist. An integration without
                # this field supports neither, and the app offers a guest
                # nothing.
                "localPairing": True,
            }
        )


def _json_error(status: int, error: str, **extra) -> web.Response:
    return web.Response(
        status=status,
        text=json.dumps({"error": error, **extra}),
        content_type="application/json",
    )


class SvitgridLocalPresetsView(HomeAssistantView):
    """GET /api/svitgrid/local-presets — the bundled presets, for a guest.

    A guest app has no account, so it cannot list the cloud's presets. While a
    pairing is pending it lists these instead, in the shape of the cloud's
    `GET /api/v1/ha-presets` item, so `HaPreset.fromJson` reads both.

    Unauthenticated, and answers only while a pairing is pending: the list is
    public knowledge, but there is no reason to serve it at any other time.
    """

    url = "/api/svitgrid/local-presets"
    name = "api:svitgrid:local-presets"
    requires_auth = False

    async def get(self, request):  # noqa: D102
        hass = request.app["hass"]
        session = local_pairing.get_session(hass)
        if session is None or session.lan_closed or session.claimed_by is not None:
            return _json_error(404, "no_pending_pairing")
        presets = await hass.async_add_executor_job(list_bundled_presets)
        return self.json({"presets": presets})


class SvitgridPairLocalView(HomeAssistantView):
    """POST /api/svitgrid/pair-local — a guest claims the pending pairing on the LAN.

    Unauthenticated: the caller has no account and no island key yet. The code
    is not enough on its own, because /hello publishes it to the whole
    network. A request that passes the code, the body checks and the signing
    key's proof of possession (the /trust-key check) becomes a question in the
    Home Assistant pairing dialog, «Підключити <deviceLabel>?», and this
    request waits for the owner's answer for up to APPROVAL_TIMEOUT_S. Only an
    approved claim creates the local-only entry, adds the island key under
    `deviceId` and trusts the signing key.

    On a Home Assistant that already has a station, guest or cloud-paired,
    an approved claim adds the phone to it instead of creating an entry
    (owner, 2026-10-14): the owner approves it with control or for viewing
    only, and the answer's `role` says which. The body's `inverters`,
    `stationName` and `presetId` describe a new station, so they are ignored
    there and may be omitted. The contract (paths, fields, status and error
    codes) is shared with the Svitgrid app: see the spec "LAN pairing
    contract", "Approval in Home Assistant" and true-island-contract.md item 5
    before changing anything here.
    """

    url = "/api/svitgrid/pair-local"
    name = "api:svitgrid:pair-local"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        hass = request.app["hass"]
        session = local_pairing.get_session(hass)
        if session is None or session.lan_closed or session.window_closed():
            return _json_error(404, "no_pending_pairing")
        if (
            session.claimed_by is not None
            or session.candidate is not None
            or session.cloud_claim is not None
        ):
            return _json_error(409, "already_claimed")

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _json_error(400, "bad_request")
        if not isinstance(body, dict) or not isinstance(body.get("code"), str):
            return _json_error(400, "bad_request")

        # The code first: everything after it is only for a caller who has
        # the code at all.
        if not session.code_matches(body["code"]):
            left = session.record_wrong_code()
            if left == 0:
                _LOGGER.warning(
                    "LAN pairing closed after %d wrong codes; a cloud claim of the "
                    "same code still works",
                    session.wrong_codes,
                )
            return _json_error(403, "wrong_code", attemptsLeft=left)

        try:
            identity = local_pairing.parse_identity(body)
        except local_pairing.InvalidClaim as err:
            return _json_error(400, "bad_request", detail=str(err))

        signing_key_id = body["signingKeyId"]
        public_key_hex = body["publicKeyHex"]
        try:
            public_key_from_hex(public_key_hex)
        except Exception:  # noqa: BLE001
            return _json_error(400, "bad_public_key")
        if signing_key_id != compute_key_id(public_key_hex):
            return _json_error(400, "key_id_mismatch")
        # Proof of possession, exactly as /trust-key checks it.
        if not verify_payload(
            {"signingKeyId": signing_key_id, "publicKeyHex": public_key_hex},
            body["signature"],
            public_key_hex,
        ):
            return _json_error(403, "signature_invalid")

        # A phone joining an existing station brings no station with it.
        joining = bool(hass.config_entries.async_entries(DOMAIN))
        inverters: list = []
        # An edge move (svitgrid#1223) brings a station whose inverters an
        # edge box reads: they arrive through /edge/adopt, and Home Assistant
        # must not start reading them itself, so the claim carries none.
        edge_move = body.get("edgeMove") is True and not body.get("inverters")
        if not joining and not edge_move:
            raw_inverters = body.get("inverters")
            if isinstance(raw_inverters, list) and len(raw_inverters) > MAX_INVERTERS:
                return _json_error(422, "too_many_inverters", maxInverters=MAX_INVERTERS)
            try:
                inverters = await hass.async_add_executor_job(
                    local_pairing.build_local_inverters, raw_inverters
                )
            except local_pairing.InvalidClaim as err:
                return _json_error(400, "bad_request", detail=str(err))

        claim = local_pairing.LanClaim(
            island_key=identity["island_key"],
            device_id=identity["device_id"],
            device_label=identity["device_label"],
            signing_key_id=signing_key_id,
            public_key_hex=public_key_hex,
            station_name=identity["station_name"],
            preset_id=identity["preset_id"],
            inverters=inverters,
            paired_at=_utc_now_iso(),
            edge_move=edge_move,
        )
        # The awaits above gave a cloud claim, a closed LAN half or another
        # candidate a chance to land; request_approval settles it.
        decision = session.request_approval(claim)
        if decision is None:
            if session.lan_closed or local_pairing.get_session(hass) is not session:
                return _json_error(404, "no_pending_pairing")
            return _json_error(409, "already_claimed")

        try:
            answer = await asyncio.wait_for(
                asyncio.shield(decision), local_pairing.APPROVAL_TIMEOUT_S
            )
        except TimeoutError:
            session.withdraw(claim)
            return _json_error(408, "approval_timeout")
        finally:
            # The request went away (client gone, HA stopping): take the
            # question back off the owner's screen.
            session.withdraw(claim)

        if answer == local_pairing.REJECTED:
            return _json_error(403, "rejected")
        if answer != local_pairing.APPROVED:
            return _json_error(404, "no_pending_pairing")

        entry_id = await local_pairing.wait_for_entry(hass, session)
        if entry_id is None:
            # Approved, but no entry appeared, or the phone could not be added
            # to the existing one. Nothing the app sends causes it.
            _LOGGER.error("LAN pairing was approved but no station took the phone")
            return _json_error(500, "pairing_failed")
        _LOGGER.info(
            "Paired over the LAN with device %s (entry %s)", identity["device_id"], entry_id
        )
        # A joining phone knows nothing of the station: tell it the inverters
        # and their models. The first phone gets the same, as the entry
        # stored what it sent.
        entry = hass.config_entries.async_get_entry(entry_id)
        inverters = (
            await hass.async_add_executor_job(
                local_pairing.station_inverters, entry, await _measured_batteries(hass, entry_id)
            )
            if entry is not None
            else []
        )
        return self.json(
            {
                "ok": True,
                "stationId": entry_id,
                "version": await async_integration_version(hass),
                "maxInverters": MAX_INVERTERS,
                # "control" | "view": what the owner approved this phone for.
                "role": session.role,
                "stationName": entry.title if entry is not None else None,
                "inverters": inverters,
            }
        )


async def _measured_batteries(hass, entry_id: str) -> set[str]:
    """Inverters whose latest stored reading shows a battery. Pairing never
    fails for this: no store, or a store that errors, measures nothing."""
    entry_data = (hass.data.get(DOMAIN) or {}).get(entry_id)
    store = entry_data.get("store") if isinstance(entry_data, dict) else None
    if store is None:
        return set()
    try:
        snapshot = await store.live_snapshot()
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Could not read the latest readings for pair-local", exc_info=True)
        return set()
    return local_pairing.measured_batteries(snapshot)


# Commands whose signed map on an edge island is the board's own event rather
# than `{command, payload}` (svitgrid D-2282): the app's
# `sendInverterSettingsCommandOnHost` signs `buildInverterSettingSignedEventData`.
RELAYED_EVENT_COMMANDS = frozenset({"set_inverter_setting"})

# Payload keys the app sends with such a command that its event does not sign.
# The board receives them unsigned on the cloud path too: the Anenji screen's
# pack-voltage hint.
UNSIGNED_SETTING_HINTS = frozenset({"nominalPackVoltage"})
SIGNED_WINDOW = frozenset({"expectedMode", "expectedStart", "expectedEnd"})
SIGNED_SETTING_IDENTITY = frozenset({"protocolNumber", "deviceType", "firmware"}) | SIGNED_WINDOW


class SvitgridCommandsView(HomeAssistantView):
    """POST /api/svitgrid/commands — island-key + admin-signature → WriteExecutor.

    Auth: island key ONLY (no HA session bypass).
    Body: {command, payload, signingKeyId, signedEventData, signature, commandId?}.
    Replay protection: the answers kept by commandId (5-min window, also over a
    restart: `signed_requests.py`), then the signed `nonce` and `ts`
    (`signed_write_freshness_error`). An executor that `repeats_answer` has its
    first answer given again.
    Dispatch: executors aggregated from all config entries in hass.data[DOMAIN].
    """

    url = "/api/svitgrid/commands"
    name = "api:svitgrid:commands"
    requires_auth = False

    def __init__(self) -> None:
        # commandId → when it began, what was signed, and its answer once there
        # is one. Only for an executor that `repeats_answer`.
        self._answers: dict[str, tuple[float, tuple[str, dict], asyncio.Task]] = {}
        # From the look for an earlier answer until this command's own is on
        # its way: two copies that arrive together must not both pass.
        self._taking = asyncio.Lock()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_executors(self, hass) -> dict:
        """Aggregate executors_by_inverter from all config entries.

        Each config entry stores its data at hass.data[DOMAIN][entry_id],
        which is a dict with an "executors_by_inverter" sub-dict.  We merge
        all entries so the endpoint works regardless of how many inverters /
        entries are configured.
        """
        domain_data = hass.data.get(DOMAIN, {})
        merged: dict = {}
        for value in domain_data.values():
            if isinstance(value, dict) and "executors_by_inverter" in value:
                merged.update(value["executors_by_inverter"])
        return merged

    def _prune_answers(self, now: float) -> None:
        """Lazily remove expired answers."""
        for k in [k for k, (ts, _, _) in self._answers.items() if now - ts > _DEDUPE_TTL_S]:
            del self._answers[k]

    @staticmethod
    def _json_error(status: int, error: str, **extra) -> web.Response:
        body = json.dumps({"error": error, **extra})
        return web.Response(status=status, text=body, content_type="application/json")

    @staticmethod
    async def _answer_of(executor, command: str, payload: dict, journal) -> tuple[int, dict]:
        """Run a command and return the answer to give, as a status and a body."""
        try:
            result = await executor.dispatch(command, payload)
        except NotImplementedError:
            await journal("rejected", {"error": "unsupported"})
            return 422, {"error": "unsupported"}
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception("The command %s failed", command)
            await journal("failed", {"error": "executor_error", "detail": str(exc)})
            return 502, {"error": "executor_error", "detail": str(exc)}
        await journal("executed" if result.get("ok") else "failed", result)
        return 200, {"ok": True, "result": result}

    async def _answer_and_keep(
        self, hass, executor, signed: tuple[str, dict], journal, command_id
    ) -> tuple[int, dict]:
        status, body = await self._answer_of(executor, *signed, journal)
        await self._keep_answer(hass, command_id, signed, status, body)
        return status, body

    @staticmethod
    async def _keep_answer(hass, command_id, signed, status: int, body: dict) -> None:
        if command_id is not None:
            await signed_requests.async_keep_answer(
                hass,
                f"command:{command_id}",
                {"signed": signed, "status": status, "body": body},
                now_ms=island_lan._now_ms(),
            )

    @staticmethod
    def _answered(status: int, body: dict) -> web.Response:
        return web.Response(status=status, text=json.dumps(body), content_type="application/json")

    def _bind_relayed_event(self, hass, event: dict, payload) -> dict | web.Response:
        """Bind the top-level payload to a board event the app signed.

        For a `RELAYED_EVENT_COMMANDS` command on an edge island the app signs
        the board's own event (`buildInverterSettingSignedEventData`:
        `{command, deviceId, inverterId, setting, value, validUntil}` plus
        `nonce` and `ts`), because the integration relays the signature and
        the board verifies that event. It carries no `payload` key.

        Accepted only for an inverter whose executor relays the signature, so
        the board checks the same signature again. The payload must carry
        `inverterId`, `setting` and `value`, each equal (type included) to the
        event's, may carry `validUntil` only as the event signs it, and may
        carry optional inverter identity fields only when both maps agree.
        The only unsigned keys are `UNSIGNED_SETTING_HINTS`, which the board also
        receives unsigned on the cloud path. Returns the payload to dispatch,
        or the refusal: `400 bad_request` for an event this path does not
        take, `403 command_mismatch` for a payload that disagrees with it.
        """
        inverter_id = event.get("inverterId")
        if (
            not isinstance(inverter_id, str)
            or not isinstance(event.get("setting"), str)
            or "value" not in event
        ):
            return self._json_error(400, "bad_request")
        executor = self._get_executors(hass).get(inverter_id)
        relays = getattr(executor, "relays_signature", None)
        if not (type(relays) is bool and relays):
            return self._json_error(400, "bad_request")
        if not isinstance(payload, dict):
            return self._json_error(403, "command_mismatch")
        for key in ("inverterId", "setting", "value"):
            if key not in payload:
                return self._json_error(403, "command_mismatch")
        setting = payload["setting"]
        required = SIGNED_WINDOW if isinstance(setting, str) and setting in WINDOW_BASE else set()
        if SIGNED_WINDOW & payload.keys() != required:
            return self._json_error(403, "command_mismatch")
        if (SIGNED_SETTING_IDENTITY & event.keys()) != (SIGNED_SETTING_IDENTITY & payload.keys()):
            return self._json_error(403, "command_mismatch")
        for key, value in payload.items():
            if key in UNSIGNED_SETTING_HINTS:
                continue
            if (
                key not in ("inverterId", "setting", "value", "validUntil")
                and key not in SIGNED_SETTING_IDENTITY
            ):
                return self._json_error(403, "command_mismatch")
            if key not in event:
                return self._json_error(403, "command_mismatch")
            signed = event[key]
            if type(value) is not type(signed) or value != signed:
                return self._json_error(403, "command_mismatch")
        return dict(payload)

    # ------------------------------------------------------------------
    # Integration-level commands
    # ------------------------------------------------------------------

    async def _apply_integration_command(self, hass, command: str, payload: dict) -> web.Response:
        """Apply a ConfigEntry-level command. Currently only set_cloud_ingest.

        Mirrors the command-poller arm of the same name: strict bool, write to
        entry.data (the source of truth — `__init__` reads data first and only
        falls back to options), then schedule a reload so the sender loop is
        spawned or torn down.
        """
        if command != SET_CLOUD_INGEST_COMMAND:  # pragma: no cover — set is the guard
            return self._json_error(422, "unsupported")

        enabled = payload.get("enabled")
        # Strict bool for the same reason as the cloud path: a truthiness
        # coerce would let a malformed payload silently relocate where this
        # household's data goes.
        if not isinstance(enabled, bool):
            return self._json_error(400, "bad_request", detail="enabled must be a boolean")

        entries = list(hass.config_entries.async_entries(DOMAIN))
        if not entries:
            return self._json_error(404, "no_config_entry")

        for entry in entries:
            # The reload below is the only one: skip the update listener's.
            update_entry_skipping_listener_reload(
                hass, entry, {**entry.data, "cloud_ingest_enabled": enabled}
            )

        # Build the response BEFORE scheduling the reload, and never await the
        # reload: it tears this integration down, so awaiting it would block the
        # request on its own teardown and the caller could not tell whether the
        # change applied. Same ordering rule as the command poller's ACK.
        response = self.json({"ok": True, "result": {"cloudIngestEnabled": enabled}})

        for entry in entries:
            entry_id = entry.entry_id

            async def _do_reload(_entry_id=entry_id) -> None:
                await hass.config_entries.async_reload(_entry_id)

            hass.async_create_task(_do_reload())

        _LOGGER.info(
            "set_cloud_ingest applied locally over LAN: cloud_ingest_enabled -> %s (%d entry/ies)",
            enabled,
            len(entries),
        )
        return response

    # ------------------------------------------------------------------
    # POST handler
    # ------------------------------------------------------------------

    async def post(self, request) -> web.Response:  # noqa: D102
        hass = request.app["hass"]

        # --- Auth: island key ONLY ---
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        island_keys: list[str] = (
            await keystore.async_get_island_keys() if keystore is not None else []
        )
        if not island_key_present_and_valid(request, island_keys):
            return self._json_error(401, "unauthorized")

        # --- Parse body ---
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return self._json_error(400, "bad_request")

        command = body.get("command")
        payload = body.get("payload")
        signing_key_id = body.get("signingKeyId")
        signed_event_data = body.get("signedEventData")
        signature = body.get("signature")
        command_id: str | None = body.get("commandId")

        # Required: command, payload (may be {}), signingKeyId, signedEventData, signature
        if (
            not command
            or payload is None
            or not signing_key_id
            or signed_event_data is None
            or not signature
            or not signed_requests.storable(command_id)
        ):
            return self._json_error(400, "bad_request")

        # --- Verify admin signature ---
        keystore_state = await keystore.load() if keystore is not None else None
        trusted_public_keys_hex: dict[str, str] = (
            keystore_state.trusted_public_keys_hex if keystore_state is not None else {}
        )
        if not verify_signed_command(
            trusted_public_keys_hex, signing_key_id, signed_event_data, signature
        ):
            return self._json_error(403, "signature_invalid")

        # --- Binding: ensure top-level command+payload match what was signed ---
        if not isinstance(signed_event_data, dict):
            return self._json_error(400, "bad_request")
        signed_command = signed_event_data.get("command")
        signed_payload = signed_event_data.get("payload")
        if not signed_command or not isinstance(signed_command, str):
            return self._json_error(400, "bad_request")
        if "payload" not in signed_event_data and signed_command in RELAYED_EVENT_COMMANDS:
            # The board's own event, signed for a board that verifies it
            # itself (svitgrid D-2282): bind against the event's fields.
            if command != signed_command:
                return self._json_error(403, "command_mismatch")
            bound = self._bind_relayed_event(hass, signed_event_data, payload)
            if isinstance(bound, web.Response):
                return bound
            signed_payload = bound
        else:
            if not isinstance(signed_payload, dict):
                return self._json_error(400, "bad_request")
            if command != signed_command or payload != signed_payload:
                return self._json_error(403, "command_mismatch")

        # --- Replay protection ---
        # A retry of the same commandId within five minutes is answered, not
        # run again. Anything else must carry a fresh signed nonce and ts.
        signed = (signed_command, signed_payload)
        inverter_id = signed_payload.get("inverterId")
        journal = hass.data.get(DOMAIN, {}).get("operations_journal")

        async def _journal(status: str, result) -> None:
            await record_safely(
                journal,
                source=SOURCE_INVERTER,
                object_id=str(inverter_id),
                command=signed_command,
                status=status,
                payload=signed_payload,
                result=result,
                created_by=signing_key_id,
                executed_at=now_iso(),
            )

        task = None
        async with self._taking:
            if command_id is not None:
                self._prune_answers(time.monotonic())
                if command_id in self._answers:
                    _, first, task = self._answers[command_id]
                else:
                    kept = await signed_requests.async_answer(
                        hass, f"command:{command_id}", now_ms=island_lan._now_ms()
                    )
                    if kept is not None:
                        # The id itself is not signed.
                        if kept["signed"] not in (None, list(signed)):
                            return self._json_error(409, "command_id_reused")
                        return self._answered(kept["status"], kept["body"] | {"deduped": True})
            deduped = task is not None
            if deduped and first != signed:
                return self._json_error(409, "command_id_reused")
            if not deduped:
                stale = await signed_write_freshness_error(
                    hass, signed_event_data, "POST /commands"
                )
                if stale is not None:
                    return stale
                executor = self._get_executors(hass).get(inverter_id)
                if (
                    signed_command not in INTEGRATION_COMMANDS
                    and getattr(executor, "repeats_answer", None) is True
                ):
                    # In a task of its own, and stored before it ends: the app
                    # can hang up on a slow write and ask again, and the setter
                    # must not leave twice.
                    task = hass.async_create_background_task(
                        self._answer_and_keep(hass, executor, signed, _journal, command_id),
                        name="svitgrid_command",
                    )
                    if command_id is not None:
                        self._answers[command_id] = (time.monotonic(), signed, task)
        if task is not None:
            status, answer = await asyncio.shield(task)
            return self._answered(status, answer | {"deduped": True} if deduped else answer)

        # --- Integration-level commands (no inverter, no executor) ---
        # Branch BEFORE the executor lookup: these act on the ConfigEntry, and
        # would otherwise 404 on the inverterId they legitimately don't carry.
        # Auth above is unchanged and already enforced — island key + admin
        # signature + signed/top-level binding — so the LAN alone is never
        # sufficient to reach this.
        if signed_command in INTEGRATION_COMMANDS:
            response = await self._apply_integration_command(hass, signed_command, signed_payload)
            if response.status == 200:
                await self._keep_answer(hass, command_id, None, 200, {"ok": True})
            return response

        # --- Dispatch using the signed values (authoritative source) ---
        if executor is None:
            return self._json_error(404, "unknown_inverter")

        # Only an executor that relays the command to a device which checks
        # the phone's signature itself gets it; every other executor is
        # called exactly as before. `type(...) is bool`, because a mock's
        # attribute is truthy.
        relays = getattr(executor, "relays_signature", None)
        try:
            if type(relays) is bool and relays:
                result = await executor.dispatch(
                    signed_command,
                    signed_payload,
                    signing={
                        "signedEventData": signed_event_data,
                        "signature": signature,
                        "signingKeyId": signing_key_id,
                    },
                )
            else:
                result = await executor.dispatch(signed_command, signed_payload)
        except NotImplementedError:
            await _journal("rejected", {"error": "unsupported"})
            return self._json_error(422, "unsupported")
        except Exception as exc:  # noqa: BLE001
            await _journal("failed", {"error": "executor_error", "detail": str(exc)})
            return self._json_error(502, "executor_error", detail=str(exc))

        # Only a success is kept: a failed command may be sent again.
        await self._keep_answer(hass, command_id, None, 200, {"ok": True})

        await _journal("executed", result)
        return self.json({"ok": True, "result": result})


class SvitgridOperationsView(HomeAssistantView):
    """GET /api/svitgrid/operations?before=&limit=&objectId= — the island's
    journal of what Svitgrid told the station to do (operations_journal).

    Answers the cloud feed's shape, ``{operations, nextBefore, retentionDays}``,
    newest first. ``before`` is the ``nextBefore`` of the page before;
    ``objectId`` filters to one inverter or one board.

    Auth: island key OR authenticated HA session, as GET /events.
    """

    url = "/api/svitgrid/operations"
    name = "api:svitgrid:operations"
    requires_auth = False

    @staticmethod
    def _json_error(status: int, error: str) -> web.Response:
        return web.Response(
            status=status, text=json.dumps({"error": error}), content_type="application/json"
        )

    async def get(self, request) -> web.Response:  # noqa: D102
        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        island_keys: list[str] = (
            await keystore.async_get_island_keys() if keystore is not None else []
        )
        if not island_request_authorized(request, island_keys):
            return self._json_error(401, "unauthorized")

        query = request.query
        try:
            limit = int(query.get("limit") or DEFAULT_OPERATIONS_LIMIT)
        except ValueError:
            return self._json_error(400, "bad_request")
        journal = hass.data.get(DOMAIN, {}).get("operations_journal")
        if journal is None:
            return self.json(
                {"operations": [], "nextBefore": None, "retentionDays": RETENTION_BY_SOURCE}
            )
        try:
            page = await journal.async_list(
                before=query.get("before") or None,
                limit=limit,
                object_id=query.get("objectId") or None,
            )
        except ValueError:
            return self._json_error(400, "bad_request")
        return self.json(page)


class SvitgridTrustKeyView(HomeAssistantView):
    """POST /api/svitgrid/trust-key — an already-trusted admin key trusts
    another signing key over the LAN.

    A signed write, like `POST /api/svitgrid/keys/revoke`: the body is
    `{signingKeyId, signedData, signature}`, with `signedData = {action:
    "trust_key", keyId, publicKeyHex, nonce, ts}`, signed by a key this
    install already trusts. Until 2026-10-16 the island key and a self-signed
    proof of possession were enough, so a view-only phone, which holds an
    island key, could trust its own key and give itself control. Trusting a
    first key is the job of LAN pairing (`pair-local`), which the owner
    approves in Home Assistant.

    Contract: true-island-contract.md, "Hardening (added 2026-10-16)".
    """

    url = "/api/svitgrid/trust-key"
    name = "api:svitgrid:trust_key"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_TRUST_KEY)
        if error is not None:
            return error
        key_id = signed.get("keyId")
        public_key_hex = signed.get("publicKeyHex")
        if not isinstance(key_id, str) or not key_id or not isinstance(public_key_hex, str):
            return _json_error(400, "bad_request", detail="keyId and publicKeyHex are required")
        try:
            public_key_from_hex(public_key_hex)
        except Exception:  # noqa: BLE001
            return _json_error(400, "bad_public_key")
        # keyId must be the fingerprint of the submitted public key.
        if key_id != compute_key_id(public_key_hex):
            return _json_error(400, "key_id_mismatch")

        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        state = await keystore.load() if keystore is not None else None
        if state is None:
            return _json_error(503, "unavailable")
        # A key revoked over the LAN is trusted again only by the owner
        # approving a LAN pairing.
        if key_id in state.revoked_key_ids:
            return _json_error(409, "key_revoked")
        # Also records the key as pending on every adopted edge box.
        await keystore.async_trust_key(key_id, public_key_hex)
        state = await keystore.load()
        trusted = state.trusted_public_keys_hex if state is not None else {}
        _LOGGER.info("Trusted signing key %s over the LAN", key_id)
        return self.json({"ok": True, "trustedKeyIds": sorted(trusted)})


class SvitgridTrustKeyDetailView(HomeAssistantView):
    """DELETE /api/svitgrid/trust-key/{signing_key_id} — an alias of
    `POST /api/svitgrid/keys/revoke`.

    The body is the same signed request, `signedData = {action:
    "revoke_key", keyId, nonce, ts}`, signed by a trusted admin key, and
    `keyId` must equal the path. It shares the `last_admin_key` guard, the
    local denylist and the removal of the linked phone's island key. Until
    2026-10-16 an island key alone was enough, so a view-only phone could
    untrust any key, the last admin key included. The key being removed need
    not sign: a lost phone's key must be removable without it.
    """

    url = "/api/svitgrid/trust-key/{signing_key_id}"
    name = "api:svitgrid:trust_key_detail"
    requires_auth = False

    async def delete(self, request, signing_key_id: str) -> web.Response:  # noqa: D102
        outcome, error = await revoke_signed_key(request, path_key_id=signing_key_id)
        if error is not None:
            return error
        keystore = request.app["hass"].data[DOMAIN]["keystore"]
        state = await keystore.load()
        trusted = state.trusted_public_keys_hex if state is not None else {}
        return self.json(
            {"ok": True, "revoked": outcome["untrusted"], "trustedKeyIds": sorted(trusted)}
        )


class _IslandEventViewMixin:
    """Shared helpers for event views to avoid duplication."""

    @staticmethod
    def _json_error(status: int, error: str, **extra) -> web.Response:
        body = json.dumps({"error": error, **extra})
        return web.Response(status=status, text=body, content_type="application/json")

    @staticmethod
    async def _get_keystore(hass):
        return hass.data.get(DOMAIN, {}).get("keystore")

    @staticmethod
    async def _get_event_store(hass):
        return hass.data.get(DOMAIN, {}).get("event_store")

    @staticmethod
    def _start_restore(hass, event_store, event_id: str) -> None:
        """Run a cancelled event's restore in the background.

        The restore is a slot-table write and its read-back, several seconds
        over a Solarman logger, so the app's request does not wait for it. A
        restore that fails stays marked for the scheduler's next tick.
        """

        def executor_for(inverter_id):
            for entry_data in hass.data.get(DOMAIN, {}).values():
                if isinstance(entry_data, dict):
                    executor = (entry_data.get("executors_by_inverter") or {}).get(inverter_id)
                    if executor is not None:
                        return executor
            return None

        async def sale_settings(inverter_id):
            snapshot, error = await find_edge_settings_snapshot(hass, inverter_id)
            if snapshot is not None or error:
                return snapshot
            return find_settings_snapshot(hass, inverter_id)

        hass.async_create_background_task(
            settle_removal(
                event_store,
                executor_for,
                event_id,
                journal=hass.data.get(DOMAIN, {}).get("operations_journal"),
                sockets=rule_socket_switcher(hass),
                sale_settings=sale_settings,
            ),
            name=f"svitgrid_event_restore_{event_id}",
        )


class SvitgridEventsView(_IslandEventViewMixin, HomeAssistantView):
    """GET/POST /api/svitgrid/events — island-key read, signed-write for calendar events.

    Auth:
    - GET: island key OR authenticated HA session.
    - POST: island key ONLY + admin ECDSA signature over the event body.

    POST body: {event, signingKeyId, signedEventData, signature}.
    Binding: ``event`` (top-level) must equal ``signedEventData`` exactly.
    ``signedEventData`` must be a dict; non-dict is rejected with 400.
    The ``signedEventData`` copy is authoritative — it is stored, not
    the top-level ``event``.

    Error shape mirrors SvitgridCommandsView: ``{"error": "<code>"}``.
    """

    url = "/api/svitgrid/events"
    name = "api:svitgrid:events"
    requires_auth = False

    async def get(self, request) -> web.Response:  # noqa: D102
        hass = request.app["hass"]
        keystore = await self._get_keystore(hass)
        island_keys: list[str] = (
            await keystore.async_get_island_keys() if keystore is not None else []
        )
        if not island_request_authorized(request, island_keys):
            return self._json_error(401, "unauthorized")

        event_store = await self._get_event_store(hass)
        if event_store is None:
            return self.json({"events": []})
        events = await event_store.async_list_events()
        # An event the app deleted while it was active stays stored until its
        # restore lands; to the app it is already gone.
        # The stored signature is for the box, not the app: the list is as before.
        events = [
            {k: v for k, v in e.items() if k != "signing"}
            for e in events
            if (e.get("executionState") or {}).get(REMOVAL_KEY) != REMOVAL_DELETE
        ]
        return self.json({"events": events})

    async def post(self, request) -> web.Response:  # noqa: D102
        hass = request.app["hass"]

        # --- Auth: island key ONLY ---
        keystore = await self._get_keystore(hass)
        island_keys: list[str] = (
            await keystore.async_get_island_keys() if keystore is not None else []
        )
        if not island_key_present_and_valid(request, island_keys):
            return self._json_error(401, "unauthorized")

        # --- Parse body ---
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return self._json_error(400, "bad_request")

        signing_key_id = body.get("signingKeyId")
        signed_event_data = body.get("signedEventData")
        signature = body.get("signature")
        event = body.get("event")

        if not signing_key_id or signed_event_data is None or not signature or event is None:
            return self._json_error(400, "bad_request")

        # --- Guard: signedEventData must be a dict (before signature verification) ---
        if not isinstance(signed_event_data, dict):
            return self._json_error(400, "bad_request")

        # --- Verify admin signature ---
        keystore_state = await keystore.load() if keystore is not None else None
        trusted_public_keys_hex: dict[str, str] = (
            keystore_state.trusted_public_keys_hex if keystore_state is not None else {}
        )
        if not verify_signed_command(
            trusted_public_keys_hex, signing_key_id, signed_event_data, signature
        ):
            return self._json_error(403, "signature_invalid")

        # --- Binding: top-level event must equal the signed copy ---
        if event != signed_event_data:
            return self._json_error(403, "event_mismatch")

        event_store = await self._get_event_store(hass)
        if event_store is None:
            return self._json_error(503, "event_store_unavailable")

        stale = await signed_write_freshness_error(hass, signed_event_data, "POST /events")
        if stale is not None:
            return stale

        # --- Store the signed copy (authoritative source) ---

        if not await accepts_event_metrics(hass, signed_event_data, keystore):
            return self._json_error(400, "invalid_reading_condition")

        # The phone's signature is kept untouched beside the event: on an edge
        # box the scheduler hands it on with the event's commands.
        await event_store.async_upsert_event(
            signed_event_data,
            signing={
                "signedEventData": signed_event_data,
                "signature": signature,
                "signingKeyId": signing_key_id,
            },
        )
        return self.json({"ok": True, "event": signed_event_data})


class SvitgridEventDetailView(_IslandEventViewMixin, HomeAssistantView):
    """PUT/DELETE /api/svitgrid/events/{event_id} — island-key + admin signature.

    Auth: island key ONLY (no HA session bypass) + admin ECDSA signature.

    PUT body: {event, signingKeyId, signedEventData, signature}.
    Binding: ``event`` must equal ``signedEventData`` exactly AND
    ``signedEventData["id"]`` must match the URL ``event_id``.
    ``signedEventData`` must be a dict; non-dict is rejected with 400.
    ``signedEventData`` is stored (authoritative source).

    DELETE body: {signingKeyId, signedEventData, signature}.
    ``signedEventData`` must contain ``event_id`` matching the URL segment.

    Deleting an active event, or a PUT that disables one, runs the event's
    restore in the background before the event is removed or idled (see
    ``request_removal``). The response does not wait for the inverter.

    Error shape mirrors SvitgridCommandsView: ``{"error": "<code>"}``.
    """

    url = "/api/svitgrid/events/{event_id}"
    name = "api:svitgrid:event_detail"
    requires_auth = False

    async def _check_island_key(self, request, hass) -> tuple[bool, object]:
        """Return (authorized, keystore). Checks island key ONLY (no session bypass)."""
        keystore = await self._get_keystore(hass)
        island_keys: list[str] = (
            await keystore.async_get_island_keys() if keystore is not None else []
        )
        return island_key_present_and_valid(request, island_keys), keystore

    async def _verify_signature(
        self, keystore, signing_key_id, signed_event_data, signature
    ) -> bool:
        keystore_state = await keystore.load() if keystore is not None else None
        trusted_public_keys_hex: dict[str, str] = (
            keystore_state.trusted_public_keys_hex if keystore_state is not None else {}
        )
        return verify_signed_command(
            trusted_public_keys_hex, signing_key_id, signed_event_data, signature
        )

    async def put(self, request, event_id: str) -> web.Response:  # noqa: D102
        hass = request.app["hass"]

        authorized, keystore = await self._check_island_key(request, hass)
        if not authorized:
            return self._json_error(401, "unauthorized")

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return self._json_error(400, "bad_request")

        signing_key_id = body.get("signingKeyId")
        signed_event_data = body.get("signedEventData")
        signature = body.get("signature")
        event = body.get("event")

        if not signing_key_id or signed_event_data is None or not signature or event is None:
            return self._json_error(400, "bad_request")

        # --- Guard: signedEventData must be a dict (before signature verification) ---
        if not isinstance(signed_event_data, dict):
            return self._json_error(400, "bad_request")

        if not await self._verify_signature(keystore, signing_key_id, signed_event_data, signature):
            return self._json_error(403, "signature_invalid")

        # --- Binding: top-level event must equal the signed copy ---
        if event != signed_event_data:
            return self._json_error(403, "event_mismatch")

        # --- Binding: signed event id must match URL event_id ---
        if signed_event_data.get("id") != event_id:
            return self._json_error(403, "event_mismatch")

        event_store = await self._get_event_store(hass)
        if event_store is None:
            return self._json_error(503, "event_store_unavailable")

        stale = await signed_write_freshness_error(hass, signed_event_data, "PUT /events/{id}")
        if stale is not None:
            return stale

        if not await accepts_event_metrics(hass, signed_event_data, keystore):
            return self._json_error(400, "invalid_reading_condition")

        # The phone's signature is kept untouched beside the event: on an edge
        # box the scheduler hands it on with the event's commands.
        await event_store.async_upsert_event(
            signed_event_data,
            signing={
                "signedEventData": signed_event_data,
                "signature": signature,
                "signingKeyId": signing_key_id,
            },
        )
        # Disabling an event that is running must undo it at the inverter: the
        # scheduler skips a disabled event, so nothing else would.
        if signed_event_data.get("enabled", True) is False:
            outcome = await request_removal(event_store, event_id, REMOVAL_DISABLE)
            if outcome == "pending":
                self._start_restore(hass, event_store, event_id)
        return self.json({"ok": True, "event": signed_event_data})

    async def delete(self, request, event_id: str) -> web.Response:  # noqa: D102
        hass = request.app["hass"]

        authorized, keystore = await self._check_island_key(request, hass)
        if not authorized:
            return self._json_error(401, "unauthorized")

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return self._json_error(400, "bad_request")

        signing_key_id = body.get("signingKeyId")
        signed_event_data = body.get("signedEventData")
        signature = body.get("signature")

        if not signing_key_id or signed_event_data is None or not signature:
            return self._json_error(400, "bad_request")

        if not await self._verify_signature(keystore, signing_key_id, signed_event_data, signature):
            return self._json_error(403, "signature_invalid")

        # --- Binding: signed event_id must match URL event_id ---
        signed_id = (
            signed_event_data.get("event_id") if isinstance(signed_event_data, dict) else None
        )
        if signed_id != event_id:
            return self._json_error(403, "event_mismatch")

        event_store = await self._get_event_store(hass)
        if event_store is None:
            return self._json_error(503, "event_store_unavailable")

        stale = await signed_write_freshness_error(hass, signed_event_data, "DELETE /events/{id}")
        if stale is not None:
            return stale

        # An active event is restored first (the same restore its window end
        # runs), then deleted; see request_removal.
        outcome = await request_removal(event_store, event_id, REMOVAL_DELETE)
        if outcome == "pending":
            self._start_restore(hass, event_store, event_id)
        return self.json({"ok": True, "deleted": outcome != "missing"})


_CADENCE_PRESETS = {5, 15, 30, 60, 300}


class SvitgridCadenceView(_BaseView):
    """GET/PUT /api/svitgrid/cadence — island-key-authed harvest cadence control.

    GET returns ``{"intervalSeconds": int}`` for the current cadence.
    PUT ``{"intervalSeconds": int}`` validates against ``_CADENCE_PRESETS``,
    updates the shared ``Cadence`` holder, and persists via
    ``hass.config_entries.async_update_entry``.

    Auth: island key OR authenticated HA session (via ``_BaseView._authorize``).
    Returns 404 if the cadence holder is absent (integration not fully set up).
    """

    url = "/api/svitgrid/cadence"
    name = "api:svitgrid:cadence"

    def _cadence(self, request):
        return request.app["hass"].data.get(DOMAIN, {}).get("cadence")

    async def get(self, request):  # noqa: D102
        if not await self._authorize(request):
            return web.Response(status=401)
        cadence = self._cadence(request)
        if cadence is None:
            return web.Response(status=404)
        return self.json({"intervalSeconds": int(cadence.interval_s)})

    async def put(self, request):  # noqa: D102
        if not await self._authorize(request):
            return web.Response(status=401)
        try:
            body = await request.json()
            seconds = int(body["intervalSeconds"])
        except (ValueError, KeyError, TypeError):
            return web.Response(status=400)
        if seconds not in _CADENCE_PRESETS:
            return web.Response(status=400)
        hass = request.app["hass"]
        cadence = self._cadence(request)
        if cadence is None:
            return web.Response(status=404)
        cadence.interval_s = seconds
        entry_id = hass.data.get(DOMAIN, {}).get("cadence_entry_id")
        entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
        if entry is not None:
            # The in-memory cadence holder is already updated above and the
            # harvest loop reads it live every tick, so this update needs NO
            # entry reload. Flag it so the update listener (_async_reload_entry)
            # skips the reload — otherwise every cadence change would reload the
            # entry and re-run setup (which historically bricked the harvest
            # loop on the panel/view re-register path).
            hass.data.setdefault(DOMAIN, {})["_cadence_only_update"] = True
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "harvest_interval_seconds": seconds}
            )
        return self.json({"intervalSeconds": seconds})


class SvitgridSettlementInputView(_BaseView):
    """GET /api/svitgrid/settlement-input — per-hour import/export energy,
    household-local bucketed, for financial settlement calculations.

    Query params: ``inverter_id`` (required by the caller; defaults to "" if
    omitted), ``month`` ('YYYY-MM', defaults to the current UTC month).

    Response: ``{"inverter_id", "buckets": [{"localDate", "hourOfDay",
    "importKwh", "exportKwh"}, ...]}`` — the wire shape matches the cloud
    settlement's ``LocalDateHourBucket`` (``hourOfDay``, not ``hour``; see
    ``services/api/src/tariffs/hourly-aggregation.ts``).

    Flow: fetch the month's UTC hourly energy rows (sealed + today-live,
    via ``store.month_hourly_range_live``) → bucket to household-local
    date/hour (``to_local_hour_rows``, using ``hass.config.time_zone``) →
    compute per-hour deltas from the cumulative counters
    (``per_hour_deltas``).

    Auth: island key OR authenticated HA session (``_BaseView._authorize``).
    """

    url = "/api/svitgrid/settlement-input"
    name = "api:svitgrid:settlement-input"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        q = request.query
        inverter_id = q.get("inverter_id", "")
        tz_name = _hass_tz(request)
        month = q.get("month", _current_month(tz_name))

        try:
            # The month's UTC span is derived from LOCAL midnights, so a UTC+3
            # household does not lose the first three local hours of the 1st.
            hourly_rows = await self._store.month_hourly_range_live(inverter_id, month, tz_name)
        except ValueError:
            # Malformed month (e.g. "foo") — _month_bounds can't parse it.
            return web.Response(status=400)
        local_rows = to_local_hour_rows(hourly_rows, tz_name)
        deltas = per_hour_deltas(local_rows)
        buckets = [
            {
                "localDate": r["local_date"],
                "hourOfDay": r["hour"],
                "importKwh": r["importKwh"],
                "exportKwh": r["exportKwh"],
            }
            for r in deltas
        ]
        return self.json({"inverter_id": inverter_id, "buckets": buckets})


class SvitgridIslandDevicesView(_BaseView):
    """Roster of devices holding island access.

    Auth is `_BaseView._authorize` — a valid island key OR a logged-in HA
    session.  This DIFFERS from the other control-ish endpoints, which are
    key-only, and the difference is deliberate: being logged into the HA box is
    stronger trust than holding a key, and it is the only way to manage the
    roster if every app device has lost its key.  Do not "fix" this to
    key-only.
    """

    url = "/api/svitgrid/island-devices"
    name = "api:svitgrid:island-devices"

    async def get(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        if keystore is None:
            return self.json({"devices": []})

        # Single read: build the roster AND the isCurrent comparison from one
        # `load()` rather than `async_list_island_devices()` (its own read)
        # plus a second `load()` — two reads leave a window where a revoke
        # landing in between makes the response inconsistent with itself.
        state = await keystore.load()

        # Mark the caller's own row so the UI can say "this device". A session
        # -authenticated caller carries no key, so nothing matches — correct.
        # The legacy row's deviceId ("__legacy__") can never be a key in
        # island_keys (reserved, see command_poller.py), so it is compared
        # against the pre-0.16.0 scalar `state.island_key` instead — otherwise
        # a device still authenticating via that scalar could never be tagged
        # "this device" and would miss the self-revoke warning.
        header_key = request.headers.get("X-Island-Key")
        devices: list[dict] = []
        if state is not None:
            for device_id, entry in state.island_keys.items():
                entry_key = entry.get("key")
                devices.append(
                    {
                        "deviceId": device_id,
                        "label": entry.get("label"),
                        "pairedAt": entry.get("pairedAt"),
                        "isLegacy": False,
                        "isCurrent": bool(
                            header_key and entry_key and hmac.compare_digest(header_key, entry_key)
                        ),
                    }
                )
            if state.island_key:
                devices.append(
                    {
                        "deviceId": LEGACY_ISLAND_DEVICE_ID,
                        "label": None,
                        "pairedAt": None,
                        "isLegacy": True,
                        "isCurrent": bool(
                            header_key
                            and state.island_key
                            and hmac.compare_digest(header_key, state.island_key)
                        ),
                    }
                )
        return self.json({"devices": devices})


class SvitgridIslandDeviceRevokeView(_BaseView):
    """Remove one device's island access.  Same auth as the roster view."""

    url = "/api/svitgrid/island-devices/revoke"
    name = "api:svitgrid:island-devices:revoke"

    async def post(self, request):
        if not await self._authorize(request):
            return web.Response(status=401)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return self.json({"error": "bad_request"}, status_code=400)

        device_id = body.get("deviceId")
        if not isinstance(device_id, str) or not device_id:
            return self.json({"error": "bad_request"}, status_code=400)

        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        if keystore is None:
            return self.json({"error": "unavailable"}, status_code=503)

        removed = await keystore.async_revoke_island_key(device_id)
        # A revoked phone's Telegram chat goes with its island key.
        from .telegram.views import unlink_device

        await unlink_device(hass, device_id)
        # Idempotent: `removed=False` means it was already gone, which is a
        # success from the caller's point of view.
        return self.json({"removed": removed})


def register_views(hass: HomeAssistant, store) -> None:
    for view in (
        SvitgridLiveView(store),
        SvitgridTelemetryEntitiesView(),
        SvitgridTodayView(store),
        SvitgridHistoryView(store),
        SvitgridSyncStatusView(store),
        SvitgridReadNowView(store),
        SvitgridSettingsView(store),
        SvitgridOnboardingSnapshotView(store),
        SvitgridHealthView(store),
        SvitgridCommandsView(),
        SvitgridOperationsView(),
        SvitgridTrustKeyView(),
        SvitgridTrustKeyDetailView(),
        SvitgridEventsView(),
        SvitgridEventDetailView(),
        SvitgridCadenceView(store),
        SvitgridSettlementInputView(store),
        SvitgridIslandDevicesView(store),
        SvitgridIslandDeviceRevokeView(store),
        SvitgridLocalPresetsView(),
        SvitgridPairLocalView(),
        *(view_cls() for view_cls in ISLAND_LAN_VIEWS),
        # The edge box's views answer 404 until a box is adopted.
        *(view_cls() for view_cls in EDGE_VIEWS),
        *(view_cls() for view_cls in ZIGBEE_LAN_VIEWS),
        # The Tuya Wi-Fi sockets Home Assistant controls (svitgrid D-4127).
        *(view_cls() for view_cls in TUYA_LAN_VIEWS),
        *(view_cls() for view_cls in BMS_LAN_VIEWS),
        *(view_cls() for view_cls in BOARD_LAN_VIEWS),
    ):
        # View routes are GLOBAL to hass.http and PERSIST across config-entry
        # reloads, but the _views_registered guard in hass.data[DOMAIN] is
        # cleared on unload. On a reload we re-enter here with the guard gone
        # and the routes still present, so aiohttp raises RuntimeError
        # ("Added route will never be executed, method GET is already
        # registered"). Swallow that — the existing route already serves.
        try:
            hass.http.register_view(view)
        except RuntimeError as err:
            if "already registered" not in str(err):
                raise
            _LOGGER.debug(
                "Reusing already-registered view %s: %s",
                type(view).__name__,
                err,
            )


def ensure_hello_view(hass) -> None:
    """Register :class:`SvitgridHelloView`, idempotently.

    Called from BOTH `async_setup` and the config flow's first step, because
    neither alone covers the install this view exists for. Home Assistant
    calls `async_setup` when the domain is set up, and a domain with no config
    entry and no YAML block is never set up — the integration is discovered
    and nothing more. So on a never-paired install, the one the Svitgrid app
    is scanning for, the route did not exist and `/api/svitgrid/hello`
    answered 404.

    Opening the Svitgrid config flow loads the integration, and is also the
    moment the pairing code appears on screen — so the flow registers it too,
    and the code the app prefills is the code the owner is looking at.

    Never raises. The view is a convenience for onboarding; a harness with no
    http component, or a route already registered by an earlier call, must not
    be a reason setup or a config flow fails.
    """
    http = getattr(hass, "http", None)
    if http is None:
        return
    # The LAN pairing views serve the same unpaired caller as /hello, so they
    # are registered with it: register_views() runs only once an entry exists.
    for view in (SvitgridHelloView(), SvitgridLocalPresetsView(), SvitgridPairLocalView()):
        try:
            http.register_view(view)
        except RuntimeError as err:
            # View routes are GLOBAL to hass.http and outlive a config-entry
            # reload, so a second registration raises "Added route will never
            # be executed". The existing route already serves.
            _LOGGER.debug("%s already registered: %s", type(view).__name__, err)
