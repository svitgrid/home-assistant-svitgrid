"""True island: the jobs the cloud command poller did, over the LAN.

True island is island mode on and the cloud copy off. The cloud then takes no
part in day-to-day operation (owner, 2026-10-15), so setup starts no command
poller, and whatever the poller used to carry reaches Home Assistant from the
app directly:

- `POST /api/svitgrid/island/cloud-copy` turns the cloud copy on or off.
- `POST /api/svitgrid/island/leave` leaves island mode.
- `POST /api/svitgrid/island/read-source` switches an inverter between the
  native harvest and the relay of Home Assistant's own sensors, the cloud's
  `set_read_source` command (svitgrid D-1848).
- `POST /api/svitgrid/keys/revoke` untrusts a signing key, and removes the
  island key of the phone it belongs to.
- `GET /api/svitgrid/island/status` says which of these this integration
  serves. An integration without it answers 404, and the app falls back to the
  cloud path.
- `POST /api/svitgrid/edge/adopt` and `POST /api/svitgrid/edge/forget` add
  and remove an edge box, and `GET /api/svitgrid/edge/status` reports each one
  (edge island mode). Adopting the first box is what opens the edge-facing
  views (`edge_api`); an install that never calls these sees no change.
- `POST /api/svitgrid/edge/leave` queues the phone-signed
  `clear_island_endpoint` that sends a box back to its cloud endpoint, and
  `GET /api/svitgrid/edge/commands/{command_id}` reports how a queued command
  stands.
- `POST /api/svitgrid/island/bms` keeps the battery packs a phone read, for
  the battery-temperature condition (svitgrid#1329).
- `POST /api/svitgrid/edge/keys/add` queues the phone-signed
  `add_trusted_key` for every adopted box, and revoking a key queues
  `revoke_trusted_key` for each of them.

The three writes carry the phone's island key in `X-Island-Key` and are
signed by a trusted admin key over the canonical JSON of `signedData`, exactly
as `POST /api/svitgrid/events` is. `signedData` names its `action`, so a
request signed for one endpoint is refused by the others, and carries a
`nonce` and a `ts` (epoch milliseconds): a `ts` more than five minutes from
this clock is `stale_request`, and a nonce seen before is `replayed`, also
after a restart (`signed_requests.py`).

The paths, fields, status codes and error codes are a contract shared with
the Svitgrid app (true-island-contract.md, 2026-10-15). Do not change one to
make a test pass.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntryState

from . import signed_requests
from .api_client import async_integration_version
from .battery_maintenance import battery_maintenance_store, valid_settings
from .bms_packs import valid_report as valid_bms_report
from .bms_roster import parse_semver
from .bms_temperature import has_bms_temperature, household_bms_states
from .command_auth import verify_signed_command
from .const import (
    ADD_TRUSTED_KEY_COMMAND,
    CONF_LOCAL_ONLY,
    DOMAIN,
    READINGS_DB_SUBDIR,
    REVOKE_TRUSTED_KEY_COMMAND,
)
from .edge_api import (
    EDGE_BOX_LOCK,
    add_inverter_payload,
    adopt_signing_for,
    board_state_of,
    command_answer,
    edge_refusals,
    edge_reset_answers,
)
from .edge_api import _entry_state as _edge_poll_state
from .entry_reload import update_entry_skipping_listener_reload
from .executors.smg_rule_write import is_rule_key
from .eybond_at.pi30_settings import CLOSED_MODELS
from .eybond_at.smg_settings import battery_rows_for, smg_no_public_source
from .file_log import LOG_SUBDIR
from .harvest.brand_commands import is_smg_priority_inverter, island_writes
from .harvest.event_evaluator import (
    SMG_RULE_ACTIONS,
    SMG_RULE_MODELS,
    SMG_RULE_PROTOCOL,
    fresh_inverter_reading,
    plausible_inverter_temperature,
)
from .harvest.reading_metrics import reading_metrics, valid_metric_condition
from .harvest.srne_settings import is_srne_model
from .harvest_config_apply import apply_read_source_change, probe_modbus_reachable
from .inverter_entry import harvest_config_from_api
from .island_auth import island_key_present_and_valid
from .island_send import run_island_send
from .keystore import EdgeBoxEntry, LastAdminKey
from .log_upload import UPLOAD_LOCK
from .settings_read_plan import ANENJI_MODELS, ANERN_MODELS
from .settings_sync import edge_control_settings, find_edge_settings_snapshot
from .signing import compute_key_id, public_key_from_hex
from .solar_strings import (
    solar_strings_if_readable,
    solar_strings_store,
    valid_name,
    valid_strings,
)
from .zigbee_devices import ZigbeeDeviceStore, device_id_for_ieee

_LOGGER = logging.getLogger(__name__)

# How far `ts` may be from this clock, either way.
MAX_CLOCK_SKEW_MS = 5 * 60 * 1000
# The transition switch for signed LAN writes without a `nonce` and `ts`
# (svitgrid D-2127). False: `/commands` and the event writes accept such a
# request from an older app and log a warning. Set it True in the add-on
# release that follows the minimum app build signing both; then they refuse
# it with 400 `bad_request`. A request that carries them is checked either way.
REQUIRE_SIGNED_WRITE_FRESHNESS = False

# What GET /api/svitgrid/island/status advertises. The app picks the LAN path
# for a job only when its capability is listed here. `rules`: the island
# scheduler runs a rule (recurrence "always"), so the app shows the Rules tab
# of a true island. An older integration raised KeyError on every rule.
CAPABILITIES = (
    "cloud_copy_lan",
    "leave_lan",
    "revoke_lan",
    "pair_extra_phone",
    "rules",
    # GET /api/svitgrid/settings serves every brand's snapshot and tells
    # not_read_yet from nothing_to_configure; an app reads a 404 from a host
    # without it as "host too old".
    "settings_lan",
    # POST /api/svitgrid/island/bms keeps a phone-read BMS report for the
    # battery-temperature condition (svitgrid#1329). An app routes its report
    # here on a true island only when this is listed.
    "bms_report_lan",
    # POST /api/svitgrid/island/read-source switches an inverter between the
    # native harvest and the relay of HA's own sensors (svitgrid D-1848). Each
    # Home Assistant inverter's advert names its `readSource`.
    "read_source_lan",
    # The island Telegram bot sends a rule's start and stop notices
    # (svitgrid D-2151), so the app stops saying they need the cloud.
    "rule_notices",
    # POST /api/svitgrid/edge/box-command queues a board command for one
    # edge box (`board_lan`, svitgrid #1312).
    "edge_box_commands",
    # POST /api/svitgrid/island/solar-strings keeps each inverter's string
    # setup, and the island Telegram bot runs the cloud's string-outage rule
    # on it (svitgrid D-2155). The app sends the strings only when listed.
    "string_outage",
    # POST /api/svitgrid/island/battery-maintenance keeps each inverter's
    # maintenance settings, and the island runs the cloud's due check on a
    # battery_maintenance_charge event, on the register path and an edge
    # box's priority profile alike (svitgrid D-2163). The app sends the
    # settings, and stops calling the charge a gap, only when listed.
    "maintenance_charge",
    # POST /api/svitgrid/island/history-grant takes the history grant a
    # local-only entry uploads an edge island's box history with on the way
    # back (svitgrid D-2313). The app mints one only when this is listed.
    "history_grant",
    # A rule's `releaseSustainMinutes` delays its end apart from its start
    # (svitgrid D-2700). The app offers a start with no wait only when listed.
    "rule_release_wait",
    # A `smart_device` action's `leaveAsIs` keeps its sockets as the rule set
    # them (svitgrid D-3959). The app offers the choice only when listed.
    "rule_socket_leave",
    # A Deye's `battery_charge_current` action follows the battery level with
    # `steps` (svitgrid D-4318). The app offers them only when listed.
    "rule_charge_steps",
)

ACTION_SET_CLOUD_COPY = "set_cloud_copy"
ACTION_LEAVE_ISLAND = "leave_island"
ACTION_SET_READ_SOURCE = "set_read_source"
ACTION_REVOKE_KEY = "revoke_key"
# `POST /api/svitgrid/trust-key`, served by http_views.SvitgridTrustKeyView.
ACTION_TRUST_KEY = "trust_key"
ACTION_EDGE_ADOPT = "edge_adopt"
ACTION_EDGE_FORGET = "edge_forget"
ACTION_EDGE_LEAVE = "edge_leave"
ACTION_EDGE_KEY_ADD = "edge_key_add"
ACTION_BMS_REPORT = "bms_report"
ACTION_SOLAR_STRINGS = "solar_strings"
ACTION_BATTERY_MAINTENANCE = "battery_maintenance"
ACTION_HISTORY_GRANT = "history_grant"
# The box command `/edge/leave` queues (`edge_pair_code.json` `commands.clear`).
EDGE_LEAVE_COMMAND = "clear_island_endpoint"

# The per-inverter keys of an `edge_adopt` body kept on the box's entry: the
# box's own harvest config, as the cloud holds it. `build_edge_config` serves
# them back to the box and the reading pipeline reads its calibration here.
EDGE_ADOPT_INVERTER_KEYS = (
    "inverterId",
    "modelId",
    "protocolId",
    "transport",
    "ipAddress",
    "loggerSerial",
    "collectorSerial",
    "slaveId",
    "phases",
    "hasBattery",
    "pvStrings",
    "batteryCapacityWh",
    "batterySignInverted",
    "powerScaleOverrides",
)


def is_true_island(
    data: Mapping[str, Any], *, options: Mapping[str, Any] | None = None, has_island_key: bool
) -> bool:
    """True when the cloud takes no part in this entry's daily operation.

    A local-only entry always is: it has no account. A cloud-paired entry is
    when its cloud copy is off, as long as some phone holds an island key.
    With no island key nothing can reach the install over the LAN, and
    stopping the cloud command channel would strand it.
    """
    if data.get(CONF_LOCAL_ONLY):
        return True
    cloud_copy = data.get("cloud_ingest_enabled", (options or {}).get("cloud_ingest_enabled", True))
    return not cloud_copy and has_island_key


def _now_ms() -> int:
    """Epoch milliseconds. Seam for tests to pin the clock."""
    return int(time.time() * 1000)


def _json_error(status: int, error: str, **extra) -> web.Response:
    return web.Response(
        status=status,
        text=json.dumps({"error": error, **extra}),
        content_type="application/json",
    )


async def _island_key_ok(request) -> bool:
    hass = request.app["hass"]
    keystore = hass.data.get(DOMAIN, {}).get("keystore")
    island_keys = await keystore.async_get_island_keys() if keystore is not None else []
    return island_key_present_and_valid(request, island_keys)


async def signed_lan_request(request, action: str) -> tuple[dict | None, web.Response | None]:
    """Authenticate a signed management request.

    Returns `(signedData, None)` on success, or `(None, error response)`. The
    order is fixed: island key, body, signature, action, clock, nonce. The
    nonce is spent only by a request that passed everything before it, so a
    stranger cannot burn the app's nonces with unsigned requests.
    """
    hass = request.app["hass"]
    if not await _island_key_ok(request):
        return None, _json_error(401, "unauthorized")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None, _json_error(400, "bad_request")
    if not isinstance(body, dict):
        return None, _json_error(400, "bad_request")
    signing_key_id = body.get("signingKeyId")
    signed = body.get("signedData")
    signature = body.get("signature")
    if (
        not isinstance(signing_key_id, str)
        or not signing_key_id
        or not isinstance(signed, dict)
        or not isinstance(signature, str)
        or not signature
    ):
        return None, _json_error(400, "bad_request")

    keystore = hass.data.get(DOMAIN, {}).get("keystore")
    state = await keystore.load() if keystore is not None else None
    trusted = state.trusted_public_keys_hex if state is not None else {}
    if not verify_signed_command(trusted, signing_key_id, signed, signature):
        return None, _json_error(403, "signature_invalid")

    if signed.get("action") != action:
        return None, _json_error(400, "bad_request", detail=f"action must be {action}")
    error = await _freshness_error(hass, signed)
    if error is not None:
        return None, error
    return signed, None


async def _freshness_error(hass, signed: Mapping) -> web.Response | None:
    """Check the signed `nonce` and `ts`, and spend the nonce.

    None when both are well formed, `ts` is within the clock-skew window and
    the nonce is new; otherwise the error response. Call it only after the
    signature and every binding passed, so an unsigned request spends nothing.
    """
    nonce = signed.get("nonce")
    ts = signed.get("ts")
    if not isinstance(nonce, str) or not nonce or len(nonce) > 256:
        return _json_error(400, "bad_request", detail="nonce must be a string")
    if isinstance(ts, bool) or not isinstance(ts, int | float):
        return _json_error(400, "bad_request", detail="ts must be epoch milliseconds")
    now_ms = _now_ms()
    if abs(now_ms - ts) > MAX_CLOCK_SKEW_MS:
        return _json_error(403, "stale_request")
    taken = await signed_requests.async_spend(
        hass,
        f"nonce:{nonce}",
        until_ms=int(ts) + MAX_CLOCK_SKEW_MS,
        now_ms=now_ms,
        stamp_ms=ts,
    )
    if taken == signed_requests.LOST:
        return _json_error(403, "stale_request")
    return None if taken == signed_requests.NEW else _json_error(403, "replayed")


async def signed_write_freshness_error(hass, signed: Mapping, route: str) -> web.Response | None:
    """Refuse a replayed or stale signed LAN write (svitgrid D-2127).

    For `POST /api/svitgrid/commands` and the signed event writes
    (`POST /api/svitgrid/events`, `PUT` and `DELETE /api/svitgrid/events/{id}`),
    which sign `{command, payload}` or the event itself rather than a
    `signedData` with an `action`. The app signs a `nonce` and `ts` into it
    from the build that fixed D-2127; this applies the same checks as
    `signed_lan_request`: `403 stale_request` and `403 replayed`.

    A signed body with neither key comes from an app that predates them. It
    is accepted and logged while `REQUIRE_SIGNED_WRITE_FRESHNESS` is False,
    and refused as `400 bad_request` once it is True. A body with only one of
    the two is malformed either way.
    """
    if "nonce" not in signed and "ts" not in signed:
        if REQUIRE_SIGNED_WRITE_FRESHNESS:
            return _json_error(400, "bad_request", detail="ts must be epoch milliseconds")
        _LOGGER.warning(
            "%s: signed request carries no nonce or ts (app predates svitgrid D-2127); "
            "accepted during the transition, but it could be replayed",
            route,
        )
        return None
    return await _freshness_error(hass, signed)


def _entries(hass) -> list:
    return list(hass.config_entries.async_entries(DOMAIN))


def _cloud_copy_of(entry) -> bool:
    if entry.data.get(CONF_LOCAL_ONLY):
        return False
    return bool(
        entry.data.get("cloud_ingest_enabled", entry.options.get("cloud_ingest_enabled", True))
    )


def _set_cloud_copy(hass, entries: list, enabled: bool) -> int:
    """Write `cloud_ingest_enabled` on `entries` and reload each that changed.

    Never awaits the reload: it tears this integration down, and the caller's
    response must not wait on its own teardown. Returns how many changed.
    """
    changed = 0
    for entry in entries:
        if _cloud_copy_of(entry) == enabled:
            continue
        # The reload below is the only one: skip the update listener's.
        update_entry_skipping_listener_reload(
            hass, entry, {**entry.data, "cloud_ingest_enabled": enabled}
        )
        hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
        changed += 1
    return changed


class SvitgridIslandCloudCopyView(HomeAssistantView):
    """POST /api/svitgrid/island/cloud-copy — turn the cloud copy on or off.

    `signedData`: `{action: "set_cloud_copy", enabled: bool, nonce, ts}`.
    The app asks the API first, which answers 402 without a plan, and tells
    Home Assistant only after the API agreed. Turning it on reloads the entry
    and starts the cloud loops; turning it off reloads it into true island.
    A local-only entry has no cloud account: `enabled: true` is 409
    `no_cloud_identity`.
    """

    url = "/api/svitgrid/island/cloud-copy"
    name = "api:svitgrid:island:cloud-copy"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_SET_CLOUD_COPY)
        if error is not None:
            return error
        enabled = signed.get("enabled")
        if not isinstance(enabled, bool):
            return _json_error(400, "bad_request", detail="enabled must be a boolean")
        hass = request.app["hass"]
        entries = _entries(hass)
        if not entries:
            return _json_error(404, "no_config_entry")
        cloud_entries = [e for e in entries if not e.data.get(CONF_LOCAL_ONLY)]
        if enabled and not cloud_entries:
            return _json_error(409, "no_cloud_identity")
        changed = _set_cloud_copy(hass, cloud_entries, enabled)
        if enabled:
            await _forget_telegram_households(hass, cloud_entries)
        _LOGGER.info("Cloud copy set to %s over the LAN (%d entry/ies reloaded)", enabled, changed)
        return web.json_response({"ok": True, "cloudCopy": enabled})


class SvitgridIslandLeaveView(HomeAssistantView):
    """POST /api/svitgrid/island/leave — leave island mode.

    `signedData`: `{action: "leave_island", nonce, ts}`. The same effect as
    the cloud's `disable_island` command: the cloud copy goes on, the entry
    reloads and the cloud loops start. Island keys stay, as they do for
    `disable_island`. A local-only entry has no cloud to return to: 409
    `no_cloud_identity`.
    """

    url = "/api/svitgrid/island/leave"
    name = "api:svitgrid:island:leave"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        _, error = await signed_lan_request(request, ACTION_LEAVE_ISLAND)
        if error is not None:
            return error
        hass = request.app["hass"]
        entries = _entries(hass)
        if not entries:
            return _json_error(404, "no_config_entry")
        cloud_entries = [e for e in entries if not e.data.get(CONF_LOCAL_ONLY)]
        if not cloud_entries:
            return _json_error(409, "no_cloud_identity")
        changed = _set_cloud_copy(hass, cloud_entries, True)
        await _hand_telegram_back(hass, cloud_entries)
        _LOGGER.info("Left island mode over the LAN (%d entry/ies reloaded)", changed)
        return web.json_response({"ok": True})


class SvitgridIslandReadSourceView(HomeAssistantView):
    """POST /api/svitgrid/island/read-source — native harvest or relay.

    `signedData`: `{action: "set_read_source", inverterId, mode:
    "native"|"relay", harvestConfig?, nonce, ts}`, the payload of the cloud's
    `set_read_source` command (`command_poller`), which a true island never
    polls. `relay` clears the inverter's `harvest_config` and reads Home
    Assistant's own entities through its `entity_map`, so Svitgrid stops
    holding the logger's one connection and HA's Solarman integration can run
    beside it; `native` needs `harvestConfig` with an `ip` and a `port` it can
    connect to. The entry reloads after the response.

    Errors: 400 `bad_request`, 404 `unknown_inverter`, 409 `no_entity_map`
    (relay would leave the inverter reading nothing), 409 `probe_failed` (the
    native endpoint does not answer).
    """

    url = "/api/svitgrid/island/read-source"
    name = "api:svitgrid:island:read-source"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_SET_READ_SOURCE)
        if error is not None:
            return error
        inverter_id = signed.get("inverterId")
        mode = signed.get("mode")
        if not isinstance(inverter_id, str) or not inverter_id:
            return _json_error(400, "bad_request", detail="inverterId must be a string")
        if mode not in ("native", "relay"):
            return _json_error(400, "bad_request", detail="mode must be native or relay")
        harvest_wire = signed.get("harvestConfig")
        if mode == "native" and (
            not isinstance(harvest_wire, dict)
            or not isinstance(harvest_wire.get("ip"), str)
            or not harvest_wire.get("ip")
            or isinstance(harvest_wire.get("port"), bool)
            or not isinstance(harvest_wire.get("port"), int)
        ):
            return _json_error(
                400, "bad_request", detail="native needs harvestConfig with ip and port"
            )

        hass = request.app["hass"]
        found = next(
            (
                (entry, inverter)
                for entry in _entries(hass)
                for inverter in entry.data.get("inverters") or []
                if isinstance(inverter, dict) and inverter.get("inverter_id") == inverter_id
            ),
            None,
        )
        if found is None:
            return _json_error(404, "unknown_inverter")
        entry, inverter = found

        harvest_config = None
        if mode == "relay":
            if not inverter.get("entity_map"):
                return _json_error(409, "no_entity_map")
        else:
            if not await probe_modbus_reachable(harvest_wire["ip"], harvest_wire["port"]):
                return _json_error(409, "probe_failed")
            # The defaults and the converter the cloud command's arm uses.
            harvest_config = {
                "protocol": "solarman_v5",
                "slave_id": 1,
                "model_id": None,
                "logger_serial": "",
                **harvest_config_from_api(harvest_wire),
            }

        await apply_read_source_change(hass, entry, inverter_id, harvest_config)
        _LOGGER.info("Read source of %s set to %s over the LAN", inverter_id, mode)
        return web.json_response({"ok": True, "inverterId": inverter_id, "mode": mode})


async def _forget_telegram_households(hass, entries: list) -> None:
    """Forget the island Telegram state of households the cloud copy now covers.

    The cloud sends their alerts from now on (spec decision 8). Dropping the
    detector state means a later return to island starts fresh, so it never
    sends a second restore for an outage the cloud already closed.
    """
    # The Telegram package imports this module.
    from .telegram.runtime import household_key
    from .telegram.views import runtime_for

    state = (hass.data.get(DOMAIN) or {}).get("telegram_state")
    if state is None:
        return
    await runtime_for(hass, state).drop_households({household_key(e) for e in entries})


async def _hand_telegram_back(hass, left: list) -> None:
    """The station stops sending island Telegram alerts for the entries that left.

    Their readings already feed nothing, since the cloud copy is on. When no
    entry on the install stays a full island, the station changes hands: its
    bot, chats and queue go, as the spec's "When the station changes hands"
    says. Otherwise the households that left are forgotten.
    """
    # The Telegram package imports this module.
    from .telegram.runtime import household_key
    from .telegram.views import runtime_for

    state = (hass.data.get(DOMAIN) or {}).get("telegram_state")
    if state is None:
        return
    if all(_cloud_copy_of(e) for e in _entries(hass)):
        await state.clear()
        return
    await runtime_for(hass, state).drop_households({household_key(e) for e in left})


class SvitgridKeysRevokeView(HomeAssistantView):
    """POST /api/svitgrid/keys/revoke — untrust a signing key.

    `signedData`: `{action: "revoke_key", keyId, boxCommand?, nonce, ts}`.
    `boxCommand` is `{payload: {keyIdToRevoke: keyId}, signature,
    signerKeyId}`, the phone's signature for the edge boxes, which the boxes'
    revoke carries (svitgrid D-2380). When the key
    belongs to a phone paired over the LAN, that phone's island key goes too,
    so it can neither sign nor read. 409 `last_admin_key` when it is the only
    trusted key: nothing could sign a command or a calendar write afterwards.
    An unknown key id is not an error.
    """

    url = "/api/svitgrid/keys/revoke"
    name = "api:svitgrid:keys:revoke"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        _, error = await revoke_signed_key(request)
        if error is not None:
            return error
        return web.json_response({"ok": True})


async def revoke_signed_key(
    request, *, path_key_id: str | None = None
) -> tuple[dict[str, Any] | None, web.Response | None]:
    """Run a signed `revoke_key` request. Returns `(outcome, None)` or
    `(None, error response)`; `outcome` is `async_revoke_signing_key`'s.

    Shared by `POST /api/svitgrid/keys/revoke` and its alias
    `DELETE /api/svitgrid/trust-key/{id}`. With `path_key_id`, the signed
    `keyId` must name the same key, so a signature for one key cannot be
    sent to another key's path.
    """
    signed, error = await signed_lan_request(request, ACTION_REVOKE_KEY)
    if error is not None:
        return None, error
    key_id = signed.get("keyId")
    if not isinstance(key_id, str) or not key_id:
        return None, _json_error(400, "bad_request", detail="keyId must be a string")
    if path_key_id is not None and key_id != path_key_id:
        return None, _json_error(400, "bad_request", detail="keyId must match the path")
    hass = request.app["hass"]
    keystore = hass.data.get(DOMAIN, {}).get("keystore")
    if keystore is None:
        return None, _json_error(503, "unavailable")
    try:
        outcome = await keystore.async_revoke_signing_key(key_id)
    except LastAdminKey:
        return None, _json_error(409, "last_admin_key")
    _LOGGER.info(
        "Revoked signing key %s over the LAN (untrusted=%s, island device=%s)",
        key_id,
        outcome["untrusted"],
        outcome["deviceId"],
    )
    # A revoked phone's Telegram chat goes with its island key.
    from .telegram.views import unlink_device

    await unlink_device(hass, outcome["deviceId"])
    # An older box takes a revocation without a signature (`command_auth.c`);
    # since S3 2.182.0 it refuses one (`signature_required`) and keeps the
    # key in one of its five places (svitgrid D-2380). The phone's signature
    # for the box, `boxCommand`, travels untouched when it names this key. A
    # box that never held the key acks it as a no-op.
    await _enqueue_for_every_box(
        hass,
        REVOKE_TRUSTED_KEY_COMMAND,
        {"keyIdToRevoke": key_id},
        signing=_box_revoke_signing(signed.get("boxCommand"), key_id),
        source="revoke",
    )
    return outcome, None


def _box_revoke_signing(raw, key_id: str) -> dict | None:
    """The phone's `{signature, signerKeyId}` for the box's revoke of
    `key_id`, from the revoke's `boxCommand` (`payload` exactly
    `{keyIdToRevoke: key_id}`). None for anything else, and the box then gets
    the revoke unsigned, as before."""
    if not isinstance(raw, dict):
        return None
    signature = raw.get("signature")
    signer = raw.get("signerKeyId")
    if raw.get("payload") != {"keyIdToRevoke": key_id}:
        return None
    if not isinstance(signature, str) or not signature:
        return None
    if not isinstance(signer, str) or not signer:
        return None
    return {"signature": signature, "signerKeyId": signer}


async def _enqueue_for_every_box(
    hass, command: str, payload: dict, *, signing: dict | None, source: str
) -> dict[str, str] | None:
    """Queue `command` for every adopted edge box. Returns `{deviceId:
    commandId}`, empty with no box adopted, or None when boxes are adopted
    and no queue is running."""
    keystore = hass.data.get(DOMAIN, {}).get("keystore")
    state = await keystore.load() if keystore is not None else None
    device_ids = list(state.edge_boxes) if state is not None else []
    if not device_ids:
        return {}
    # The queue the box drains on its poll (`EdgeCommandsPollView`).
    queue = (_edge_poll_state(hass) or {}).get("edge_queue")
    if queue is None:
        _LOGGER.warning(
            "No edge command queue: %s not sent to %d box(es)", command, len(device_ids)
        )
        return None
    return {
        device_id: await queue.async_enqueue(
            device_id, command, payload, signing=signing, inverter_id=None, source=source
        )
        for device_id in device_ids
    }


class SvitgridIslandStatusView(HomeAssistantView):
    """GET /api/svitgrid/island/status — what this station is, and what it serves.

    Island key only: no HA session, no signature. `capabilities` tells the app
    which jobs go over the LAN; an integration older than this view answers
    404, and the app uses the cloud path.

    Each inverter's `strings` are its solar strings as stored, `[]` with none,
    so a phone can tell that they are not the cloud's any more. The key is
    absent while the store cannot be read, as from an older integration.
    """

    url = "/api/svitgrid/island/status"
    name = "api:svitgrid:island:status"
    requires_auth = False

    async def get(self, request) -> web.Response:  # noqa: D102
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        hass = request.app["hass"]
        entries = _entries(hass)
        if not entries:
            return _json_error(404, "no_config_entry")
        entry = entries[0]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        has_island_key = bool(await keystore.async_get_island_keys()) if keystore else False
        body = {
            "cloudCopy": _cloud_copy_of(entry),
            "localOnly": bool(entry.data.get(CONF_LOCAL_ONLY)),
            "trueIsland": is_true_island(
                entry.data, options=entry.options, has_island_key=has_island_key
            ),
            "version": await async_integration_version(hass),
            "capabilities": list(CAPABILITIES),
        }
        state = await keystore.load() if keystore is not None else None
        boxes = list(state.edge_boxes.values()) if state is not None else []
        if boxes:
            # Only once a box is adopted: an install without one answers as before.
            body["edgeBoxes"] = [
                {k: status[k] for k in _ISLAND_STATUS_BOX_KEYS if k in status}
                for status in [await _box_status(hass, box) for box in boxes]
            ]
            body["pendingBoxKeys"] = await keystore.async_list_pending_box_keys()
        inverters = _inverter_adverts(hass, boxes)
        for box in boxes:
            for key in box.inverter_ids:
                adopted = box.inverters.get(key) or {}
                if is_smg_priority_inverter(adopted):
                    snapshot = await edge_control_settings(hass, key)
                    inverters[key].update(island_writes(adopted, snapshot))
            await _advertise_edge_srne_schedule(hass, box, inverters)
        await _advertise_condition_types(hass, entry, inverters, edge_island=bool(boxes))
        strings = await solar_strings_if_readable(hass)
        if strings is not None:
            for inverter_id, advert in inverters.items():
                layout = strings.layout(inverter_id)
                advert["strings"] = layout["strings"] if layout is not None else []
        if inverters:
            body["inverters"] = inverters
        return web.json_response(body)


def _inverter_adverts(hass, boxes: list[EdgeBoxEntry]) -> dict[str, dict]:
    """What the island writes for each inverter, keyed by inverter id.

    An edge box's inverter lists `writableActions` and `modes` from its brand
    (`island_writes`). One Home Assistant harvests names only its host: with
    no `writableActions` the app keeps the rule it has always applied, so an
    install without a box sees no change.
    """
    adverts: dict[str, dict] = {}
    for entry in _entries(hass):
        state = (hass.data.get(DOMAIN) or {}).get(entry.entry_id) or {}
        for inverter in entry.data.get("inverters") or []:
            inverter_id = inverter.get("inverter_id") if isinstance(inverter, dict) else None
            if isinstance(inverter_id, str) and inverter_id:
                adverts[inverter_id] = {
                    "host": "ha",
                    # The app's read-source switch reads it on a true island.
                    "readSource": "native" if inverter.get("harvest_config") else "relay",
                    **_native_smg_writes(
                        state.get("eybond_hub"),
                        inverter,
                        (state.get("settings_snapshots") or {}).get(inverter_id),
                    ),
                    **_native_srne_writes(inverter),
                    **_native_anern_writes(inverter),
                }
    for box in boxes:
        for inverter_id in box.inverter_ids:
            adopted = box.inverters.get(inverter_id) or {}
            adverts[inverter_id] = {"host": "edge", **island_writes(adopted)}
    return adverts


# The SRNE schedule action (svitgrid D-4094): the add-on writes it over its
# own Solarman or Modbus TCP link (harvest/srne_settings.py), and an adopted
# Edge board from S3 2.207.0, the first release with the SRNE writer.
SRNE_SCHEDULE_ACTION = "srne_schedule"
_SRNE_NATIVE_PROTOCOLS = ("solarman_v5", "modbus_tcp")
_SRNE_SCHEDULE_MIN_S3 = (2, 207, 0)


def _native_srne_writes(inverter: dict) -> dict:
    config = inverter.get("harvest_config") or {}
    if (
        not isinstance(config, dict)
        or not is_srne_model(config.get("model_id"))
        or config.get("protocol") not in _SRNE_NATIVE_PROTOCOLS
    ):
        return {}
    return {"writableActions": [SRNE_SCHEDULE_ACTION], "modes": []}


def _native_anern_writes(inverter: dict) -> dict:
    """No rule and no calendar mode. Without this the app would offer its own."""
    model_id = (inverter.get("harvest_config") or {}).get("model_id")
    no_rules = model_id in ANERN_MODELS or model_id in CLOSED_MODELS
    return {"writableActions": [], "modes": []} if no_rules else {}


async def _advertise_edge_srne_schedule(hass, box: EdgeBoxEntry, adverts: dict[str, dict]) -> None:
    """List the schedule action for a box's SRNE 12 kW once the box runs S3
    2.207.0 or later; the add-on relays the commands to it."""
    srne = [
        key
        for key in box.inverter_ids
        if is_srne_model((box.inverters.get(key) or {}).get("modelId"))
    ]
    if not srne:
        return
    store = _first_store(hass)
    contact = (await store.get_edge_box_state(box.device_id) if store is not None else None) or {}
    version = parse_semver(contact.get("version"))
    if version is None or version < _SRNE_SCHEDULE_MIN_S3:
        return
    for key in srne:
        actions = adverts[key].setdefault("writableActions", [])
        if SRNE_SCHEDULE_ACTION not in actions:
            actions.append(SRNE_SCHEDULE_ACTION)


def _native_smg_writes(hub, inverter: dict, snapshot: dict | None = None) -> dict:
    """The writes of an Anenji this integration reads over its own collector
    (svitgrid D-3873, D-4097): the catalogue actions whose keys the connected
    unit has. Protocol 11 has all three in its catalogue. On protocols 1, 2
    and Com A11 the rule keys are battery rows, which open only for the
    evidenced unit at its pack; the Com A11 SOC pair is a catalogue pair.
    Nothing otherwise, so the app keeps its rule for the inverter.

    ``actionBounds`` carries the SOC pair's range and the owner's own pair
    from *snapshot*, the last settings read, as the cloud capability does.
    The executor checks the cut-off again on a fresh read before it writes."""
    config = inverter.get("harvest_config") or {}
    if not isinstance(config, dict) or config.get("model_id") not in SMG_RULE_MODELS or hub is None:
        return {}
    session = hub.session_for(config.get("inverter_serial"))
    identity = getattr(session, "identity", None)
    protocol = getattr(identity, "protocol_number", None)
    actions = _smg_rule_actions_for(identity, config)
    if not actions:
        return {}
    advert: dict = {"writableActions": actions, "modes": []}
    soc = _smg_soc_bounds(snapshot, protocol) if "smg_soc_thresholds" in actions else None
    if soc is not None:
        advert["actionBounds"] = {"smg_soc_thresholds": soc}
    return advert


def _smg_rule_actions_for(identity, config: dict) -> list[str]:
    """The rule actions whose keys this unit's catalogue or rows hold."""
    protocol = getattr(identity, "protocol_number", None)
    if protocol == SMG_RULE_PROTOCOL:
        # svitgrid D-4092 (R-105): no public source backs the three actions'
        # rows on this device type.
        if smg_no_public_source(
            protocol,
            getattr(identity, "device_type", None),
            "maxChargeCurrent",
            (getattr(identity, "firmware", "") or "").strip() or None,
        ):
            return []
        return list(SMG_RULE_ACTIONS)
    if protocol not in (1, 2, 3, 4, 5, 6):
        return []
    device_type = getattr(identity, "device_type", None)
    if type(device_type) is not int:
        # No device type, no identity to check the rows against.
        return []
    firmware = getattr(identity, "firmware", "") or ""
    unit = {
        "protocolNumber": protocol,
        "deviceType": device_type,
        # The classic rows match the firmware exactly, padding included.
        "firmware": firmware if device_type in (0x3501, 0x2300) else firmware.strip(),
    }
    try:
        pack = int(config.get("battery_nominal_voltage", 24))
    except (TypeError, ValueError):
        return []
    keys = {row.key for row in battery_rows_for(unit, pack)}
    if protocol in (3, 4, 5, 6):
        keys |= {"socBackToUtility", "socBackToBattery"}
    bases = {
        "battery_charge_current": ("maxChargeCurrent",),
        "grid_charge_current": ("maxMainsChargeCurrent",),
        "smg_soc_thresholds": ("socBackToUtility", "socBackToBattery"),
    }
    return [
        action
        for action in SMG_RULE_ACTIONS
        if all(any(is_rule_key(k) and k.startswith(b) for k in keys) for b in bases[action])
    ]


