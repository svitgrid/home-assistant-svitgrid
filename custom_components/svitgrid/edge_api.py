"""The edge-facing server: the subset of the cloud edge API an edge box calls.

An edge box on an edge island reports to this integration instead of the
cloud. It keeps its protocol, so these views answer at the cloud's paths and
authenticate the box by its `X-API-Key`, which the keystore binds to an
adopted box (`KeystoreState.edge_boxes`).

Two rules hold on every view here:

- Nothing is reachable until a box is adopted. While the keystore holds no
  edge box, every view answers 404 `{"error":"no_edge_boxes"}` before any auth
  check. HA cannot unregister a view, so the gate lives in the view, and an
  install that never adopts a box sees no change.
- Never 410. A 410 on an edge path evicts the box and reboots it. An unknown
  key is 401 `{"error":"unauthorized"}`.

The paths only the cloud can serve (bootstrap, MQTT, firmware offers,
EV chargers) get a fixed answer, 2xx wherever the box only needs to hear
that the call landed: its cloud-contact watchdog restarts it after two hours
without a 2xx. A crash dump is forwarded to the cloud (`EdgeCoredumpView`). The box's Zigbee roster and readings are kept here
(`zigbee_devices.py`), and its battery-pack reports (`bms_packs.py`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
import zlib
from dataclasses import replace
from datetime import UTC, datetime
from functools import lru_cache

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from . import bms_roster, edge_reading_pipeline
from .api_client import LogUploadFailed, LogUploadRefused
from .bms_packs import valid_report as valid_bms_report
from .const import ADD_TRUSTED_KEY_COMMAND, DOMAIN
from .executors.edge_box import EDGE_SIGNED_COMMANDS
from .island_auth import app_seen_within
from .keystore import EdgeBoxEntry, KeystoreState
from .settings_read_plan import onboarding_body, settings_snapshot_kind_for
from .settings_sync import store_edge_settings_snapshot
from .signing import compute_key_id, payload_sha256
from .solar_strings import solar_strings_if_readable
from .zigbee_devices import device_id_for_ieee
from .zigbee_devices import now_iso as zigbee_now_iso

_LOGGER = logging.getLogger(__name__)


def _now() -> datetime:
    """The clock the reading pipeline and grid events are judged against. A
    seam, so a test with fixed reading timestamps cannot age past the
    pipeline's 24-hour window."""
    return datetime.now(UTC)


