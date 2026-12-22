"""Tuya Wi-Fi sockets over the LAN for the app on an island (svitgrid D-4127).

Home Assistant controls a station's Tuya sockets (`tuya/host.py`). On an
island the app reads and switches them here instead of through the cloud.
Every route needs the island key. The answers take the shape of the cloud's
smart-device routes, so the app's models parse them unchanged:

- `GET /api/svitgrid/tuya/devices`: `{"devices": [<device>...]}`.
- `GET /api/svitgrid/tuya/devices/{id}`: `<device>`, or 404 `not_found`.
- `GET /api/svitgrid/tuya/devices/{id}/readings?from=<iso>&to=<iso>`: the
  socket's 5-minute averages, `{from, to, hours, bucketMinutes, points:
  [{at, power?, voltage?, current?}]}` in W, V and A. The window defaults to
  the last 24 hours and is cut to the last 7 days of it.
- `POST /api/svitgrid/tuya/devices/{id}/command`: the signed `set_state` the
  app sends the cloud, `{command: "set_state", payload: {on}, signingKeyId,
  signedEventData, signature, commandId}`. Answers `{"on": bool}`.

A `<device>` carries what the host knows and leaves out the rest. It never
carries the socket's local key.
"""

from __future__ import annotations

import logging
import math
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from . import island_lan
from .command_auth import verify_signed_command
from .const import DOMAIN
from .island_lan import _island_key_ok, _json_error, signed_write_freshness_error
from .tuya.host import (
    KEY_REFUSED,
    SOCKET_NOT_FOUND,
    SOCKET_TIMEOUT,
    UNKNOWN_SOCKET,
    TuyaCommandFailure,
)

_LOGGER = logging.getLogger(__name__)

READINGS_DEFAULT = timedelta(hours=24)
READINGS_MAX = timedelta(days=7)
BUCKET_MINUTES = 5

# The app signs `validUntil` 2 minutes ahead. A later one is refused, with
# room for a phone clock that runs ahead of this one: a signature is kept as
# spent only until its `validUntil`, so that bounds the spent memory too.
VALID_UNTIL_MAX_AHEAD_MS = 15 * 60 * 1000
# A retry of the same `commandId` within this window is answered, not run.
COMMAND_ID_TTL_S = 300
# Spent signatures kept until their `validUntil`, at most this many.
SPENT_MEMORY = 1000

# The HTTP status of each reason the host fails a `set_state` with.
FAILURE_STATUS = {
    UNKNOWN_SOCKET: 404,
    SOCKET_NOT_FOUND: 503,
    KEY_REFUSED: 502,
    SOCKET_TIMEOUT: 504,
}


def _utcnow() -> datetime:
    """Now, in UTC. Seam for tests to pin the clock."""
    return datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _hosts(hass) -> list[tuple[Any, dict]]:
    """Each entry's Tuya host with the entry's data."""
    out = []
    for value in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(value, dict) and value.get("tuya_host") is not None:
            entry_data = value.get("entry_data")
            out.append((value["tuya_host"], entry_data if isinstance(entry_data, dict) else {}))
    return out


def _find(hass, device_id: str) -> tuple[Any, dict, dict] | None:
    """The host that serves `device_id`, its entry's data and the socket's
    snapshot, or None."""
    for host, entry_data in _hosts(hass):
        snap = host.snapshot(device_id)
        if snap is not None:
            return host, entry_data, snap
    return None


def device_body(snap: dict, entry_data: dict) -> dict:
    """One socket in the cloud's smart-device shape (`SmartSwitch.fromJson`).
    A field the host does not know is left out."""
    state: dict[str, Any] = {}
    for key, name in (
        ("on", "on"),
        ("powerW", "power"),
        ("voltageV", "voltage"),
        ("currentA", "current"),
    ):
        if snap.get(key) is not None:
            state[name] = snap[key]
    if snap.get("powerAt") is not None:
        state["powerAt"] = _iso(snap["powerAt"])
    if snap.get("todayEnergyKwh") is not None:
        state["todayEnergyKwh"] = round(snap["todayEnergyKwh"], 4)
    body: dict[str, Any] = {"id": snap["id"]}
    household = entry_data.get("household_id")
    if isinstance(household, str) and household:
        body["householdId"] = household
    if snap.get("name"):
        body["name"] = snap["name"]
    body.update(type="switch", protocol="tuya_wifi", tuyaDeviceId=snap["tuyaDeviceId"])
    if snap.get("ip"):
        body["ip"] = snap["ip"]
    if snap.get("protocolVersion"):
        body["tuyaProtocolVersion"] = snap["protocolVersion"]
    if snap.get("reachable") is not None:
        body["reachable"] = snap["reachable"]
    body["status"] = "online" if snap.get("reachable") else "offline"
    if snap.get("lastSeen") is not None:
        body["lastSeen"] = _iso(snap["lastSeen"])
    body["state"] = state
    controller = entry_data.get("edge_device_id")
    body["controller"] = {
        "kind": "home_assistant",
        "deviceId": controller if isinstance(controller, str) and controller else None,
    }
    return body