# The SOC pair's registers per map (svitgrid D-3873, D-4097): the battery
# type and its Lib value, back-to-grid, back-to-battery and the low DC
# cut-off. Protocols 1, 2 and 11 share the 300 block; Com A11 uses the 600.
_SMG_SOC_WORDS = {"type": 322, "grid": 341, "battery": 342, "cutoff": 343}
_SMG_SOC_WORDS_A11 = {"type": 630, "grid": 647, "battery": 648, "cutoff": 650}
_SMG_BATTERY_LIB = 8


def _smg_soc_bounds(snapshot: dict | None, protocol: int | None = SMG_RULE_PROTOCOL) -> dict | None:
    """The SOC pair's range and owner pair from an SMG settings read, or None
    when the read is missing, from another map, not a Lib battery, or holds a
    word outside 0..100."""
    body = (snapshot or {}).get("body") if isinstance(snapshot, dict) else None
    if not isinstance(body, dict) or body.get("protocolNumber") != protocol:
        return None
    addresses = _SMG_SOC_WORDS_A11 if protocol in (3, 4, 5, 6) else _SMG_SOC_WORDS
    words: dict[int, int] = {}
    for block in body.get("blocks") or []:
        start = block.get("startRegister") if isinstance(block, dict) else None
        registers = block.get("registers") if isinstance(block, dict) else None
        if type(start) is int and isinstance(registers, list):
            words.update({start + i: w for i, w in enumerate(registers) if type(w) is int})
    held = {name: words.get(address) for name, address in addresses.items()}
    if held["type"] != _SMG_BATTERY_LIB:
        return None
    if any(held[k] is None or not 0 <= held[k] <= 100 for k in ("grid", "battery", "cutoff")):
        return None
    return {
        "minSoc": held["cutoff"] + 1,
        "maxSoc": 100,
        "currentBackToGridSoc": held["grid"],
        "currentBackToBatterySoc": held["battery"],
    }