def _iso_now() -> str:
    """`_now()` as the cloud writes a timestamp (`toISOString`)."""
    return _now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _server_time() -> str:
    """Now, in the cloud's wire format: `YYYY-MM-DDTHH:MM:SS.fffZ`."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# The largest body an edge view inflates from gzip. A settings body is a few
# kilobytes; anything past this is refused rather than held in memory.
MAX_INFLATED_BODY_BYTES = 256 * 1024

# An ED-1 keeps the last byte of its 4 KiB poll buffer for the terminating zero.
BOARD_POLL_BYTES = 4095

# How often the box polls for commands: soon while one waits for it, else
# at the idle cadence (both inside the firmware's 500-600,000 ms clamp).
# The box has no wake channel on the LAN and polls at the interval of the
# previous answer, so a command queued while it is idle waits up to the idle
# interval: 30000 made a switch take 20-32 s (#1305). Measured on the e2e
# stack, one idle poll costs Home Assistant 3-4 ms of CPU and answers in
# 9-11 ms, so 2000 adds about 0.2 % of one core per box.
POLL_INTERVAL_PENDING_MS = 1000
POLL_INTERVAL_IDLE_MS = 2000

# On a true-island station the box's idle poll is the largest request volume
# of the install (43,200 a day at 2000). There every app command comes from
# the app on the LAN, so the box idles at the slow interval while no one uses
# the app, and at POLL_INTERVAL_IDLE_MS for APP_IN_USE_WINDOW_S after any
# authorized app call (`island_auth`). Opening a screen speeds up the box's
# next poll, before the user taps; a rule or calendar command may wait out the
# slow interval (svitgrid D-2117). A cloud station keeps POLL_INTERVAL_IDLE_MS:
# its app commands reach the queue through the cloud, not the LAN API.
POLL_INTERVAL_UNWATCHED_MS = 30000
APP_IN_USE_WINDOW_S = 300

# The `pollingInterval` of the `config` block, in ms: how often the box reads
# its inverter. The cloud's `buildConfig` default (executor-commands.ts).
INVERTER_POLLING_INTERVAL_MS = 10000

# The command poll and every other box request stamp `lastContactAt` at most
# this often. The app reads a box as offline after 10 minutes without one.
CONTACT_STAMP_MIN_INTERVAL_S = 60


def _monotonic() -> float:
    return time.monotonic()


# The `telemetry` keys of an ingest batch kept as the box's state
# (`heartbeat-canonical.json` in the firmware's tests names them).
_TELEMETRY_STATE_KEYS = ("version", "uptime", "wifiRssi", "otaStatus", "h2FirmwareVersion")


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


# The board state the app's board page reads (svitgrid D-2164), each with the
# type the cloud's `EdgeTelemetrySchema` accepts. A value of another type is
# not stored, so the last good one stays.
BOARD_STATE_KEYS = {
    "harvestPaused": lambda v: isinstance(v, bool),
    "trustedKeyCount": _is_count,
    "serialPort": lambda v: isinstance(v, str),
    "rs485": lambda v: isinstance(v, dict),
    "otaImageState": lambda v: isinstance(v, str),
    "h2OtaImageState": lambda v: isinstance(v, str),
}


def board_state_of(telemetry: dict) -> dict:
    """The keys of `BOARD_STATE_KEYS` that `telemetry` carries with the
    right type."""
    return {
        k: telemetry[k] for k, ok in BOARD_STATE_KEYS.items() if k in telemetry and ok(telemetry[k])
    }


# The per-inverter keys of the cloud's `config` block that the box reads
# (`config_sync_models_from_block`, the reconcile in `cloud_uploader.c`).
_CONFIG_INVERTER_KEYS = (
    "ipAddress",
    "loggerSerial",
    "modelId",
    "protocolId",
    "phases",
    "hasBattery",
    "slaveId",
    "pollingInterval",
    "reportingInterval",
)


# The keys of `add_inverter`, as the cloud sends it. The intervals are what
# the app assigns a box in the cloud.
_ADD_INVERTER_KEYS = (
    "inverterId",
    "modelId",
    "protocolId",
    "ipAddress",
    "collectorSerial",
    "phases",
    "hasBattery",
    "slaveId",
    "batteryCapacityWh",
)
_ADD_INVERTER_POLLING_INTERVAL = 5
_ADD_INVERTER_REPORTING_INTERVAL = 60


def add_inverter_payload(inverter: dict) -> dict:
    """`add_inverter`'s payload for one adopted inverter. The box refuses a
    logger serial that is not a number, and the adopt stores it as sent."""
    payload = {k: inverter[k] for k in _ADD_INVERTER_KEYS if inverter.get(k) is not None}
    serial = inverter.get("loggerSerial")
    if isinstance(serial, str) and serial.isdigit():
        serial = int(serial)
    if isinstance(serial, int) and not isinstance(serial, bool):
        payload["loggerSerial"] = serial
    payload["pollingInterval"] = _ADD_INVERTER_POLLING_INTERVAL
    payload["reportingInterval"] = _ADD_INVERTER_REPORTING_INTERVAL
    return payload


def adopt_signing_for(box_command, device_id: str, payload: dict) -> dict | None:
    """The phone's `boxCommand` over `add_inverter` with this `payload` for
    box `device_id` (svitgrid D-2204), or None when it does not fit: the box
    would refuse a signature over another command, box or payload."""
    if not isinstance(box_command, dict):
        return None
    event = box_command.get("signedEventData")
    if not isinstance(event, dict):
        return None
    if (
        event.get("command") != "add_inverter"
        or event.get("deviceId") != device_id
        or event.get("payloadSha256") != payload_sha256(payload)
        or not isinstance(box_command.get("signature"), str)
        or not isinstance(box_command.get("signingKeyId"), str)
    ):
        return None
    return {
        "signedEventData": event,
        "signature": box_command["signature"],
        "signingKeyId": box_command["signingKeyId"],
    }


async def _prepare_bound_box(hass, box: EdgeBoxEntry) -> None:
    """Starts a box that just bound with a clean queue.

    A move that rolled back leaves `clear_island_endpoint` waiting for this
    box, and adopting it again must not send it straight back out. Then a new
    box gets its inverters, which nothing else can give it.
    """
    queue = (_entry_state(hass) or {}).get("edge_queue")
    if queue is None:
        _LOGGER.warning("No edge command queue when box %s bound", box.device_id)
        return
    dropped = await queue.async_forget_device(box.device_id)
    if dropped:
        _LOGGER.info("Dropped %d stale command(s) for box %s", dropped, box.device_id)
    if not box.send_inverters:
        return
    for inverter_id in box.inverter_ids:
        adopted = box.inverters.get(inverter_id)
        if adopted is None:
            continue
        payload = add_inverter_payload(adopted)
        await queue.async_enqueue(
            box.device_id,
            "add_inverter",
            payload,
            signing=adopt_signing_for(
                box.inverter_signing.get(inverter_id), box.device_id, payload
            ),
            inverter_id=None,
            source="adopt",
        )


def build_edge_config(box: EdgeBoxEntry) -> dict:
    """The `config` block for `box`, in the cloud's keys.

    The box's reconcile prunes every local inverter the block does not list,
    so it lists every inverter the box holds, even one whose adopt details
    are missing. `configHash` is the first 16 hex digits of the SHA-256 of
    the block's canonical JSON (sorted keys, no spaces), without the hash.
    """
    inverter_ids = list(box.inverter_ids)
    inverter_ids += [i for i in box.inverters if i not in inverter_ids]
    inverters = []
    for inverter_id in inverter_ids:
        adopted = box.inverters.get(inverter_id) or {}
        inverters.append(
            {
                "inverterId": inverter_id,
                **{k: adopted[k] for k in _CONFIG_INVERTER_KEYS if adopted.get(k) is not None},
            }
        )
    block = {
        "inverters": inverters,
        "pollingInterval": INVERTER_POLLING_INTERVAL_MS,
        "reportingInterval": 60000,
        "nonMeteringModels": [],
        "chargers": [],
        "relayChargers": [],
    }
    canonical = json.dumps(block, sort_keys=True, separators=(",", ":"))
    block["configHash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return block


async def _json_body(request):
    """The request's JSON body, or None when it is not JSON.

    The box gzips every body of 256 bytes or more
    (`HTTP_WORKER_COMPRESS_MIN_BYTES`). Home Assistant's aiohttp inflates such
    a body itself (`auto_decompress`) and keeps the `Content-Encoding: gzip`
    header (bench 2026-10-30), so the bytes are inflated here only when they
    still carry the gzip magic number.
    """
    if "gzip" not in (request.headers.get("Content-Encoding") or "").lower():
        try:
            return await request.json()
        except ValueError:
            return None
    raw = await request.read()
    if raw[:2] == b"\x1f\x8b":
        inflater = zlib.decompressobj(wbits=31)
        try:
            raw = inflater.decompress(raw, MAX_INFLATED_BODY_BYTES)
        except zlib.error:
            return None
        if inflater.unconsumed_tail:
            return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _is_register_word(value) -> bool:
    """A 16-bit Modbus register value: an int (never a bool) in 0..65535."""
    return type(value) is int and 0 <= value <= 0xFFFF


def _snapshot_from_settings_body(box: EdgeBoxEntry, body) -> tuple[dict | None, str | None]:
    """The settings snapshot a `sync-settings` body stores, or why not.

    The body is one of the firmware's five: the Deye register batch
    (`startRegister`, `registers`, optionally `batteryModeRegister` and
    `ratedPowerRegisters`), or a brand body for LuxPower, MUST,
    SMG II or PI30, each with `inverterId` and `modelId`. It is stored as the
    add-on's own settings read stores it, so the settings view serves the two
    alike. The brand body is kept as the box sent it. An SMG II body must
    follow its protocol's sync spans (`settings_read_plan.SMG_SYNC_SPANS`):
    every required block, then any of the optional ones, each complete.
    """
    if not isinstance(body, dict):
        return None, "bad_body"
    inverter_id = body.get("inverterId")
    model_id = body.get("modelId")
    if not isinstance(inverter_id, str) or not isinstance(model_id, str):
        return None, "bad_body"
    if inverter_id not in box.inverter_ids and inverter_id not in box.inverters:
        return None, "unknown_inverter"
    adopted_model = (box.inverters.get(inverter_id) or {}).get("modelId")
    if adopted_model is not None and adopted_model != model_id:
        return None, "model_mismatch"
    kind = settings_snapshot_kind_for(model_id)
    if kind is None:
        return None, "nothing_to_configure"
    read_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if kind == "deye":
        start_register = body.get("startRegister")
        registers = body.get("registers")
        if type(start_register) is not int or not isinstance(registers, list):
            return None, "bad_body"
        snapshot = {
            "inverter_id": inverter_id,
            "model_id": model_id,
            "start_register": start_register,
            "registers": list(registers),
            "read_at": read_at,
        }
        # D-2126: the S3 sends the battery-mode word and the rated-power
        # registers beside the batch (`settings_sync_body.c`). A value that is
        # not a register word is dropped, as if the box had not sent it.
        mode_word = body.get("batteryModeRegister")
        if _is_register_word(mode_word):
            snapshot["battery_mode_register"] = mode_word
        rated = body.get("ratedPowerRegisters")
        if isinstance(rated, list) and rated and all(_is_register_word(w) for w in rated):
            snapshot["rated_power_registers"] = list(rated)
        return snapshot, None
    brand_body = {k: v for k, v in body.items() if k not in ("inverterId", "modelId", "readAt")}
    if kind == "smg":
        # The cloud's `validateSmgBlocks` refuses what this refuses, so the
        # app reads one snapshot shape on either side.
        brand_body, error = onboarding_body("smg", brand_body)
        if error is not None:
            return None, error
        # Keep the identity from this authenticated sweep alongside its blocks.
        # Older boxes can still supply readable settings without a device type.
        device_type = body.get("deviceType")
        if type(device_type) is int and 0 < device_type < 65535:
            brand_body["deviceType"] = device_type
            firmware = body.get("firmware")
            if (
                isinstance(firmware, str)
                and 1 <= len(firmware) <= 32
                and firmware.isascii()
                and firmware.isprintable()
                and firmware.strip()
            ):
                brand_body["firmware"] = firmware if device_type == 0x3501 else firmware.strip()
    return {
        "inverter_id": inverter_id,
        "model_id": model_id,
        "kind": kind,
        **(
            {"edge_device_id": box.device_id, "edge_added_at": box.added_at}
            if kind == "smg"
            else {}
        ),
        "body": brand_body,
        "read_at": read_at,
    }, None


# Serialises the pairing-code binding: the check and the bind are two
# keystore round trips. `/edge/adopt` and `/edge/forget` (island_lan) hold it
# too, so a box is never bound while it is being replaced or removed.
EDGE_BOX_LOCK = asyncio.Lock()

# The header an unbound box presents its pairing code in, and the refusals this
# side answers for it (`edge_pair_code.json`, `tests/test_edge_contract.py`).
# A missing code is a 401, never `pair_code_missing`: nothing says the key
# belongs to a box at all.
PAIR_CODE_HEADER = "X-Pair-Code"
PAIR_CODE_INVALID = "pair_code_invalid"
PAIR_CODE_EXPIRED = "pair_code_expired"
PAIR_CODE_ERRORS = (PAIR_CODE_INVALID, PAIR_CODE_EXPIRED)

# hass.data[DOMAIN] key: deviceId -> the last `pair_code_*` refusal the box
# was given, `{"error", "at"}`, for `GET /api/svitgrid/edge/status`. In memory
# only: a box retrying a refused code would otherwise write the keystore on
# every request.
_EDGE_REFUSALS_KEY = "edge_pair_code_refusals"


def edge_refusals(hass) -> dict[str, dict]:
    """deviceId -> the box's last pairing-code refusal."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(_EDGE_REFUSALS_KEY, {})