class _TuyaView(HomeAssistantView):
    requires_auth = False


class TuyaDevicesView(_TuyaView):
    """GET /api/svitgrid/tuya/devices: every socket this install serves."""

    url = "/api/svitgrid/tuya/devices"
    name = "api:svitgrid:tuya:devices"

    async def get(self, request) -> web.Response:  # noqa: D102
        hass = request.app["hass"]
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        devices = [
            device_body(snap, entry_data)
            for host, entry_data in _hosts(hass)
            for snap in host.snapshots()
        ]
        return web.json_response({"devices": devices})


class TuyaDeviceView(_TuyaView):
    """GET /api/svitgrid/tuya/devices/{id}: one socket."""

    url = "/api/svitgrid/tuya/devices/{device_id}"
    name = "api:svitgrid:tuya:device"

    async def get(self, request, device_id: str) -> web.Response:  # noqa: D102
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        found = _find(request.app["hass"], device_id)
        if found is None:
            return _json_error(404, "not_found")
        _, entry_data, snap = found
        return web.json_response(device_body(snap, entry_data))


class TuyaDeviceReadingsView(_TuyaView):
    """GET /api/svitgrid/tuya/devices/{id}/readings?from=&to=: the socket's
    5-minute averages that start in [from, to)."""

    url = "/api/svitgrid/tuya/devices/{device_id}/readings"
    name = "api:svitgrid:tuya:device:readings"

    async def get(self, request, device_id: str) -> web.Response:  # noqa: D102
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        raw_from, raw_to = request.query.get("from"), request.query.get("to")
        to_dt = _parse_iso(raw_to) if raw_to else _utcnow()
        from_dt = _parse_iso(raw_from) if raw_from else None
        if to_dt is None or (raw_from and from_dt is None):
            return _json_error(400, "bad_request", detail="from and to must be ISO 8601")
        if from_dt is None:
            from_dt = to_dt - READINGS_DEFAULT
        if from_dt >= to_dt:
            return _json_error(400, "bad_request", detail="from must be before to")
        from_dt = max(from_dt, to_dt - READINGS_MAX)
        found = _find(request.app["hass"], device_id)
        if found is None:
            return _json_error(404, "not_found")
        host = found[0]
        points = host.readings(device_id, from_dt, to_dt) or []
        return web.json_response(
            {
                "from": _iso(from_dt),
                "to": _iso(to_dt),
                "hours": math.ceil((to_dt - from_dt).total_seconds() / 3600),
                "bucketMinutes": BUCKET_MINUTES,
                "points": [{**p, "at": _iso(p["at"])} for p in points],
            }
        )


def _signed_on(event: dict) -> bool | None:
    """The `on` a set_state event signs: top-level in the cloud path's event
    (`buildSmartDeviceSignedEventData`), under `payload` in the island one
    (`buildIslandSmartDeviceSignedEventData`). None when it signs neither,
    or two that disagree."""
    values = []
    if "on" in event:
        values.append(event["on"])
    payload = event.get("payload")
    if isinstance(payload, dict) and "on" in payload:
        values.append(payload["on"])
    if not values or not all(isinstance(v, bool) for v in values):
        return None
    return values[0] if all(v == values[0] for v in values) else None