# The Zigbee conditions an edge island evaluates from its boxes' devices
# (svitgrid D-2161), in the app's order.
_ZIGBEE_CONDITION_TYPES = (
    "zigbee_temperature",
    "zigbee_humidity",
    "zigbee_socket_power",
    "zigbee_socket_on",
)


async def _advertise_condition_types(
    hass, entry, adverts: dict[str, dict], *, edge_island: bool = False
) -> None:
    """Add `conditionTypes`, the measured conditions the island scheduler
    evaluates, to each inverter's advert (svitgrid#1328).

    The app hides both as cloud-only on a true island unless the advert names
    them, so each is named only where it can fire, as the API decides
    `hasInverterTemperature` and `hasBmsTemperature`:

    - `inverter_temperature` for an inverter whose latest fresh reading holds a
      plausible temperature (-40..120 degC);
    - `bms_temperature` for every inverter once an adopted box, or a phone
      over `POST /api/svitgrid/island/bms`, reports a pack with a labelled
      cell sensor, fresh or not: it is the household's.

    On an edge island (*edge_island*) every inverter also lists the four
    Zigbee conditions, after those: the scheduler reads them from the boxes'
    devices (svitgrid D-2161). A Home Assistant island with no box has no
    Svitgrid Zigbee device, so its advert is as before.

    An inverter with none has no `conditionTypes`, as before.
    """
    if not adverts:
        return
    state = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    hot: set[str] = set()
    metrics = {}
    store = state.get("store")
    if store is not None:
        try:
            now = datetime.now(UTC)
            for row in await store.live_snapshot():
                payload = row.get("payload") or {}
                if not fresh_inverter_reading(payload, now):
                    continue
                metrics[row.get("inverterId")] = list(reading_metrics(payload))
                if plausible_inverter_temperature(payload.get("inverterTemperature")) is not None:
                    hot.add(row.get("inverterId"))
        except Exception:  # noqa: BLE001
            _LOGGER.warning("island status: reading the live readings failed", exc_info=True)
    bms = False
    packs = state.get("bms_packs")
    phones = hass.data.get(DOMAIN, {}).get("bms_report_store")
    if packs is not None or phones is not None:
        try:
            bms = has_bms_temperature(
                household_bms_states(
                    await packs.async_states() if packs is not None else None,
                    await phones.async_phone_states() if phones is not None else None,
                )
            )
        except Exception:  # noqa: BLE001
            _LOGGER.warning("island status: reading the BMS reports failed", exc_info=True)
    for inverter_id, advert in adverts.items():
        types = [
            t
            for t, has in (("inverter_temperature", inverter_id in hot), ("bms_temperature", bms))
            if has
        ]
        if metrics.get(inverter_id):
            types.insert(0, "reading_value")
            advert["readingConditions"] = {"metrics": metrics[inverter_id]}
        if edge_island:
            types.extend(_ZIGBEE_CONDITION_TYPES)
        if types:
            advert["conditionTypes"] = types