# hass.data[DOMAIN] key: commandId -> the answer to a `factory_reset` a box
# confirmed, as `GET /api/svitgrid/edge/commands/{id}` serves it. The reload
# after the household's last box is forgotten builds no queue, so without
# this the app reads 404 for a reset that worked (svitgrid D-2225). In memory
# only, and capped: the app reads the answer within seconds.
_EDGE_RESET_ANSWERS_KEY = "edge_reset_answers"
_EDGE_RESET_ANSWERS_MAX = 20


def edge_reset_answers(hass) -> dict[str, dict]:
    """commandId -> the answer to a confirmed reset, `{id, state, ...}`."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(_EDGE_RESET_ANSWERS_KEY, {})


def command_answer(row: dict) -> dict:
    """What `GET /api/svitgrid/edge/commands/{id}` serves for one row."""
    return {
        "id": row["id"],
        "state": row["state"],
        "result": row["result"],
        "reason": row["reason"],
        "ackedAt": row["acked_at"],
    }


def _refuse_pair_code(hass, error: str, *device_ids: str) -> web.Response:
    """The 403 for `error`, recorded against each box it is about."""
    refusals = edge_refusals(hass)
    for device_id in device_ids:
        refusals[device_id] = {"error": error, "at": _server_time()}
    return HomeAssistantView.json({"error": error}, status_code=403)


def _invalid_code_boxes(state: KeystoreState, named: str | None) -> list[str]:
    """The box an invalid code is recorded against: the one the path names,
    else the only unbound box. With several unbound boxes nothing says which
    one presented it, so none is blamed."""
    if named:
        return [named] if named in state.edge_boxes else []
    unbound = [b.device_id for b in state.edge_boxes.values() if b.api_key is None]
    return unbound if len(unbound) == 1 else []


class _EdgeView(HomeAssistantView):
    """Base for the edge views: the no-boxes gate and the box's key."""

    requires_auth = False

    @staticmethod
    def _keystore(hass):
        return (hass.data.get(DOMAIN) or {}).get("keystore")

    async def _state(self, request) -> KeystoreState | web.Response:
        """The keystore state, or the 404 every edge view answers while no
        box is adopted. Runs before any auth check."""
        keystore = self._keystore(request.app["hass"])
        state = await keystore.load() if keystore is not None else None
        if state is None or not state.edge_boxes:
            return self.json({"error": "no_edge_boxes"}, status_code=404)
        return state

    async def _box(self, request, *, stamp: bool = True) -> EdgeBoxEntry | web.Response:
        """`_authorize`, and a box it lets through stamps its contact (#1305).
        The ingest views pass `stamp=False`: they stamp with telemetry."""
        box = await self._authorize(request)
        if stamp and isinstance(box, EdgeBoxEntry):
            await _note_contact(request.app["hass"], box)
        return box

    async def _authorize(self, request) -> EdgeBoxEntry | web.Response:
        """The adopted box the request's `X-API-Key` is bound to, or a refusal.

        An unknown key with an `X-Pair-Code` binds on the first contact, on
        any edge path, when the code is the live one of an unbound box: the
        key is bound to that box and the code is spent. A bound key that
        still sends its spent code (after a reboot) is let through, but one
        that presents another box's live code is refused, so a code never
        rebinds a key. The refusals are 403, never 401 or 410, so the app can
        tell them from an unknown key.
        """
        state = await self._state(request)
        if isinstance(state, web.Response):
            return state
        api_key = request.headers.get("X-API-Key") or ""
        pair_code = request.headers.get(PAIR_CODE_HEADER)
        box = state.edge_box_for_api_key(api_key)
        if box is not None:
            if pair_code and state.edge_box_for_pair_code(pair_code)[1] == "ok":
                return _refuse_pair_code(request.app["hass"], PAIR_CODE_INVALID, box.device_id)
            return box
        if not pair_code or not api_key:
            return self.json({"error": "unauthorized"}, status_code=401)
        async with EDGE_BOX_LOCK:
            return await self._bind(request, api_key, pair_code)

    async def _bind(self, request, api_key: str, pair_code: str) -> EdgeBoxEntry | web.Response:
        # Reloaded under the lock: two requests with the same code must not
        # both bind.
        keystore = self._keystore(request.app["hass"])
        state = await keystore.load()
        if state is None or not state.edge_boxes:
            return self.json({"error": "no_edge_boxes"}, status_code=404)
        box = state.edge_box_for_api_key(api_key)
        if box is not None:
            return box
        hass = request.app["hass"]
        box, verdict = state.edge_box_for_pair_code(pair_code)
        if verdict == "expired":
            issued = state.edge_box_issued_pair_code(pair_code)
            return _refuse_pair_code(
                hass, PAIR_CODE_EXPIRED, *([issued.device_id] if issued else [])
            )
        # A path naming a device id must name the box the code was issued for.
        named = request.match_info.get("device_id")
        if box is None or (named and named != box.device_id):
            return _refuse_pair_code(hass, PAIR_CODE_INVALID, *_invalid_code_boxes(state, named))
        try:
            await keystore.async_bind_edge_box(box.device_id, api_key)
        except KeyError:
            return _refuse_pair_code(hass, PAIR_CODE_INVALID)
        edge_refusals(hass).pop(box.device_id, None)
        _LOGGER.info("Edge box %s bound its key with a pairing code", box.device_id)
        await _prepare_bound_box(hass, box)
        return replace(box, api_key=api_key, pair_code_hash=None, pair_code_expires_at=None)


class EdgeHealthView(_EdgeView):
    url = "/health"
    name = "svitgrid:edge:health"

    async def get(self, request):
        state = await self._state(request)
        if isinstance(state, web.Response):
            return state
        return self.json({"status": "ok", "timestamp": _server_time()})