class TuyaDeviceCommandView(_TuyaView):
    """POST /api/svitgrid/tuya/devices/{id}/command: a signed `set_state`.

    The checks run in this order: the island key (401), the body (400), the
    signature by a trusted key (403 `signature_invalid`), the signed event's
    binding to the route's `{id}` and to `payload.on` (403
    `command_mismatch`), its `validUntil` (403 `expired`), a retry of the
    same `commandId` (answered, not run again), the signed `nonce` and `ts`
    when the event carries them (403 `stale_request`, `replayed`), and a
    signature spent before (403 `replayed`). A signature is spent only by a
    switch that ran, so a failed switch may be retried as signed.
    """

    url = "/api/svitgrid/tuya/devices/{device_id}/command"
    name = "api:svitgrid:tuya:device:command"

    def __init__(self) -> None:
        self._seen_commands: dict[str, tuple[float, bool]] = {}
        self._spent: OrderedDict[str, int] = OrderedDict()

    def _spend(self, signature: str, valid_until_ms: int, now_ms: int) -> None:
        for sig, until in list(self._spent.items()):
            if until < now_ms:
                del self._spent[sig]
        self._spent[signature] = valid_until_ms
        while len(self._spent) > SPENT_MEMORY:
            self._spent.popitem(last=False)

    async def post(self, request, device_id: str) -> web.Response:  # noqa: D102
        hass = request.app["hass"]
        if not await _island_key_ok(request):
            return _json_error(401, "unauthorized")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _json_error(400, "bad_request")
        if not isinstance(body, dict):
            return _json_error(400, "bad_request")
        payload = body.get("payload")
        key_id = body.get("signingKeyId")
        event = body.get("signedEventData")
        signature = body.get("signature")
        command_id = body.get("commandId")
        if (
            body.get("command") != "set_state"
            or not isinstance(payload, dict)
            or not isinstance(payload.get("on"), bool)
            or not isinstance(key_id, str)
            or not key_id
            or not isinstance(event, dict)
            or not isinstance(signature, str)
            or not signature
            or (command_id is not None and not isinstance(command_id, str))
        ):
            return _json_error(400, "bad_request")

        keystore = hass.data.get(DOMAIN, {}).get("keystore")
        state = await keystore.load() if keystore is not None else None
        trusted = state.trusted_public_keys_hex if state is not None else {}
        if not verify_signed_command(trusted, key_id, event, signature):
            return _json_error(403, "signature_invalid")

        on = payload["on"]
        if (
            event.get("command", "set_state") != "set_state"
            or event.get("smartDeviceId") != device_id
            or _signed_on(event) is not on
        ):
            return _json_error(403, "command_mismatch")

        now_ms = island_lan._now_ms()
        valid_until = _parse_iso(event.get("validUntil"))
        if valid_until is None:
            return _json_error(400, "bad_request", detail="validUntil must be ISO 8601")
        valid_until_ms = int(valid_until.timestamp() * 1000)
        if valid_until_ms < now_ms:
            return _json_error(403, "expired")
        if valid_until_ms > now_ms + VALID_UNTIL_MAX_AHEAD_MS:
            return _json_error(400, "bad_request", detail="validUntil is too far ahead")

        mono = time.monotonic()
        for cid, (at, _) in list(self._seen_commands.items()):
            if mono - at > COMMAND_ID_TTL_S:
                del self._seen_commands[cid]
        if command_id is not None and command_id in self._seen_commands:
            return web.json_response({"on": self._seen_commands[command_id][1]})

        stale = signed_write_freshness_error(hass, event, "POST /tuya/devices/{id}/command")
        if stale is not None:
            return stale
        if signature in self._spent:
            return _json_error(403, "replayed")

        found = _find(hass, device_id)
        if found is None:
            return _json_error(404, UNKNOWN_SOCKET)
        host = found[0]
        try:
            result = await host.execute_set_state(device_id, on)
        except TuyaCommandFailure as err:
            _LOGGER.warning("Tuya set_state over the LAN for %s failed: %s", device_id, err.reason)
            return _json_error(FAILURE_STATUS.get(err.reason, 502), err.reason)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Tuya set_state over the LAN for %s failed", device_id)
            return _json_error(502, "executor_error")

        self._spend(signature, valid_until_ms, now_ms)
        if command_id is not None:
            self._seen_commands[command_id] = (mono, on)
        return web.json_response({"on": bool(result.get("on", on))})


TUYA_LAN_VIEWS = (
    TuyaDevicesView,
    TuyaDeviceView,
    TuyaDeviceReadingsView,
    TuyaDeviceCommandView,
)