async def accepts_event_metrics(hass, event: dict, keystore) -> bool:
    """Check the signed target against its own fresh reading at save time."""
    config = event.get("config")
    if not isinstance(config, dict):
        return True
    conditions = config.get("customConditions") or []
    if not isinstance(conditions, list):
        return False
    measured = [c for c in conditions if isinstance(c, dict) and c.get("type") == "reading_value"]
    if not measured:
        return True
    target = event.get("inverterId")
    if not isinstance(target, str) or not target or not all(map(valid_metric_condition, measured)):
        return False
    # A missing measurement must never prevent disabling and restoring a rule.
    if event.get("enabled", True) is False:
        return True
    entries = _entries(hass)
    state = await keystore.load()
    boxes = list(getattr(state, "edge_boxes", {}).values())
    if not entries or target not in _inverter_adverts(hass, boxes):
        return False
    store = hass.data[DOMAIN].get(entries[0].entry_id, {}).get("store")
    if store is None:
        return False
    try:
        rows = await store.live_snapshot()
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Could not read inverter measurements for event validation", exc_info=True)
        return False
    for row in rows:
        if row.get("inverterId") == target:
            reading = row.get("payload") or {}
            if not fresh_inverter_reading(reading, datetime.now(UTC)):
                return False
            metrics = reading_metrics(reading)
            return all(c["metric"] in metrics for c in measured)
    return False