class EdgeMeView(_EdgeView):
    url = "/api/v3/me"
    name = "svitgrid:edge:me"

    async def get(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        hass = request.app["hass"]
        return self.json(
            {
                "executorType": "edge",
                "deviceId": box.device_id,
                "householdId": _household_id(hass),
            }
        )


class EdgeBootstrapView(_EdgeView):
    """A box never bootstraps here: the bootstrap reads `cloud_ep` only. One
    that reaches this path anyway gets a clear refusal, not a stray 200."""

    url = "/api/v1/edge-devices/bootstrap"
    name = "svitgrid:edge:bootstrap"

    async def post(self, request):
        state = await self._state(request)
        if isinstance(state, web.Response):
            return state
        return self.json({"error": "island_no_bootstrap"}, status_code=404)


class EdgeSyncSettingsView(_EdgeView):
    """Feeds the LAN settings mirror (`/api/svitgrid/settings`).

    A body it cannot store answers 200 `{"ok": false, "error"}`: the
    firmware only checks for 200, and a 4xx would make it retry every cycle.
    """

    url = "/api/v1/edge-devices/sync-settings"
    name = "svitgrid:edge:sync-settings"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        snapshot, error = _snapshot_from_settings_body(box, await _json_body(request))
        if error is not None:
            _LOGGER.info("Edge box %s: settings not stored (%s)", box.device_id, error)
            return self.json({"ok": False, "error": error})
        await store_edge_settings_snapshot(request.app["hass"], snapshot)
        return self.json({"ok": True})


def _entry_state(hass) -> dict | None:
    """The first config entry's state holding a reading store: the entry an
    edge box's readings, state and commands belong to."""
    for state in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(state, dict) and state.get("store") is not None:
            return state
    return None


async def _poll_interval_ms(hass, entry_state: dict, box: EdgeBoxEntry) -> int:
    queue = entry_state.get("edge_queue")
    if queue is not None and await queue.async_pending_count(box.device_id) > 0:
        return POLL_INTERVAL_PENDING_MS
    return _idle_poll_interval_ms(hass, entry_state)


def _idle_poll_interval_ms(hass, entry_state: dict) -> int:
    if entry_state.get("true_island") is True and not app_seen_within(hass, APP_IN_USE_WINDOW_S):
        return POLL_INTERVAL_UNWATCHED_MS
    return POLL_INTERVAL_IDLE_MS


async def _stamp_contact(store, box: EdgeBoxEntry, telemetry=None) -> None:
    """Record the box's 2xx as `lastContactAt`, with what its `telemetry`
    says about it. Keys the box did not send keep their last value."""
    state = dict(await store.get_edge_box_state(box.device_id) or {})
    now = _server_time()
    if isinstance(telemetry, dict):
        state.update({k: telemetry[k] for k in _TELEMETRY_STATE_KEYS if k in telemetry})
        state.update(board_state_of(telemetry))
        # EyBond reports register 184 independently of the settings sweep.
        # Keep the last report for each inverter across partial heartbeats.
        diagnostics = telemetry.get("inverterDiag")
        if isinstance(diagnostics, list):
            for diag in diagnostics:
                if not isinstance(diag, dict) or "collectorProtocolNumber" not in diag:
                    continue
                key = diag.get("inverterId")
                if not isinstance(key, str) or key not in box.inverter_ids:
                    continue
                number = diag["collectorProtocolNumber"]
                state.setdefault("collectorProtocols", {})[key] = {
                    "addedAt": box.added_at,
                    "number": number if type(number) is int and 0 <= number <= 65535 else None,
                }
        if "uptime" in telemetry:
            # When the uptime was true, so the app can grow it (svitgrid
            # D-2325): a paused box stamps contact without telemetry.
            state["uptimeAt"] = now
    state["lastContactAt"] = now
    await store.set_edge_box_state(box.device_id, state)


def _contact_stamps(entry_state: dict) -> dict[str, float]:
    """When each box's contact was last written, on the monotonic clock."""
    return entry_state.setdefault("edge_contact_stamped", {})


async def _note_contact(hass, box: EdgeBoxEntry) -> None:
    """Stamp `lastContactAt` for any box request, at most once every
    `CONTACT_STAMP_MIN_INTERVAL_S`. A paused box uploads nothing but still
    polls, and without this it read offline after 10 minutes. Best-effort: a
    failed stamp never fails the request."""
    entry_state = _entry_state(hass)
    if entry_state is None:
        return
    stamps = _contact_stamps(entry_state)
    now = _monotonic()
    last = stamps.get(box.device_id)
    if last is not None and now - last < CONTACT_STAMP_MIN_INTERVAL_S:
        return
    try:
        await _stamp_contact(entry_state["store"], box)
    except Exception:  # noqa: BLE001 - liveness must never fail a box request
        _LOGGER.warning("Edge box %s: contact not stamped", box.device_id, exc_info=True)
        return
    stamps[box.device_id] = now


async def _previous_reading(store, inverter_id: str) -> dict | None:
    """The inverter's latest stored reading, the cloud's `current/latest`
    the pipeline derives the next one from; None before the first."""
    for row in await store.live_snapshot():
        if row.get("inverterId") == inverter_id and isinstance(row.get("payload"), dict):
            return row["payload"]
    return None


async def _latest_grid_event(store, inverter_id: str) -> dict | None:
    """The box's latest grid event for the inverter, or None. A store that
    keeps no grid events (`add_grid_event`) has none to give."""
    latest = getattr(store, "latest_grid_event", None)
    return await latest(inverter_id) if latest is not None else None


async def _with_strings(hass, inverter_id: str, inverter: dict) -> dict:
    """The inverter with its `solarConfig.strings`, as on the cloud's document,
    when the app sent them (`solar_strings.py`)."""
    store = await solar_strings_if_readable(hass)
    layout = store.layout(inverter_id) if store is not None else None
    if layout is None:
        return inverter
    return {**inverter, "solarConfig": {"strings": layout["strings"]}}


async def _ingest_one(hass, store, box: EdgeBoxEntry, reading) -> dict:
    """Store one reading of the box; the per-item result in the cloud's shape."""
    inverter_id = reading.get("inverterId") if isinstance(reading, dict) else None
    if (
        not isinstance(inverter_id, str)
        or not inverter_id
        or not isinstance(reading.get("timestamp"), str)
    ):
        return {
            "ok": False,
            "inverterId": inverter_id if isinstance(inverter_id, str) else None,
            "error": "Validation error",
            "status": 400,
        }
    if inverter_id not in box.inverters:
        return {
            "ok": False,
            "inverterId": inverter_id,
            "error": "Inverter not found",
            "status": 404,
        }
    prev = edge_reading_pipeline.with_grid_event(
        await _previous_reading(store, inverter_id),
        await _latest_grid_event(store, inverter_id),
    )
    inverter = await _with_strings(hass, inverter_id, box.inverters[inverter_id])
    result = edge_reading_pipeline.process(reading, inverter, prev, now=_now())
    if result.rejected == "schema":
        # The cloud's schema answers 400, not 422.
        return {
            "ok": False,
            "inverterId": inverter_id,
            "error": "Validation error",
            "status": 400,
        }
    if result.store_data is None:
        return {
            "ok": False,
            "inverterId": inverter_id,
            "error": "Reading rejected",
            "reason": result.rejected,
            "status": 422,
        }
    await store.append(result.store_data)
    return {"ok": True, "inverterId": inverter_id}


def _socket_readings(value) -> list[dict]:
    """The well-formed items of a `socketReadings` list (`SocketReadingSchema`).
    Sockets never cost the readings beside them, so a bad item is skipped."""
    if not isinstance(value, list):
        return []

    def number(v) -> bool:
        return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)

    return [
        item
        for item in value[:64]
        if isinstance(item, dict)
        and isinstance(item.get("addr"), str)
        and item["addr"]
        and type(item.get("ep")) is int
        and all(number(item.get(k)) for k in ("power", "voltage", "current", "energy"))
        and (item.get("model") is None or isinstance(item["model"], str))
    ]


async def _store_socket_readings(
    entry_state: dict, box: EdgeBoxEntry, timestamp: str, value
) -> None:
    """Store the plug readings that rode an ingest. Best-effort, as the cloud
    runs them: a failure here never fails the ingest."""
    devices = entry_state.get("zigbee_devices")
    readings = _socket_readings(value)
    if devices is None or not readings:
        return
    try:
        await devices.async_store_socket_readings(box.device_id, timestamp, readings)
    except Exception:  # noqa: BLE001 - socket power must never fail the ingest
        _LOGGER.warning("Edge box %s: socket readings not stored", box.device_id, exc_info=True)


async def _store_bms(hass, entry_state: dict, box: EdgeBoxEntry, value) -> None:
    """Store the battery-pack report that rode an ingest batch. Best-effort,
    as the cloud runs it: a bad or failed report never fails the ingest."""
    packs = entry_state.get("bms_packs")
    report = valid_bms_report(value)
    if value is not None and report is None:
        _LOGGER.info("Edge box %s: bms report dropped (bad shape)", box.device_id)
    if packs is None or report is None:
        return
    try:
        await packs.async_store_report(
            box.device_id, report, received_at=_now(), tz_name=hass.config.time_zone
        )
    except Exception:  # noqa: BLE001 - battery packs must never fail the ingest
        _LOGGER.warning("Edge box %s: bms report not stored", box.device_id, exc_info=True)
        return
    queue = entry_state.get("edge_queue")
    if queue is None:
        return
    try:
        board = await bms_roster.async_board(entry_state.get("store"), box.device_id)
        await bms_roster.async_converge(
            packs,
            queue,
            _household_id(hass),
            box.device_id,
            report.get("rosterEpoch"),
            board=board,
        )
    except Exception:  # noqa: BLE001 - the next report re-drives the roster
        _LOGGER.warning("Edge box %s: bms roster not sent", box.device_id, exc_info=True)


def _household_id(hass) -> str | None:
    """The id `/api/v3/me` gives the box as its household."""
    entries = hass.config_entries.async_entries(DOMAIN)
    return entries[0].entry_id if entries else None


