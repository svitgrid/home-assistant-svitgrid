"""A command that the server sends inside an MQTT message, so that this
integration does not fetch it over HTTPS (svitgrid P-159).

A port of the board's `direct_command.c`. The message has four parts, split by
a line feed: a fixed label, the id of the server's key, a signature, and a JSON
body. The signature covers the label, its line feed and the body as received,
so nothing is parsed before it is verified. The server writes it in
`services/api/src/services/direct-commands/message.ts`, and
`tests/fixtures/direct_command_vectors.h` holds messages that it signed.

Everything here refuses by default. A refused message is not answered: the
server then wakes the poller, and the poll delivers the command.

Pure: no Home Assistant, no clock, no I/O.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from .signing import compute_key_id, public_key_from_hex

LABEL = b"svitgrid-direct-command-v1"
MESSAGE_MAX = 4096
# The server's key in use, and the other one of a rotation.
KEYS_MAX = 2
ID_MAX = 40
# A message may not ask to be valid for longer than this.
VALID_MAX_MS = 60_000
# How far the server's clock may be ahead of this host's.
CLOCK_AHEAD_MS = 10_000
# 2025-01-01 UTC: a host clock before it is not set.
CLOCK_SET_MS = 1_735_689_600_000
_JS_SAFE_MAX = 2**53 - 1

# Every command that may come this way. Each one is also in the dispatch of
# command_poller.process_command (tests/test_direct_message.py compares them).
#
# Not here, so they stay on the poll: the commands that change the trusted
# keys, and the ones that reload the integration or change its connection
# (POLL_ONLY_COMMANDS). A name on neither list is refused too.
DIRECT_COMMANDS = frozenset(
    {
        # this integration
        "poll_now",
        "upload_logs",
        # sockets
        "set_state",
        # reads of an inverter
        "read_inverter_settings",
        "scan_registers",
        "register_dump",
        # writes to an inverter
        "set_inverter_setting",
        "apply_priority_profile",
        "restore_priority_profile",
        "set_battery_charge",
        "restore_battery_charge",
        "set_battery_charge_current",
        "restore_battery_charge_current",
        "set_grid_charge_current",
        "restore_grid_charge_current",
        "set_work_mode",
        "restore_work_mode",
        "set_solar_sell",
        "restore_solar_sell",
        "set_sell_power_cap",
        "restore_sell_power_cap",
        "set_grid_charge_toggle",
        "restore_grid_charge_toggle",
        "set_gen_force",
        "restore_gen_force",
        "set_gen_port_mode",
        "restore_gen_port_mode",
        "set_energy_pattern",
        "restore_energy_pattern",
        "set_smg_soc_thresholds",
        "restore_smg_soc_thresholds",
        "set_srne_schedule",
        "restore_srne_schedule",
    }
)

# The one charger command that this integration runs.
DIRECT_CHARGER_COMMANDS = frozenset({"evse_ocpp"})

POLL_ONLY_COMMANDS = frozenset(
    {
        "add_trusted_key",
        "revoke_trusted_key",
        "clear_trusted_keys",
        "set_cloud_endpoint",
        "enable_island",
        "disable_island",
        "set_cloud_ingest",
        "set_harvest_config",
        "add_inverter",
        "remove_inverter",
        "set_read_source",
    }
)


class MessageRefused(Exception):
    """The message is not acted on. `reason` is for the log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class DirectTrust:
    """What a message is checked with. It comes with the MQTT token, over HTTPS."""

    device_id: str
    station_id: str
    keys: Mapping[str, ec.EllipticCurvePublicKey]

    @property
    def commands_topic(self) -> str:
        return f"devices/{self.device_id}/commands"

    @property
    def results_topic(self) -> str:
        return f"devices/{self.device_id}/results"


def parse_trust(direct: Any, device_id: Any) -> DirectTrust | None:
    """Reads `directCommands` of the token answer. None when it is absent or
    damaged, and then no command comes this way."""
    if not isinstance(direct, dict):
        return None
    station_id = direct.get("stationId")
    keys = direct.get("keys")
    if not isinstance(device_id, str) or not device_id or set(device_id) & set("/+#"):
        return None
    if not isinstance(station_id, str) or not station_id or not isinstance(keys, list):
        return None
    held: dict[str, ec.EllipticCurvePublicKey] = {}
    for entry in keys:
        if len(held) >= KEYS_MAX:
            break
        key_hex = entry.get("publicKeyHex") if isinstance(entry, dict) else None
        if not isinstance(key_hex, str):
            continue
        try:
            held[compute_key_id(key_hex)] = public_key_from_hex(key_hex)
        except ValueError:
            continue
    return DirectTrust(device_id, station_id, held) if held else None