def _valid_phone_report(value) -> dict | None:
    """The phone's report when the cloud's `BmsReportSchema` would take its
    packs, `removed` and `clear`, else None."""
    report = valid_bms_report(value)
    if report is None:
        return None
    removed = report.get("removed")
    if removed is not None and (
        not isinstance(removed, list)
        or not all(isinstance(r, str) for r in removed)
        or len(removed) > 64
    ):
        return None
    if report.get("clear") is not None and not isinstance(report["clear"], bool):
        return None
    return report


class SvitgridIslandBmsReportView(HomeAssistantView):
    """POST /api/svitgrid/island/bms — the battery packs a phone read.

    `signedData`: `{action: "bms_report", inverterId, report, nonce, ts}`,
    `report` the body the phone posts to the cloud's
    `POST /inverters/{id}/bms` (`BmsReportSchema`). On a true island that
    POST reaches nothing the island scheduler sees, so the phone posts here
    (svitgrid#1329). Kept as the cloud keeps `inverters/{id}.bms`
    (`BmsPackStore.async_store_phone_report`), and read only by the
    battery-temperature condition, a box's copy of a pack winning.

    404 `unknown_inverter` for an inverter this station does not serve, 503
    `unavailable` before the store exists.
    """

    url = "/api/svitgrid/island/bms"
    name = "api:svitgrid:island:bms"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_BMS_REPORT)
        if error is not None:
            return error
        hass = request.app["hass"]
        inverter_id = signed.get("inverterId")
        if not isinstance(inverter_id, str) or not inverter_id:
            return _json_error(400, "bad_request", detail="inverterId must be a string")
        report = _valid_phone_report(signed.get("report"))
        if report is None:
            return _json_error(400, "bad_request", detail="report is not a BMS report")
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        state = await keystore.load() if keystore is not None else None
        boxes = list(state.edge_boxes.values()) if state is not None else []
        if inverter_id not in _inverter_adverts(hass, boxes):
            return _json_error(404, "unknown_inverter")
        store = hass.data.get(DOMAIN, {}).get("bms_report_store")
        if store is None:
            return _json_error(503, "unavailable")
        count = await store.async_store_phone_report(
            inverter_id, report, datetime.fromtimestamp(_now_ms() / 1000, UTC)
        )
        return web.json_response({"ok": True, "packCount": count})


class SvitgridIslandSolarStringsView(HomeAssistantView):
    """POST /api/svitgrid/island/solar-strings — one inverter's string setup.

    `signedData`: `{action: "solar_strings", inverterId, inverterName?, strings,
    nonce, ts}`, `strings` the inverter's `solarConfig.strings` as the app
    saves them to the cloud. Only each string's `id`, `peakPowerWp` and
    `mpptChannel` are kept (`solar_strings.py`); an empty list drops the
    inverter's setup. The island Telegram bot reads it for the string-outage
    alert (svitgrid D-2155), which the cloud's weekly sweep never runs on a
    local-only island, and the edge reading pipeline for the wired PV inputs.

    404 `unknown_inverter` for an inverter this station does not serve.
    """

    url = "/api/svitgrid/island/solar-strings"
    name = "api:svitgrid:island:solar-strings"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_SOLAR_STRINGS)
        if error is not None:
            return error
        hass = request.app["hass"]
        inverter_id = signed.get("inverterId")
        if not isinstance(inverter_id, str) or not inverter_id:
            return _json_error(400, "bad_request", detail="inverterId must be a string")
        strings = valid_strings(signed.get("strings"))
        if strings is None:
            return _json_error(400, "bad_request", detail="strings is not a string setup")
        name_ok, name = valid_name(signed.get("inverterName"))
        if not name_ok:
            return _json_error(400, "bad_request", detail="inverterName must be a string")
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        state = await keystore.load() if keystore is not None else None
        boxes = list(state.edge_boxes.values()) if state is not None else []
        if inverter_id not in _inverter_adverts(hass, boxes):
            return _json_error(404, "unknown_inverter")
        await (await solar_strings_store(hass)).async_set(inverter_id, strings, name)
        return web.json_response({"ok": True, "stringCount": len(strings)})


class SvitgridIslandBatteryMaintenanceView(HomeAssistantView):
    """POST /api/svitgrid/island/battery-maintenance — one inverter's maintenance settings.

    `signedData`: `{action: "battery_maintenance", inverterId, settings, nonce,
    ts}`, `settings` the inverter's `batteryMaintenance` as the cloud holds it,
    or null to drop them. Home Assistant keeps them (`battery_maintenance.py`)
    and records each run's date itself; a send never moves a later recorded
    run back. The evaluator reads them for a battery_maintenance_charge event
    (svitgrid D-2163). Answers the `lastRunAt` kept.

    404 `unknown_inverter` for an inverter this station does not serve.
    """

    url = "/api/svitgrid/island/battery-maintenance"
    name = "api:svitgrid:island:battery-maintenance"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_BATTERY_MAINTENANCE)
        if error is not None:
            return error
        hass = request.app["hass"]
        inverter_id = signed.get("inverterId")
        if not isinstance(inverter_id, str) or not inverter_id:
            return _json_error(400, "bad_request", detail="inverterId must be a string")
        raw = signed.get("settings")
        settings = None if raw is None else valid_settings(raw)
        if raw is not None and settings is None:
            return _json_error(400, "bad_request", detail="settings are not maintenance settings")
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        state = await keystore.load() if keystore is not None else None
        boxes = list(state.edge_boxes.values()) if state is not None else []
        if inverter_id not in _inverter_adverts(hass, boxes):
            return _json_error(404, "unknown_inverter")
        kept = await (await battery_maintenance_store(hass)).async_set(inverter_id, settings)
        return web.json_response({"ok": True, "lastRunAt": (kept or {}).get("lastRunAt")})


# What `/island/status` says of each edge box; `/edge/status` says more.
_ISLAND_STATUS_BOX_KEYS = (
    "deviceId",
    "lastContactAt",
    "version",
    "pendingCommands",
    "inverterIds",
    "h2FirmwareVersion",
    "name",
    # The board page's state (svitgrid D-2164), each only once reported.
    "harvestPaused",
    "trustedKeyCount",
    "serialPort",
    "rs485",
    "otaImageState",
    "h2OtaImageState",
)