class EdgeIngestBatchView(_EdgeView):
    """The box's batch upload. Each reading gets its own result, so a reading
    of an inverter the box does not hold fails alone while the rest are
    stored. Never `dropped` or `stopped`: the integration has no cadence floor
    and never evicts a box."""

    url = "/api/v1/ingest/readings"
    name = "svitgrid:edge:ingest-readings"

    async def post(self, request):
        box = await self._box(request, stamp=False)
        if isinstance(box, web.Response):
            return box
        entry_state = _entry_state(request.app["hass"])
        if entry_state is None:
            return self.json({"error": "store_unavailable"}, status_code=503)
        body = await _json_body(request)
        readings = body.get("readings", []) if isinstance(body, dict) else None
        if not isinstance(readings, list):
            return self.json({"error": "Validation error"}, status_code=400)
        store = entry_state["store"]
        results = [
            await _ingest_one(request.app["hass"], store, box, reading) for reading in readings
        ]
        # Sockets ride a reading, taken at its time; a board with no inverter
        # sends them at the root of an empty batch (`readings.ts`).
        for reading, result in zip(readings, results, strict=True):
            if result["ok"]:
                await _store_socket_readings(
                    entry_state, box, reading["timestamp"], reading.get("socketReadings")
                )
        if not readings:
            await _store_socket_readings(entry_state, box, _iso_now(), body.get("socketReadings"))
        await _store_bms(request.app["hass"], entry_state, box, body.get("bms"))
        await _stamp_contact(store, box, body.get("telemetry"))
        await _box_reports_keys(request.app["hass"], box, body.get("telemetry"))
        _contact_stamps(entry_state)[box.device_id] = _monotonic()
        return self.json(
            {
                "results": results,
                "pollIntervalMs": await _poll_interval_ms(request.app["hass"], entry_state, box),
                "mqttPublishReadings": False,
                "ingestMode": "batch",
                "expectedInverterCount": len(box.inverter_ids),
                "serverTime": _server_time(),
            }
        )


class EdgeIngestReadingView(_EdgeView):
    """One reading, answered as the cloud answers the single path."""

    url = "/api/v1/ingest/reading"
    name = "svitgrid:edge:ingest-reading"

    async def post(self, request):
        box = await self._box(request, stamp=False)
        if isinstance(box, web.Response):
            return box
        entry_state = _entry_state(request.app["hass"])
        if entry_state is None:
            return self.json({"error": "store_unavailable"}, status_code=503)
        store = entry_state["store"]
        reading = await _json_body(request)
        result = await _ingest_one(request.app["hass"], store, box, reading)
        if not result["ok"]:
            refusal = {"error": result["error"]}
            if result.get("reason") is not None:
                refusal["reason"] = result["reason"]
            return self.json(refusal, status_code=result["status"])
        await _store_socket_readings(
            entry_state, box, reading["timestamp"], reading.get("socketReadings")
        )
        await _stamp_contact(store, box)
        _contact_stamps(entry_state)[box.device_id] = _monotonic()
        return self.json(
            {
                "success": True,
                "stored": True,
                "deduplicated": False,
                "mqttPublishReadings": False,
                "serverTime": _server_time(),
            }
        )


def _command_for_box(row: dict) -> dict:
    """A queued command in the names the box's `poll_task` reads. The
    phone's signature travels untouched, and only when there is one."""
    command = {
        "id": row["id"],
        "command": row["command"],
        "payload": row["payload"],
        "inverterId": row["inverter_id"],
    }
    signing = row.get("signing") or {}
    # `add_trusted_key` carries `signature` and `signerKeyId` beside its
    # `payload`; every other signed command carries `signedEventData`.
    for key in ("signedEventData", "signature", "signingKeyId", "signerKeyId"):
        if key in signing:
            command[key] = signing[key]
    # A Zigbee `set_state` names its device beside `payload`, and says how
    # long the tap has left, as the cloud does (`zigbee_poller.c` set_state).
    command.update(row.get("target") or {})
    if row["command"] == "set_state" and row.get("expires_at"):
        left = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00")) - _now()
        command["expiresInMs"] = max(0, int(left.total_seconds() * 1000))
    return command


@lru_cache(maxsize=128)
def _warn_large_poll(item: str, identifier: str, size: int) -> None:
    """Log a size problem once per item and size, even on one-second polls."""
    _LOGGER.warning(
        "%s %s would make the board poll %d bytes (limit %d)",
        item,
        identifier,
        size,
        BOARD_POLL_BYTES,
    )


def _poll_body(commands: list[dict], interval_ms: int) -> dict:
    return {
        "commands": commands,
        "serverTime": _server_time(),
        "executorType": "edge",
        "pollIntervalMs": interval_ms,
        "ingestMode": "batch",
        "periodicPollDisabled": False,
    }