@dataclass(frozen=True)
class CommandRef:
    """One command, whatever queue and whatever way it came from."""

    id: str
    name: str
    charger: bool
    # The server sent `order` or `attempt`. Without them it is an older one,
    # which repeats an id also when it wants a second run.
    numbered: bool
    order: int  # only grows; 0: none
    attempt: int  # 0: the first one
    socket: str  # which socket a `set_state` switches; "": none

    @property
    def listed(self) -> bool:
        return self.name in (DIRECT_CHARGER_COMMANDS if self.charger else DIRECT_COMMANDS)


def is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _socket_of(command: Mapping[str, Any]) -> str:
    """The device id outlives a new Zigbee address, so it comes first."""
    device = command.get("smartDeviceId")
    if isinstance(device, str) and device:
        return f"id:{device}"
    address = command.get("zigbeeAddr")
    if isinstance(address, str) and address:
        endpoint = command.get("zigbeeEndpoint")
        return f"zigbee:{address}#{endpoint if is_number(endpoint) else 0}"
    return ""


def describe(command: Any) -> CommandRef | None:
    """None when `command` has no id or no name."""
    if not isinstance(command, dict):
        return None
    name = command.get("command")
    # The same test as the dispatch in command_poller.py makes.
    charger = name is None and str(command.get("type") or "").startswith("evse_")
    if charger:
        name = command["type"]
    command_id = command.get("commandId") or command.get("id")
    if not isinstance(command_id, str) or not isinstance(name, str) or not command_id or not name:
        return None
    order = command.get("order")
    attempt = command.get("attempt")
    return CommandRef(
        id=command_id,
        name=name,
        charger=charger,
        numbered=is_number(order) or is_number(attempt),
        order=int(order) if is_number(order) and 1 <= order <= _JS_SAFE_MAX else 0,
        attempt=int(attempt) if is_number(attempt) and 1 <= attempt <= _JS_SAFE_MAX else 0,
        socket=_socket_of(command) if not charger and name == "set_state" else "",
    )


@dataclass(frozen=True)
class Opened:
    """A verified message: `command` to run, or the result of `stored_id` is
    stored on the server."""

    issued_at_ms: int
    stored_id: str | None = None
    # As the poll carries it, with `commandId`, `order` and `attempt` on it.
    command: dict[str, Any] | None = None


def _verified_body(message: bytes, trust: DirectTrust) -> bytes:
    parts = message.split(b"\n", 3)
    if len(parts) != 4 or parts[0] != LABEL or not parts[3]:
        raise MessageRefused("bad_format")
    _, key_id, signature, body = parts
    key = trust.keys.get(key_id.decode("ascii", "replace"))
    if key is None:
        raise MessageRefused("unknown_key")
    try:
        der = base64.b64decode(signature, validate=True)
    except (binascii.Error, ValueError) as err:
        raise MessageRefused("bad_format") from err
    try:
        key.verify(der, LABEL + b"\n" + body, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError) as err:
        raise MessageRefused("bad_signature") from err
    return body


def _no_constant(name: str) -> None:
    raise ValueError(name)


def open_message(message: bytes, trust: DirectTrust, now_ms: int) -> Opened:
    """Verifies and reads one whole message, or raises `MessageRefused`."""
    if now_ms < CLOCK_SET_MS:
        raise MessageRefused("no_clock")
    if len(message) > MESSAGE_MAX:
        raise MessageRefused("too_big")
    body = _verified_body(message, trust)
    try:
        root = json.loads(body.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError) as err:
        raise MessageRefused("bad_body") from err
    if not isinstance(root, dict):
        raise MessageRefused("bad_body")
    issued, expires = root.get("issuedAtMs"), root.get("expiresAtMs")
    if not is_number(issued) or not is_number(expires):
        raise MessageRefused("bad_body")
    if root.get("boardId") != trust.device_id:
        raise MessageRefused("wrong_board")
    if root.get("stationId") != trust.station_id:
        raise MessageRefused("wrong_station")
    if issued > now_ms + CLOCK_AHEAD_MS:
        raise MessageRefused("not_yet")
    if expires < now_ms:
        raise MessageRefused("expired")
    if expires - issued > VALID_MAX_MS:
        raise MessageRefused("valid_too_long")

    if root.get("type") == "stored":
        stored_id = root.get("id")
        if not isinstance(stored_id, str) or not 0 < len(stored_id) <= ID_MAX:
            raise MessageRefused("bad_body")
        return Opened(int(issued), stored_id=stored_id)

    command = root.get("command")
    ref = describe(command)
    if root.get("type") != "command" or ref is None or len(ref.id) > ID_MAX:
        raise MessageRefused("bad_body")
    if not ref.listed:
        raise MessageRefused("not_listed")
    # `order` and `attempt` stand beside the command, where the poll has them
    # on it. The poll's answer also gets `commandId` from `id` (api_client.py).
    beside = {name: root[name] for name in ("order", "attempt") if name in root}
    return Opened(int(issued), command={**command, **beside, "commandId": ref.id})