def _wire_time(iso: str | None) -> str | None:
    """A stored ISO time as `YYYY-MM-DDTHH:MM:SS.fffZ`, or None."""
    if not iso:
        return None
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _device_id(signed: dict) -> str | None:
    device_id = signed.get("deviceId")
    return device_id if isinstance(device_id, str) and device_id else None


def _adopt_inverters(raw) -> list[dict] | None:
    """The adopt body's inverters, each cut to `EDGE_ADOPT_INVERTER_KEYS`, or
    None when the list is malformed: not a list, an entry without a string
    `inverterId` or `modelId`, or one inverter twice."""
    if not isinstance(raw, list):
        return None
    inverters: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        inverter_id = item.get("inverterId")
        model_id = item.get("modelId")
        if not isinstance(inverter_id, str) or not inverter_id:
            return None
        if not isinstance(model_id, str) or not model_id:
            return None
        if any(i["inverterId"] == inverter_id for i in inverters):
            return None
        inverters.append({k: item[k] for k in EDGE_ADOPT_INVERTER_KEYS if k in item})
    return inverters


async def _keep_adopted_strings(hass, raw: list[dict]) -> None:
    """Keep each inverter's `strings` as `/island/solar-strings` keeps them, so
    the first reading of the box is judged by the wired inputs. An inverter
    sent without them keeps what it has. The box is kept already, so nothing
    here fails the adopt."""
    for item in raw:
        if "strings" not in item:
            continue
        strings = valid_strings(item["strings"])
        name_ok, name = valid_name(item.get("inverterName"))
        if strings is None or not name_ok:
            _LOGGER.warning("The solar strings of %s are malformed", item["inverterId"])
            continue
        store = await solar_strings_if_readable(hass)
        if store is not None:
            await store.async_set(item["inverterId"], strings, name)


def _adopt_zigbee_devices(raw) -> tuple[list[dict], list[dict]]:
    """The adopt body's Zigbee devices, `(devices, skipped)`: an entry needs a
    string `ieee` and `addr`; `endpoint` (1), `caps`, `name`, `room` and
    `model` are optional. A malformed entry is skipped and named by its
    index (and `ieee`, when it has one), never failing the adopt."""
    if not isinstance(raw, list):
        return [], []
    devices: list[dict] = []
    skipped: list[dict] = []
    for index, item in enumerate(raw):
        device = _adopt_zigbee_device(item)
        if device is not None:
            devices.append(device)
            continue
        named = {"index": index}
        if isinstance(item, dict) and isinstance(item.get("ieee"), str):
            named["ieee"] = item["ieee"]
        skipped.append(named)
    return devices, skipped


def _adopt_zigbee_device(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    ieee, addr, endpoint = item.get("ieee"), item.get("addr"), item.get("endpoint", 1)
    if not isinstance(ieee, str) or device_id_for_ieee(ieee) == "zb-":
        return None
    if not isinstance(addr, str) or not addr:
        return None
    if type(endpoint) is not int or not 0 <= endpoint <= 255:
        return None
    caps = item.get("caps")
    if caps is not None and (type(caps) is not int or not 0 <= caps <= 255):
        return None
    device = {"ieee": ieee, "addr": addr, "endpoint": endpoint, "caps": caps}
    for key in ("name", "room", "model"):
        value = item.get(key)
        if value is not None and not isinstance(value, str):
            return None
        device[key] = value
    return device


async def _seed_zigbee_devices(hass, box_id: str, devices: list[dict]) -> None:
    """Store the box's Zigbee devices before it switches, so one that rejoins
    outside a pairing window is known, not kicked off the mesh. No box may be
    adopted yet, so the store is opened on its path, the file the reload after
    the adopt opens. A device Home Assistant holds is updated and moved to
    this box, so a retried adopt duplicates nothing."""
    folder = hass.config.path(READINGS_DB_SUBDIR)
    await hass.async_add_executor_job(lambda: os.makedirs(folder, exist_ok=True))
    store = ZigbeeDeviceStore(os.path.join(folder, "zigbee_devices.db"), hass=hass)
    for device in devices:
        known = await store.async_get(device_id_for_ieee(device["ieee"]))
        if known is None:
            known = await store.async_add(
                box_id, device["ieee"], device["addr"], device["endpoint"]
            )
        fields = {k: v for k, v in device.items() if v is not None and k != "ieee"}
        await store.async_update(known["id"], {**fields, "deviceId": box_id})


def _edge_entry_states(hass) -> list[dict]:
    """Every config entry's state that holds an edge command queue."""
    return [
        state
        for state in (hass.data.get(DOMAIN) or {}).values()
        if isinstance(state, dict) and state.get("edge_queue") is not None
    ]


def _schedule_edge_reload(hass) -> None:
    """Reload every set-up entry once the current answer is out.

    Setup reads the edge boxes: it builds the edge queue and an
    `EdgeBoxExecutor` per adopted inverter, and stops harvesting what a box
    holds. The keystore is shared, so each loaded entry is reloaded. Deferred
    past the handler: the reload starts eagerly, and the adopt answer carries
    the pairing code, which must reach the app first.
    """
    domain_data = hass.data.get(DOMAIN) or {}
    for entry in _entries(hass):
        state = domain_data.get(entry.entry_id)
        if entry.state is not ConfigEntryState.LOADED or not isinstance(state, dict):
            continue
        if state.get("store") is None:
            continue
        hass.loop.call_soon(hass.config_entries.async_schedule_reload, entry.entry_id)


def _first_store(hass):
    for state in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(state, dict) and state.get("store") is not None:
            return state["store"]
    return None


def _adopt_inverter_signing(device_id: str, inverters: list[dict], raw) -> dict[str, dict]:
    """inverter id -> the adopt's `boxCommands` entry that signs that
    inverter's `add_inverter` for box `device_id` (svitgrid D-2204). An entry
    that fits no inverter is dropped: the box would refuse it."""
    if not isinstance(raw, list):
        return {}
    signing: dict[str, dict] = {}
    for inverter in inverters:
        payload = add_inverter_payload(inverter)
        for item in raw:
            fit = adopt_signing_for(_box_command(item), device_id, payload)
            if fit is not None:
                signing[inverter["inverterId"]] = fit
                break
    return signing


class SvitgridEdgeAdoptPreviewView(HomeAssistantView):
    """POST /api/svitgrid/edge/adopt/board-commands — the `add_inverter`
    commands an adopt of these inverters would queue for the box when it
    binds, for the phone to sign (svitgrid D-2204).

    Body `{deviceId, inverters, sendInverters}`, as the adopt's signed data.
    Answers `{boardCommands: [{edgeDeviceId, deviceId, command, payload}]}`,
    empty unless `sendInverters`. It reads nothing stored and writes nothing:
    the payloads come from the request alone, so it needs no key.
    """

    url = "/api/svitgrid/edge/adopt/board-commands"
    name = "api:svitgrid:edge:adopt:board-commands"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        try:
            body = await request.json()
        except ValueError:
            return _json_error(400, "bad_request")
        if not isinstance(body, dict):
            return _json_error(400, "bad_request")
        device_id = _device_id(body)
        inverters = _adopt_inverters(body.get("inverters"))
        if device_id is None or inverters is None:
            return _json_error(400, "bad_request")
        commands = []
        if body.get("sendInverters") is True:
            commands = [
                {
                    "edgeDeviceId": device_id,
                    "deviceId": device_id,
                    "command": "add_inverter",
                    "payload": add_inverter_payload(inverter),
                }
                for inverter in inverters
            ]
        return web.json_response({"boardCommands": commands})


class SvitgridEdgeAdoptView(HomeAssistantView):
    """POST /api/svitgrid/edge/adopt — adopt one edge box and its inverters.

    `signedData`: `{action: "edge_adopt", deviceId, inverters: [{inverterId,
    modelId, ...}], pollIntervalMs?, zigbeeDevices?, sendInverters?, nonce, ts}`. The box is
    stored unbound,
    with a fresh pairing code, which this answer carries in clear and nothing
    else ever does: `{ok, pairCode, expiresAt}`. Adopting the same box again
    replaces its inverters, drops its binding and issues a new code, which is
    the app's retry after `pair_code_expired`. An inverter another box holds
    is 409 `inverter_held_by_other_box`.

    `zigbeeDevices` (`[{ieee, addr, endpoint, name, room, caps, model}]`, the
    devices the box holds from the cloud) are stored under the box before
    the answer, and the answer adds `zigbeeSkipped`: the malformed entries,
    each `{index, ieee?}`.

    An inverter may carry `strings` and `inverterName`, as in
    `/island/solar-strings`. They are kept there, not on the box's entry.

    `boxCommands` (svitgrid D-2204) are the phone's signatures over the
    `add_inverter` each inverter gets when the box binds, read from
    `/edge/adopt/board-commands`. Each is kept for the inverter it fits and
    sent with that command; one that fits none is dropped.
    """

    url = "/api/svitgrid/edge/adopt"
    name = "api:svitgrid:edge:adopt"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_EDGE_ADOPT)
        if error is not None:
            return error
        device_id = _device_id(signed)
        if device_id is None:
            return _json_error(400, "bad_request", detail="deviceId must be a string")
        inverters = _adopt_inverters(signed.get("inverters"))
        if inverters is None:
            return _json_error(
                400, "bad_request", detail="inverters must list inverterId and modelId once each"
            )
        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        if keystore is None:
            return _json_error(503, "unavailable")
        inverter_ids = [i["inverterId"] for i in inverters]
        zigbee_devices, zigbee_skipped = _adopt_zigbee_devices(signed.get("zigbeeDevices"))
        async with EDGE_BOX_LOCK:
            state = await keystore.load()
            if state is None:
                return _json_error(503, "unavailable")
            for other in state.edge_boxes.values():
                if other.device_id == device_id:
                    continue
                held = set(other.inverter_ids) | set(other.inverters)
                if held.intersection(inverter_ids):
                    return _json_error(409, "inverter_held_by_other_box")
            if zigbee_devices:
                await _seed_zigbee_devices(hass, device_id, zigbee_devices)
            previous = state.edge_boxes.get(device_id)
            # Re-adopting a SmartESS box replaces the binding even when the
            # inverter ID and model stay the same. Retire its old settings.
            smg = any(inv.get("modelId") in ANENJI_MODELS for inv in inverters)
            await keystore.async_add_edge_box(
                EdgeBoxEntry(
                    device_id=device_id,
                    api_key=None,
                    inverter_ids=inverter_ids,
                    inverters={i["inverterId"]: i for i in inverters},
                    added_at=previous.added_at
                    if not smg and previous is not None and previous.added_at
                    else datetime.now(UTC).isoformat(),
                    pair_code_hash=None,
                    pair_code_expires_at=None,
                    # A new box the cloud assigned nothing: it gets its
                    # inverters from here when it binds, because `config`
                    # only prunes and renames what a box already holds.
                    send_inverters=signed.get("sendInverters") is True,
                    # A name the owner gave the box here outlives a re-adopt.
                    name=previous.name if previous is not None else None,
                    # svitgrid D-2204: the phone's signature over each
                    # inverter's `add_inverter`, from the adopt preview.
                    inverter_signing=_adopt_inverter_signing(
                        device_id, inverters, signed.get("boxCommands")
                    ),
                )
            )
            code = await keystore.async_issue_pair_code(device_id)
            state = await keystore.load()
            expires_at = state.edge_boxes[device_id].pair_code_expires_at
        await _keep_adopted_strings(hass, signed["inverters"])
        edge_refusals(hass).pop(device_id, None)
        _LOGGER.info(
            "Edge box %s adopted over the LAN with %d inverter(s)", device_id, len(inverters)
        )
        _schedule_edge_reload(hass)
        answer = {"ok": True, "pairCode": code, "expiresAt": _wire_time(expires_at)}
        if "zigbeeDevices" in signed:
            answer["zigbeeSkipped"] = zigbee_skipped
        return web.json_response(answer)