class EdgeCommandsPollView(_EdgeView):
    """The box's command poll: one command at a time, as the box runs one per
    poll. `wait` is ignored (the box sends `wait=0`). Nothing pending is a 200
    with an empty list, never a 204, so the parser path stays the same.
    `config` is left out while the box's `configHash` matches."""

    url = "/api/v3/executors/commands"
    name = "svitgrid:edge:commands"

    async def get(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        hass = request.app["hass"]
        entry_state = _entry_state(hass) or {}
        queue = entry_state.get("edge_queue")
        config = build_edge_config(box)
        idle_ms = _idle_poll_interval_ms(hass, entry_state)

        def prepare(row: dict, more: bool) -> dict | None:
            # Keep the measured fields, including the time left on a switch tap.
            interval = POLL_INTERVAL_PENDING_MS if more else idle_ms
            reply = _poll_body([_command_for_box(row)], interval)
            size = len(self.json(reply).body)
            if size <= BOARD_POLL_BYTES:
                return reply
            _warn_large_poll("Command", row["id"], size)
            return None

        body = None
        if queue is not None:
            body = await queue.async_next_pending(box.device_id, prepare=prepare)
        if body is None:
            body = _poll_body([], await _poll_interval_ms(hass, entry_state, box))
        if request.query.get("configHash") != config["configHash"]:
            # The board removes inverters absent from a configuration. Send
            # the whole list and its hash together, even if both must wait.
            full = self.json({**body, "config": config})
            if len(full.body) <= BOARD_POLL_BYTES:
                return full
            alone = (
                self.json({**body, "commands": [], "config": config}) if body["commands"] else full
            )
            if len(alone.body) > BOARD_POLL_BYTES:
                _warn_large_poll("Configuration for", box.device_id, len(alone.body))
        return self.json(body)


async def _box_holds_key(hass, box: EdgeBoxEntry, payload) -> None:
    """The box acked the `add_trusted_key` queued by `/edge/keys/add`: the
    key is no longer pending on it."""
    public_key_hex = payload.get("publicKeyHex") if isinstance(payload, dict) else None
    keystore = (hass.data.get(DOMAIN) or {}).get("keystore")
    if keystore is None or not isinstance(public_key_hex, str):
        return
    await keystore.async_clear_box_pending(compute_key_id(public_key_hex), box.device_id)


async def _box_reports_keys(hass, box: EdgeBoxEntry, telemetry) -> None:
    """The box's telemetry names the keys it trusts, by prefix
    (`trustedKeyIdPrefixes`, cloud_uploader.c, on every batch to any
    endpoint): none of them is pending on it, now or when approved later
    (svitgrid D-2354). `trustedKeyCount: 0` comes with no list: the box holds
    no key, so a list kept from before no longer stands."""
    if not isinstance(telemetry, dict):
        return
    keystore = (hass.data.get(DOMAIN) or {}).get("keystore")
    if keystore is None:
        return
    prefixes = telemetry.get("trustedKeyIdPrefixes")
    if isinstance(prefixes, list):
        await keystore.async_clear_box_pending_by_prefixes(prefixes, box.device_id)
    elif _is_count(telemetry.get("trustedKeyCount")) and telemetry["trustedKeyCount"] == 0:
        await keystore.async_forget_box_key_prefixes(box.device_id)


async def _box_ran_signed(hass, box: EdgeBoxEntry, row: dict) -> None:
    """The box ran a command it refuses without a signature, signed by
    `signingKeyId`, so it holds that key: it is no longer pending on the box
    (svitgrid D-2354). A command the box runs unsigned proves nothing."""
    if row.get("command") not in EDGE_SIGNED_COMMANDS:
        return
    key_id = (row.get("signing") or {}).get("signingKeyId")
    keystore = (hass.data.get(DOMAIN) or {}).get("keystore")
    if keystore is None or not isinstance(key_id, str) or not key_id:
        return
    await keystore.async_clear_box_pending(key_id, box.device_id)


async def _apply_set_state(hass, row: dict) -> None:
    """The box switched the device. Not every device reports the change on
    its own, so without this the stored state stays on the old value."""
    devices = (_entry_state(hass) or {}).get("zigbee_devices")
    device_id = (row.get("target") or {}).get("smartDeviceId")
    on = (row.get("payload") or {}).get("on")
    if devices is not None and device_id and isinstance(on, bool):
        await devices.async_update(device_id, {"on": on})


# What a box's confirmed `pause` or `resume` says about `harvestPaused`.
_PAUSE_STATES = {"pause": True, "resume": False}


async def _forget_reset_box(hass, box: EdgeBoxEntry, row: dict) -> None:
    """The box wiped itself: it holds no key and no endpoint now, so it can
    never report here again. Forget it, as the cloud deletes a board that
    answers its reset (svitgrid #1306). Its queued rows stay, so the app still
    reads the reset's answer; a later adopt of the box drops them. The answer
    is also kept in memory, for the reload that builds no queue (D-2225)."""
    from .island_lan import _schedule_edge_reload  # island_lan imports this module

    answers = edge_reset_answers(hass)
    answers[row["id"]] = command_answer(row)
    while len(answers) > _EDGE_RESET_ANSWERS_MAX:
        answers.pop(next(iter(answers)))

    keystore = (hass.data.get(DOMAIN) or {}).get("keystore")
    if keystore is None:
        return
    async with EDGE_BOX_LOCK:
        removed = await keystore.async_remove_edge_box(box.device_id)
    edge_refusals(hass).pop(box.device_id, None)
    if removed:
        _LOGGER.info("Edge box %s reset itself and is forgotten", box.device_id)
        _schedule_edge_reload(hass)


async def _follow_inverter_change(hass, box: EdgeBoxEntry, row: dict) -> None:
    """The box added, changed or removed one of its inverters (svitgrid
    D-2168): Home Assistant's list for the box follows, so the `config` block
    and the reading pipeline agree with the box. The binding stays."""
    from .island_lan import (  # island_lan imports this module
        EDGE_ADOPT_INVERTER_KEYS,
        _schedule_edge_reload,
    )

    payload = row.get("payload") or {}
    inverter_id = payload.get("inverterId")
    keystore = (hass.data.get(DOMAIN) or {}).get("keystore")
    if keystore is None or not isinstance(inverter_id, str):
        return
    fields = {k: payload[k] for k in EDGE_ADOPT_INVERTER_KEYS if k in payload}
    async with EDGE_BOX_LOCK:
        state = await keystore.load()
        current = state.edge_boxes.get(box.device_id) if state is not None else None
        if current is None:
            return
        inverter_ids = list(current.inverter_ids)
        inverters = dict(current.inverters)
        if row["command"] == "remove_inverter":
            inverter_ids = [i for i in inverter_ids if i != inverter_id]
            inverters.pop(inverter_id, None)
        else:
            if inverter_id not in inverter_ids:
                inverter_ids.append(inverter_id)
            inverters[inverter_id] = {**inverters.get(inverter_id, {}), **fields}
        await keystore.async_add_edge_box(
            replace(current, inverter_ids=inverter_ids, inverters=inverters)
        )
    _LOGGER.info("Edge box %s: %s %s", box.device_id, row["command"], inverter_id)
    _schedule_edge_reload(hass)


async def apply_board_ack(hass, box: EdgeBoxEntry, row: dict) -> None:
    """Apply what a board command the box confirmed changes here (svitgrid
    #1312, `board_lan`). A paused box uploads no telemetry, so the
    `harvestPaused` of its batches cannot say it paused: its answer does."""
    if row["state"] != "success":
        return
    if row["command"] == "factory_reset":
        await _forget_reset_box(hass, box, row)
        return
    if row["command"] in ("add_inverter", "update_inverter", "remove_inverter"):
        await _follow_inverter_change(hass, box, row)
        return
    paused = _PAUSE_STATES.get(row["command"])
    store = (_entry_state(hass) or {}).get("store")
    if paused is not None and store is not None:
        state = dict(await store.get_edge_box_state(box.device_id) or {})
        state["harvestPaused"] = paused
        await store.set_edge_box_state(box.device_id, state)


class EdgeCommandAckView(_EdgeView):
    """The box's answer to one command. An id this box was not given answers
    200 `{"success": false, "status": "unknown"}`: a 4xx would only make the
    box retry it."""

    url = "/api/v3/executors/commands/{command_id}/ack"
    name = "svitgrid:edge:commands-ack"

    async def post(self, request, command_id: str):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        body = await _json_body(request)
        if not isinstance(body, dict):
            body = {}
        queue = (_entry_state(request.app["hass"]) or {}).get("edge_queue")
        row = None
        if queue is not None and body.get("transition") == "written":
            # A write the box issued but has not read back yet (TOU, battery
            # charge): it sends `success: false` on purpose, and the verdict
            # follows after the settle. Like the cloud, never close on it.
            row = await queue.async_get(command_id)
            if row is not None and row.get("device_id") not in (None, box.device_id):
                row = None
            if row is None:
                return self.json({"success": False, "status": "unknown"})
            return self.json({"success": True, "status": row["state"]})
        if queue is not None:
            row = await queue.async_ack(
                command_id,
                success=body.get("success") is True,
                result=body.get("result"),
                rejected=body.get("rejected"),
                reason=body.get("reason"),
                device_id=box.device_id,
            )
        if row is None:
            return self.json({"success": False, "status": "unknown"})
        if row["command"] == ADD_TRUSTED_KEY_COMMAND and row["state"] == "success":
            await _box_holds_key(request.app["hass"], box, row["payload"])
        if row["state"] == "success":
            await _box_ran_signed(request.app["hass"], box, row)
        if row["command"] == "set_state" and row["state"] == "success":
            await _apply_set_state(request.app["hass"], row)
        if row.get("source") == "board":
            await apply_board_ack(request.app["hass"], box, row)
        return self.json({"success": True, "status": row["state"]})


class EdgeGridEventView(_EdgeView):
    """The box's confirmed grid loss or return, ahead of its next reading.

    Answered as the cloud's `executor-grid-event.ts` answers it: a body it
    cannot parse is 400 and an inverter the box does not hold is 403 (the
    box drops the event on a 403 and retries a 400 three times); a `lost`
    the cloud would not trust is 200 `vetoed` and not stored. A stored event
    holds the inverter's `gridPresent` through the readings after it that
    cannot see the grid, for `EDGE_CONFIRM_STALENESS_MS`.
    """

    url = "/api/v3/executors/grid-event"
    name = "svitgrid:edge:grid-event"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        event, error = edge_reading_pipeline.parse_grid_event(await _json_body(request), now=_now())
        if error is not None:
            return self.json({"error": error}, status_code=400)
        inverter_id = event["inverterId"]
        if inverter_id not in box.inverter_ids and inverter_id not in box.inverters:
            return self.json({"error": "inverter_not_owned"}, status_code=403)
        entry_state = _entry_state(request.app["hass"])
        if entry_state is None:
            return self.json({"error": "store_unavailable"}, status_code=503)
        store = entry_state["store"]
        veto = edge_reading_pipeline.grid_event_veto(
            event, box.inverters.get(inverter_id), await _previous_reading(store, inverter_id)
        )
        if veto == "signals":
            answer = {"ok": True, "vetoed": True}
        elif veto is not None:
            answer = {"ok": True, "vetoed": True, "reason": veto}
        else:
            answer = {"ok": True, "deduped": not await store.add_grid_event(event)}
        if veto is not None:
            _LOGGER.info(
                "Edge box %s: grid event for %s not trusted (%s)", box.device_id, inverter_id, veto
            )
        await _stamp_contact(store, box)
        return self.json(answer)


class EdgeFirmwareCheckView(_EdgeView):
    url = "/api/v3/executors/firmware-check"
    name = "svitgrid:edge:firmware-check"

    async def get(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({"offer": None, "reason": "island"})


class EdgeMqttTokenView(_EdgeView):
    url = "/api/v3/edge-devices/{device_id}/mqtt-token"
    name = "svitgrid:edge:mqtt-token"

    async def post(self, request, device_id: str):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({"error": "island_no_mqtt"}, status_code=404)


class EdgeCoredumpView(_EdgeView):
    """Forwarded to the cloud under the box's id with Home Assistant's own
    key (svitgrid D-2112). The box erases its dump on any 2xx and keeps it
    for the next boot otherwise, so a cloud 5xx or no answer is a 502 and a
    4xx is passed through. A guest entry (no key) or a body that is not a
    JSON object is not forwarded and answers 200. The WARNING is the crash
    trace the owner sees in the Home Assistant log either way."""

    url = "/api/v1/edge-devices/coredump"
    name = "svitgrid:edge:coredump"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        try:
            body = await request.json()
        except ValueError:
            body = None
        dump = body if isinstance(body, dict) else {}
        _LOGGER.warning(
            "Edge box %s crashed: resetReason=%s crashSummary=%s",
            box.device_id,
            dump.get("resetReason"),
            dump.get("crashSummary"),
        )
        state = _entry_state(request.app["hass"]) or {}
        api_client = state.get("api_client")
        api_key = (state.get("entry_data") or {}).get("api_key")
        if not isinstance(body, dict) or api_client is None or not api_key:
            return self.json({"stored": False, "reason": "island"})
        try:
            status, answer = await api_client.post_coredump(
                api_key, body, for_device_id=box.device_id
            )
        except Exception as err:  # noqa: BLE001 - the box retries on a 502
            _LOGGER.warning(
                "Island coredump relay for box %s failed: %s", box.device_id, type(err).__name__
            )
            return self.json({"error": "forward_failed"}, status_code=502)
        if status >= 500:
            _LOGGER.warning(
                "Island coredump relay for box %s: cloud HTTP %s", box.device_id, status
            )
            return self.json({"error": "forward_failed"}, status_code=502)
        if status >= 400:
            _LOGGER.warning(
                "Island coredump relay for box %s refused: HTTP %s %s",
                box.device_id,
                status,
                answer,
            )
            return self.json(answer or {"error": "rejected"}, status_code=status)
        return self.json(answer or {"stored": True}, status_code=status)


class EdgeLogsView(_EdgeView):
    """`upload_logs` is an operator command sent through the cloud, so a box
    in island mode never asked for these parts. The 403 stops the upload and
    the box reports it in its own log."""

    url = "/api/v1/edge-devices/logs"
    name = "svitgrid:edge:logs"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        try:
            body = await request.json()
        except ValueError:
            body = None
        local_id = body.get("commandId") if isinstance(body, dict) else None
        state = _entry_state(request.app["hass"]) or {}
        relay = state.get("island_relay")
        if state and relay is None:
            return self.json({"error": "no_relay"}, status_code=503)
        cloud_id = relay.cloud_id_for(local_id) if relay and isinstance(local_id, str) else None
        api_client = state.get("api_client")
        api_key = (state.get("entry_data") or {}).get("api_key")
        if cloud_id is None or api_client is None or not api_key:
            return self.json({"error": "island"}, status_code=403)
        forwarded = {**body, "commandId": cloud_id}
        try:
            if body.get("done") is True:
                await api_client.post_log_summary(api_key, forwarded)
                relay.forget(local_id)
            else:
                await api_client.post_log_part(api_key, forwarded)
        except LogUploadRefused:
            return self.json({"error": "island"}, status_code=403)
        except LogUploadFailed as err:
            _LOGGER.warning("Island log relay for box %s refused: %s", box.device_id, err)
            status = err.status
            if status is not None and 400 <= status < 500:
                # Permanent: a retry would be refused the same way.
                return self.json({"error": err.error or "rejected"}, status_code=status)
            return self.json({"error": "forward_failed"}, status_code=502)
        except Exception as err:  # noqa: BLE001 - the box retries on a 502
            _LOGGER.warning(
                "Island log relay for box %s failed: %s", box.device_id, type(err).__name__
            )
            return self.json({"error": "forward_failed"}, status_code=502)
        return self.json({"ok": True})


class EdgePairAttemptsView(_EdgeView):
    url = "/api/v1/edge-devices/{device_id}/pair-attempts"
    name = "svitgrid:edge:pair-attempts"

    async def post(self, request, device_id: str):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({})


class EdgeUpdateInverterIpView(_EdgeView):
    """Records the inverter's new address on the box's entry. An inverter the
    box does not hold is ignored; the answer is 200 either way."""

    url = "/api/v1/edge-devices/update-inverter-ip"
    name = "svitgrid:edge:update-inverter-ip"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        inverter_id = body.get("inverterId")
        ip_address = body.get("ipAddress")
        if (
            isinstance(inverter_id, str)
            and isinstance(ip_address, str)
            and ip_address
            and inverter_id in box.inverters
        ):
            inverters = {
                **box.inverters,
                inverter_id: {**box.inverters[inverter_id], "ipAddress": ip_address},
            }
            keystore = self._keystore(request.app["hass"])
            await keystore.async_add_edge_box(replace(box, inverters=inverters))
        return self.json({})


# A kick for a device that joined outside a permit-join window stays
# deliverable this long, as the cloud's `ROGUE_KICK_TTL_MS`: one that arrives
# later could land on a device the owner has meanwhile started pairing.
ROGUE_KICK_TTL_S = 600


def _zigbee_join_body(body) -> dict | None:
    """`addr`, `ieee` and `endpoint` of a `device-joined` body, or None when
    the cloud's `ZigbeeDeviceJoinedSchema` would refuse it."""
    if not isinstance(body, dict):
        return None
    addr, ieee, endpoint = body.get("addr"), body.get("ieee"), body.get("endpoint", 1)
    if not isinstance(addr, str) or not addr or not isinstance(ieee, str) or not ieee:
        return None
    if type(endpoint) is not int or not 0 <= endpoint <= 255:
        return None
    return {"addr": addr, "ieee": ieee, "endpoint": endpoint}


async def _kick_unpaired(queue, box: EdgeBoxEntry, addr: str, ieee: str) -> None:
    """Queue `remove_device` for a device that joined the box outside its
    window, unless one for the same IEEE is already waiting."""
    pending = await queue.async_pending(box.device_id, "remove_device")
    if any(str(row["payload"].get("ieee", "")).lower() == ieee.lower() for row in pending):
        return
    await queue.async_enqueue(
        box.device_id,
        "remove_device",
        {"addr": addr, "ieee": ieee},
        signing=None,
        inverter_id=None,
        source="zigbee_join",
        ttl_s=ROGUE_KICK_TTL_S,
    )


class EdgeZigbeeDeviceJoinedView(_EdgeView):
    """A Zigbee device joined the box (`smart-devices.ts` device-joined).

    A device Home Assistant knows updates its address and is reachable again,
    whichever box it joined. An unknown one is stored only while the box's
    permit-join window is open; otherwise it is refused with the cloud's 403
    and a `remove_device` is queued, so a device nobody is pairing does not
    stay on the mesh.
    """

    url = "/api/v1/edge-devices/zigbee/device-joined"
    name = "svitgrid:edge:zigbee-device-joined"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        entry_state = _entry_state(request.app["hass"]) or {}
        devices = entry_state.get("zigbee_devices")
        if devices is None:
            return self.json({"error": "store_unavailable"}, status_code=503)
        join = _zigbee_join_body(await _json_body(request))
        if join is None:
            return self.json({"error": "Validation error"}, status_code=400)
        known = await devices.async_get(device_id_for_ieee(join["ieee"]))
        if known is not None:
            await devices.async_update(
                known["id"],
                {
                    "deviceId": box.device_id,
                    "addr": join["addr"],
                    "endpoint": join["endpoint"],
                    "reachable": True,
                    "unreachableSince": None,
                    "lastSeen": zigbee_now_iso(),
                },
            )
            return self.json({"success": True, "smartDeviceId": known["id"], "isNew": False})
        if not await devices.async_permit_join_open(box.device_id):
            _LOGGER.info(
                "Edge box %s: Zigbee %s joined outside a pairing window, removing it",
                box.device_id,
                join["ieee"],
            )
            queue = entry_state.get("edge_queue")
            if queue is not None:
                await _kick_unpaired(queue, box, join["addr"], join["ieee"])
            return self.json({"error": "No active pairing window", "isNew": False}, status_code=403)
        device = await devices.async_add(
            box.device_id, join["ieee"], join["addr"], join["endpoint"]
        )
        return self.json({"success": True, "smartDeviceId": device["id"], "isNew": True})


def _zigbee_state_fields(device: dict, body: dict) -> dict:
    """What a `state-update` body changes on a stored device.

    The three shapes: a state change (`on`, `reachable: true`), reachability
    (`reachable` alone) and the roster resync (`on`, `caps`, `model`, `ieee`,
    `manufacturer`). Only `reachable` reflects a live exchange: its absence
    on a resync is no news and never clears an unreachable verdict.
    """
    fields = {}
    if isinstance(body.get("on"), bool):
        fields["on"] = body["on"]
    reachable = body.get("reachable")
    if isinstance(reachable, bool):
        fields["reachable"] = reachable
        if not reachable and device["reachable"] is not False:
            fields["unreachableSince"] = zigbee_now_iso()
        elif reachable:
            fields["unreachableSince"] = None
    # Liveness is refreshed only while the device answers.
    answering = reachable if isinstance(reachable, bool) else device["reachable"] is not False
    if answering:
        fields["lastSeen"] = zigbee_now_iso()
    if body["addr"] != device["addr"]:
        fields["addr"] = body["addr"]
    if type(body.get("caps")) is int and 0 <= body["caps"] <= 255:
        fields["caps"] = body["caps"]
    for key in ("model", "manufacturer"):
        if isinstance(body.get(key), str) and body[key]:
            fields[key] = body[key]
    return fields


class EdgeZigbeeStateUpdateView(_EdgeView):
    """A Zigbee device's state, reachability or roster row (`smart-devices.ts`
    state-update). A device Home Assistant does not hold on this box is
    ignored with a 200, as the cloud ignores one with no row, so the box does
    not retry it."""

    url = "/api/v1/edge-devices/zigbee/state-update"
    name = "svitgrid:edge:zigbee-state-update"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        devices = (_entry_state(request.app["hass"]) or {}).get("zigbee_devices")
        if devices is None:
            return self.json({"error": "store_unavailable"}, status_code=503)
        body = await _json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get("addr"), str) or not body["addr"]:
            return self.json({"error": "Validation error"}, status_code=400)
        ieee = body.get("ieee") if isinstance(body.get("ieee"), str) and body["ieee"] else None
        device = await devices.async_find_on_box(box.device_id, ieee, body["addr"])
        if device is None:
            return self.json({"success": True, "ignored": True})
        await devices.async_update(device["id"], _zigbee_state_fields(device, body))
        return self.json({"success": True})


def _sensor_readings(body) -> list[dict] | None:
    """The `sensorReadings` of a body, or None when the cloud's
    `SensorReadingsPayloadSchema` would refuse it."""
    readings = body.get("sensorReadings") if isinstance(body, dict) else None
    if not isinstance(readings, list) or not 1 <= len(readings) <= 16:
        return None

    def integer(v, low=None) -> bool:
        return type(v) is int and (low is None or v >= low)

    for item in readings:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("addr"), str)
            or not item["addr"]
            or not integer(item.get("ep"), 1)
            or item["ep"] > 240
            or not integer(item.get("ageMs"), 0)
        ):
            return None
        metrics = {"temperature": None, "humidity": 0, "battery": 0}
        if all(item.get(k) is None for k in metrics):
            return None
        if any(item.get(k) is not None and not integer(item[k], low) for k, low in metrics.items()):
            return None
    return readings


class EdgeZigbeeSinkView(_EdgeView):
    """The box's Zigbee sensor readings (`smart-devices.ts` sensor-readings):
    temperature, humidity and battery, stored for each device the box holds.
    A reading of a device Home Assistant does not hold is counted and dropped,
    never stored, as the cloud drops it. The path's id is not read: the key
    names the box."""

    url = "/api/v1/edge-devices/{device_id}/sensor-readings"
    name = "svitgrid:edge:zigbee"

    async def post(self, request, **_match):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        devices = (_entry_state(request.app["hass"]) or {}).get("zigbee_devices")
        if devices is None:
            return self.json({"error": "store_unavailable"}, status_code=503)
        readings = _sensor_readings(await _json_body(request))
        if readings is None:
            return self.json({"error": "Invalid sensor readings"}, status_code=400)
        stored, ignored = await devices.async_store_sensor_readings(box.device_id, readings, _now())
        return self.json({"success": True, "stored": stored, "ignored": ignored})


class EdgeChargerSinkView(_EdgeView):
    """EV chargers are a non-goal on an island and the `config` block lists
    none, but a box that still holds a charger from an earlier cloud config
    posts its state, relay and command acks: a 200 keeps it off a 404 storm."""

    url = "/api/v3/executors/charger-state"
    extra_urls = [
        "/api/v3/executors/charger-relay",
        "/api/v3/executors/ocpp-relay",
        "/api/v3/executors/chargers/commands/{command_id}/ack",
    ]
    name = "svitgrid:edge:charger"

    async def post(self, request, **_match):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({})