class SvitgridEdgeForgetView(HomeAssistantView):
    """POST /api/svitgrid/edge/forget — forget one edge box.

    `signedData`: `{action: "edge_forget", deviceId, nonce, ts}`. Removes the
    box and every command queued for it; other boxes stay. Idempotent: a box
    this integration does not hold is `{ok: true}` too. With the last box gone
    the edge-facing views answer 404 again.
    """

    url = "/api/svitgrid/edge/forget"
    name = "api:svitgrid:edge:forget"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_EDGE_FORGET)
        if error is not None:
            return error
        device_id = _device_id(signed)
        if device_id is None:
            return _json_error(400, "bad_request", detail="deviceId must be a string")
        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        if keystore is None:
            return _json_error(503, "unavailable")
        async with EDGE_BOX_LOCK:
            removed = await keystore.async_remove_edge_box(device_id)
        for state in _edge_entry_states(hass):
            await state["edge_queue"].async_forget_device(device_id)
        edge_refusals(hass).pop(device_id, None)
        if removed:
            _LOGGER.info("Edge box %s forgotten over the LAN", device_id)
            _schedule_edge_reload(hass)
        return web.json_response({"ok": True})


class SvitgridEdgeStatusView(HomeAssistantView):
    """GET /api/svitgrid/edge/status — every adopted edge box.

    Island key only. `{boxes: [{deviceId, bound, codeExpiresAt, lastContactAt,
    version, pendingCommands, inverterIds, lastSettingsReadAt, lastRefusal}],
    pendingBoxKeys: [{keyId, label, publicKeyHex}]}`. `lastRefusal` is the
    last `pair_code_*` answer the box got, `{error, at}`, so the app can tell
    an expired code from a box that never called. `pendingBoxKeys`, listed
    once a box is adopted, are the keys trusted here that a box does not hold
    yet (`/edge/keys/add`).
    """

    url = "/api/svitgrid/edge/status"
    name = "api:svitgrid:edge:status"
    requires_auth = False

    async def get(self, request) -> web.Response:  # noqa: D102
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        state = await keystore.load() if keystore is not None else None
        boxes = list(state.edge_boxes.values()) if state is not None else []
        body: dict[str, Any] = {"boxes": [await _box_status(hass, box) for box in boxes]}
        if boxes:
            body["pendingBoxKeys"] = await keystore.async_list_pending_box_keys()
        return web.json_response(body)


async def _box_status(hass, box: EdgeBoxEntry) -> dict[str, Any]:
    store = _first_store(hass)
    contact = (await store.get_edge_box_state(box.device_id) if store is not None else None) or {}
    pending = 0
    for state in _edge_entry_states(hass):
        pending += await state["edge_queue"].async_pending_count(box.device_id)
    read_ats = []
    for inverter_id in box.inverter_ids:
        snapshot, _ = await find_edge_settings_snapshot(hass, inverter_id)
        if snapshot is not None and isinstance(snapshot.get("read_at"), str):
            read_ats.append(snapshot["read_at"])
    refusal = edge_refusals(hass).get(box.device_id)
    bound = box.api_key is not None
    return {
        "deviceId": box.device_id,
        "bound": bound,
        "codeExpiresAt": None if bound else _wire_time(box.pair_code_expires_at),
        "lastContactAt": contact.get("lastContactAt"),
        "version": contact.get("version"),
        "pendingCommands": pending,
        "inverterIds": list(box.inverter_ids),
        "lastSettingsReadAt": max(read_ats) if read_ats else None,
        "lastRefusal": dict(refusal) if refusal is not None else None,
        # Absent until the box reports one, which the app reads as a Zigbee
        # module too old to answer.
        **({"h2FirmwareVersion": h2} if (h2 := contact.get("h2FirmwareVersion")) else {}),
        # The owner's name for the box, once renamed here (svitgrid D-2166).
        **({"name": box.name} if box.name else {}),
        # What the board page needs (svitgrid D-2164): absent until the box
        # reports it, which the app reads as the cloud's value.
        **board_state_of(contact),
        # The board's own uptime and when it was reported (svitgrid D-2325):
        # the cloud's stops when the board moves. Absent until it reports one.
        **_uptime_of(contact),
    }


def _uptime_of(contact: dict) -> dict[str, Any]:
    """`uptime` (seconds) and `uptimeAt` from a box's stored state, when it
    reported a whole, non-negative uptime; nothing otherwise."""
    uptime = contact.get("uptime")
    if type(uptime) is not int or uptime < 0:
        return {}
    at = contact.get("uptimeAt")
    return {"uptime": uptime, **({"uptimeAt": at} if isinstance(at, str) else {})}


def _box_command(raw) -> dict | None:
    """The leave body's `boxCommand` when it carries a phone signature for
    the box: `signedEventData` (an object), `signature` and `signingKeyId`
    (non-empty strings). None otherwise."""
    if not isinstance(raw, dict):
        return None
    signed = raw.get("signedEventData")
    signature = raw.get("signature")
    key_id = raw.get("signingKeyId")
    if not isinstance(signed, dict):
        return None
    if not isinstance(signature, str) or not signature:
        return None
    if not isinstance(key_id, str) or not key_id:
        return None
    return {"signedEventData": signed, "signature": signature, "signingKeyId": key_id}


class SvitgridEdgeLeaveView(HomeAssistantView):
    """POST /api/svitgrid/edge/leave — send one edge box back to the cloud.

    `signedData`: `{action: "edge_leave", deviceId, boxCommand, nonce, ts}`.
    `boxCommand` is `{signedEventData: {command: "clear_island_endpoint",
    payload: {}, validUntil}, signature, signingKeyId}`, signed by the phone
    for the box: the integration holds no key the box trusts, so a leave
    without it is 400 `box_signature_required`. It is queued for the box with
    an empty payload and the signature untouched; no URL travels, the box
    falls back to its own cloud endpoint. Answers `{commandId}`, which
    `/edge/commands/{command_id}` reports on. A box this integration does not
    hold is 404 `unknown_box`.
    """

    url = "/api/svitgrid/edge/leave"
    name = "api:svitgrid:edge:leave"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_EDGE_LEAVE)
        if error is not None:
            return error
        device_id = _device_id(signed)
        if device_id is None:
            return _json_error(400, "bad_request", detail="deviceId must be a string")
        box_command = _box_command(signed.get("boxCommand"))
        if box_command is None:
            return _json_error(400, "box_signature_required")
        event = box_command["signedEventData"]
        if event.get("command") != EDGE_LEAVE_COMMAND or event.get("payload", {}) != {}:
            return _json_error(
                400,
                "bad_request",
                detail="boxCommand must be clear_island_endpoint with an empty payload",
            )
        hass = request.app["hass"]
        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        state = await keystore.load() if keystore is not None else None
        if state is None:
            return _json_error(503, "unavailable")
        if device_id not in state.edge_boxes:
            return _json_error(404, "unknown_box")
        # The queue the box drains on its poll (`EdgeCommandsPollView`).
        queue = (_edge_poll_state(hass) or {}).get("edge_queue")
        if queue is None:
            return _json_error(503, "unavailable")
        command_id = await queue.async_enqueue(
            device_id,
            EDGE_LEAVE_COMMAND,
            {},
            signing=box_command,
            inverter_id=None,
            source="leave",
        )
        _LOGGER.info("Edge box %s sent back to the cloud over the LAN (%s)", device_id, command_id)
        return web.json_response({"commandId": command_id})