class EdgeTuyaReadingsSinkView(_EdgeView):
    """A board that serves Tuya Wi-Fi sockets keeps doing so on an island, with
    the keys it took from the cloud, and keeps posting their readings. The
    island keeps no socket history: a 200 keeps the board off a 404 storm."""

    url = "/api/v3/executors/smart-devices/readings"
    name = "svitgrid:edge:tuya-readings"

    async def post(self, request):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({})


class EdgeTuyaKeyView(_EdgeView):
    """The island holds no Tuya local key. A board asks for one only after a
    socket refused its stored key; a 404 leaves it on that stored key."""

    url = "/api/v3/executors/smart-devices/{smart_device_id}/tuya-key"
    name = "svitgrid:edge:tuya-key"

    async def get(self, request, **_match):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({"error": "key_unavailable"}, status_code=404)


class EdgeRegisterSnapshotView(_EdgeView):
    """The registers of an onboarding run go to the cloud only: a box with an
    island endpoint never sends them."""

    url = "/api/v1/edge-devices/{device_id}/register-snapshot"
    name = "svitgrid:edge:register-snapshot"

    async def post(self, request, **_match):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({"error": "island"}, status_code=403)


class EdgeMatterPairingView(_EdgeView):
    """A box asks for a Matter pairing only when its `config` names one, and
    an island never does. The cloud alone pairs a device."""

    url = "/api/v3/executors/matter/pairing/{pairing_id}"
    name = "svitgrid:edge:matter-pairing"

    async def get(self, request, **_match):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({"error": "island_no_matter_pairing"}, status_code=404)


class EdgeMatterPairingPostView(_EdgeView):
    """The box's two answers to a Matter pairing, for the same reason."""

    url = "/api/v3/executors/matter/pairing/{pairing_id}/grant"
    extra_urls = ["/api/v3/executors/matter/pairing/{pairing_id}/result"]
    name = "svitgrid:edge:matter-pairing-post"

    async def post(self, request, **_match):
        box = await self._box(request)
        if isinstance(box, web.Response):
            return box
        return self.json({"error": "island_no_matter_pairing"}, status_code=404)


EDGE_VIEWS = (
    EdgeHealthView,
    EdgeMeView,
    EdgeBootstrapView,
    EdgeSyncSettingsView,
    EdgeIngestBatchView,
    EdgeIngestReadingView,
    EdgeCommandsPollView,
    EdgeCommandAckView,
    EdgeGridEventView,
    EdgeFirmwareCheckView,
    EdgeMqttTokenView,
    EdgeCoredumpView,
    EdgeLogsView,
    EdgePairAttemptsView,
    EdgeUpdateInverterIpView,
    EdgeZigbeeDeviceJoinedView,
    EdgeZigbeeStateUpdateView,
    EdgeZigbeeSinkView,
    EdgeChargerSinkView,
    EdgeTuyaReadingsSinkView,
    EdgeTuyaKeyView,
    EdgeRegisterSnapshotView,
    EdgeMatterPairingView,
    EdgeMatterPairingPostView,
)