def _box_key_command(raw) -> dict | None:
    """The key-add body's `boxCommand` when it carries a phone signature for
    the box: `payload` exactly `{publicKeyHex}`, `signature` and `signerKeyId`
    (non-empty strings). None otherwise."""
    if not isinstance(raw, dict):
        return None
    payload = raw.get("payload")
    signature = raw.get("signature")
    signer = raw.get("signerKeyId")
    if not isinstance(payload, dict) or not isinstance(payload.get("publicKeyHex"), str):
        return None
    if not isinstance(signature, str) or not signature:
        return None
    if not isinstance(signer, str) or not signer:
        return None
    return {"payload": payload, "signature": signature, "signerKeyId": signer}


class SvitgridEdgeKeyAddView(HomeAssistantView):
    """POST /api/svitgrid/edge/keys/add — pass a phone's key to every box.

    `signedData`: `{action: "edge_key_add", keyId, boxCommand, nonce, ts}`.
    `boxCommand` is `{payload: {publicKeyHex}, signature, signerKeyId}`: the
    phone's signature over the canonical `payload`, by a key the box already
    trusts, which the box checks itself (`handle_key_management_command`).
    The integration holds no key the box trusts, so a request without it is
    400 `box_signature_required`. `keyId` must be the fingerprint of
    `publicKeyHex`, or 400 `key_id_mismatch`. The `add_trusted_key` is queued
    for every adopted box with `signature` and `signerKeyId` beside the
    payload, where the box reads them; a box's success ack takes the key off
    `pendingBoxKeys` for that box. Answers `{ok, commandIds: {deviceId:
    commandId}}`. With no box adopted, 404 `no_edge_boxes`.
    """

    url = "/api/svitgrid/edge/keys/add"
    name = "api:svitgrid:edge:keys:add"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_EDGE_KEY_ADD)
        if error is not None:
            return error
        box_command = _box_key_command(signed.get("boxCommand"))
        if box_command is None:
            return _json_error(400, "box_signature_required")
        payload = box_command["payload"]
        if set(payload) != {"publicKeyHex"}:
            return _json_error(
                400, "bad_request", detail="boxCommand payload must be exactly publicKeyHex"
            )
        try:
            public_key_from_hex(payload["publicKeyHex"])
        except Exception:  # noqa: BLE001
            return _json_error(400, "bad_public_key")
        key_id = signed.get("keyId")
        if not isinstance(key_id, str) or key_id != compute_key_id(payload["publicKeyHex"]):
            return _json_error(400, "key_id_mismatch")
        hass = request.app["hass"]
        command_ids = await _enqueue_for_every_box(
            hass,
            ADD_TRUSTED_KEY_COMMAND,
            payload,
            signing={k: box_command[k] for k in ("signature", "signerKeyId")},
            source="key_add",
        )
        if command_ids is None:
            return _json_error(503, "unavailable")
        if not command_ids:
            return _json_error(404, "no_edge_boxes")
        _LOGGER.info("Key %s queued for %d edge box(es) over the LAN", key_id, len(command_ids))
        return web.json_response({"ok": True, "commandIds": command_ids})


class SvitgridEdgeCommandView(HomeAssistantView):
    """GET /api/svitgrid/edge/commands/{command_id} — one queued command.

    Island key only. `{id, state, result, reason, ackedAt}`, where `state` is
    `pending`, `delivered`, `success`, `failed` or `expired`. An id no queue
    holds is 404 `unknown_command`, unless it is a reset a box confirmed
    before Home Assistant forgot it (svitgrid D-2225).
    """

    url = "/api/svitgrid/edge/commands/{command_id}"
    name = "api:svitgrid:edge:command"
    requires_auth = False

    async def get(self, request, command_id: str) -> web.Response:  # noqa: D102
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        for state in _edge_entry_states(request.app["hass"]):
            row = await state["edge_queue"].async_get(command_id)
            if row is not None:
                return web.json_response(command_answer(row))
        answer = edge_reset_answers(request.app["hass"]).get(command_id)
        if answer is not None:
            return web.json_response(answer)
        return _json_error(404, "unknown_command")


class SvitgridIslandLogsSendView(HomeAssistantView):
    """POST /api/svitgrid/island-logs/send — send the logs to support.

    Unsigned, behind the island key. Body `{"boxId"?: str}`. Starts
    `run_island_send` in a task and answers 202 at once. Errors: 409
    `no_cloud_identity` (a local-only entry has no cloud key), 404
    `unknown_box`, 409 `busy` (an upload holds the lock).
    """

    url = "/api/svitgrid/island-logs/send"
    name = "api:svitgrid:island-logs-send"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        hass = request.app["hass"]
        try:
            body = await request.json()
        except ValueError:
            body = None
        box_id = body.get("boxId") if isinstance(body, dict) else None
        if box_id is not None and not isinstance(box_id, str):
            return _json_error(400, "bad_request")
        entry = next((e for e in _entries(hass) if not e.data.get(CONF_LOCAL_ONLY)), None)
        state = hass.data.get(DOMAIN, {}).get(entry.entry_id) if entry is not None else None
        if not isinstance(state, dict) or state.get("api_client") is None:
            return _json_error(409, "no_cloud_identity")
        api_key = (state.get("entry_data") or {}).get("api_key")
        if not api_key:
            return _json_error(409, "no_cloud_identity")
        if box_id:
            keystore = hass.data.get(DOMAIN, {}).get("keystore")
            boxes = (await keystore.load()).edge_boxes if keystore is not None else {}
            if box_id not in boxes:
                return _json_error(404, "unknown_box")
        file_log = hass.data.get(DOMAIN, {}).get("file_log")
        if UPLOAD_LOCK.locked():
            return _json_error(409, "busy")
        hass.async_create_task(
            run_island_send(
                api_client=state["api_client"],
                api_key=api_key,
                root=hass.config.path(READINGS_DB_SUBDIR, LOG_SUBDIR),
                flush=file_log.flush if file_log is not None else (lambda: None),
                now_ts=int(time.time()),
                box_id=box_id or None,
                queue=state.get("edge_queue"),
                relay=state["island_relay"],
            )
        )
        return web.json_response({"started": True}, status=202)


class SvitgridIslandHistoryGrantView(HomeAssistantView):
    """POST /api/svitgrid/island/history-grant — upload a box's island history
    by a history grant (svitgrid D-2313).

    `signedData`: `{action: "history_grant", householdId, token, inverterIds,
    nonce, ts}`. On the way back from an edge island a local-only entry has no
    device key, so its boxes' readings could never reach the cloud. The app
    mints a grant for those inverters (`POST /api/v1/households/:id/
    history-import/grants`) and hands it here, before it forgets the boxes.
    The entry then uploads them as a cloud-paired one would
    (`history_upload.py`), with the grant in place of the key, from now back.
    A grant sent again replaces the first and keeps its cursors.

    Errors: 400 `bad_request`, 404 `no_config_entry` (no loaded local-only
    entry), 409 `has_cloud_identity` (a cloud-paired entry uploads by its key).
    """

    url = "/api/svitgrid/island/history-grant"
    name = "api:svitgrid:island:history-grant"
    requires_auth = False

    async def post(self, request) -> web.Response:  # noqa: D102
        signed, error = await signed_lan_request(request, ACTION_HISTORY_GRANT)
        if error is not None:
            return error
        household_id = signed.get("householdId")
        token = signed.get("token")
        ids = signed.get("inverterIds")
        if (
            not isinstance(household_id, str)
            or not household_id
            or not isinstance(token, str)
            or not 0 < len(token) <= 256
            or not isinstance(ids, list)
            or not 0 < len(ids) <= 16
            or not all(isinstance(i, str) and i for i in ids)
        ):
            return _json_error(
                400, "bad_request", detail="householdId, token and inverterIds are required"
            )
        hass = request.app["hass"]
        entries = _entries(hass)
        if entries and not any(e.data.get(CONF_LOCAL_ONLY) for e in entries):
            return _json_error(409, "has_cloud_identity")
        domain_data = hass.data.get(DOMAIN) or {}
        target = None
        for entry in entries:
            state = domain_data.get(entry.entry_id)
            if (
                entry.data.get(CONF_LOCAL_ONLY)
                and isinstance(state, dict)
                and state.get("store") is not None
            ):
                target = (entry, state["store"])
                break
        if target is None:
            return _json_error(404, "no_config_entry")
        entry, store = target
        device_id = f"local:{entry.entry_id}"
        now = datetime.now(UTC).replace(microsecond=0)
        returned = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        until = returned[:14] + f"{(now.minute // 5) * 5:02d}:00Z"
        previous = await store.history_state(device_id) or {}
        kept = previous.get("inverters") if previous.get("grant") else None
        await store.set_history_state(
            device_id,
            {
                "status": "uploading",
                "returnAt": previous.get("returnAt", returned) if kept else returned,
                "until": previous.get("until", until) if kept else until,
                "inverters": kept if isinstance(kept, dict) else {},
                "boxInverters": sorted(set(ids)),
                "householdId": household_id,
                "grant": token,
            },
        )
        _LOGGER.info("History grant taken over the LAN for %d box inverter(s)", len(set(ids)))
        hass.loop.call_soon(hass.config_entries.async_schedule_reload, entry.entry_id)
        return web.json_response({"ok": True, "inverterIds": sorted(set(ids))})


ISLAND_LAN_VIEWS = (
    SvitgridIslandCloudCopyView,
    SvitgridIslandLeaveView,
    SvitgridIslandReadSourceView,
    SvitgridKeysRevokeView,
    SvitgridIslandStatusView,
    SvitgridIslandBmsReportView,
    SvitgridIslandSolarStringsView,
    SvitgridIslandBatteryMaintenanceView,
    SvitgridEdgeAdoptView,
    SvitgridEdgeAdoptPreviewView,
    SvitgridEdgeForgetView,
    SvitgridEdgeStatusView,
    SvitgridEdgeLeaveView,
    SvitgridEdgeKeyAddView,
    SvitgridEdgeCommandView,
    SvitgridIslandLogsSendView,
    SvitgridIslandHistoryGrantView,
)
