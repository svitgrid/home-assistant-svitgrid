"""The OCPP relay contract, the host's side (svitgrid D-3732).

Home Assistant is the OCPP 1.6J central system for the chargers on its LAN,
as the Edge board (S3) is. It keeps each charger's WebSocket open, answers the
charger's own calls itself with fixed answers, carries every frame to the
cloud, and sends the one call the cloud built for each `evse_ocpp` command.
The cloud gives the frames their meaning.

This module is a port of the board's pure C (`ocpp_host_core.c`,
`ocpp_contract.c` in `devices/edge-connector-v2/components/ocpp_host` of the
svitgrid repository). `tests/fixtures/ocpp-relay-vectors.json`, vendored by
`scripts/sync-ocpp-relay-vectors.sh`, pins every rule here, and the API and
the board read the same vectors. Spec:
`docs/superpowers/specs/2026-12-20-ocpp-relay-contract-design.md` there.

Pure: no Home Assistant and no I/O.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..signing import canonical_json_encode

COMMAND_TYPE = "evse_ocpp"
MAX_CHARGERS = 4
DEVICE_ID_MAX = 63
CHARGE_POINT_ID_MAX = 40
PASSWORD_MIN = 16
PASSWORD_MAX = 40
# The board's buffer for a decoded Basic header: id, ':', a password of up
# to 48 bytes, and the NUL it keeps (OCPP_PASSWORD_MAX in ocpp_host_core.h).
_BASIC_DECODED_MAX = CHARGE_POINT_ID_MAX + 1 + 48
UNIQUE_ID_MAX = 36
ACTION_MAX = 40
FRAME_MAX = 4096
EVENTS_MAX = 32
CLOSE_REASON_MAX = 123
COMMAND_TIMEOUT_S = 30
PORT = 8887
PATH_PREFIX = "/ocpp/"
SUBPROTOCOL = "ocpp1.6"
DEFAULT_HEARTBEAT_S = 60

MSG_CALL = 2
MSG_RESULT = 3
MSG_ERROR = 4

# The cloud-built calls the host may send. This allowlist is the security
# boundary against a compromised cloud: Reset, UpdateFirmware, UnlockConnector
# and every other action are refused.
CLOUD_ACTIONS = (
    "RemoteStartTransaction",
    "RemoteStopTransaction",
    "SetChargingProfile",
    "ClearChargingProfile",
    "ChangeConfiguration",
    "GetConfiguration",
    "TriggerMessage",
    "ChangeAvailability",
)

AUTH_OK = "ok"
AUTH_PENDING = "pending"
AUTH_UNKNOWN_ID = "unknown_id"
AUTH_MISSING_PASSWORD = "missing_password"
AUTH_BAD_PASSWORD = "bad_password"
AUTH_WRONG_ADDRESS = "wrong_address"
AUTH_NAMES = (
    AUTH_OK,
    AUTH_PENDING,
    AUTH_UNKNOWN_ID,
    AUTH_MISSING_PASSWORD,
    AUTH_BAD_PASSWORD,
    AUTH_WRONG_ADDRESS,
)

_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,40}$")
_IPV4_PART = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4_RE = re.compile(rf"^{_IPV4_PART}(?:\.{_IPV4_PART}){{3}}$")
_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$")
_B64_RE = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")


def utf8_len(text: str) -> int:
    """The length the board counts: UTF-8 bytes, not characters."""
    return len(text.encode("utf-8"))


def dumps(value: Any) -> str:
    """JSON as cJSON prints it unformatted: no spaces, UTF-8 kept as is, the
    key order as given."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def iso_utc(epoch_s: float) -> str:
    """`YYYY-MM-DDTHH:MM:SSZ`, as the board stamps events and answers."""
    t = datetime.fromtimestamp(max(int(epoch_s), 0), UTC)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# ── addresses and IDs ─────────────────────────────────────────────────


def ipv4_valid(text: Any) -> bool:
    """A dotted IPv4 address with no leading zeros."""
    return isinstance(text, str) and _IPV4_RE.match(text) is not None


def charge_point_id_valid(cp_id: Any) -> bool:
    return isinstance(cp_id, str) and _ID_RE.match(cp_id) is not None


def charger_id_from_path(path: str) -> str | None:
    """The charge point ID from `/ocpp/<id>`, or None for any other path."""
    if not isinstance(path, str) or not path.startswith(PATH_PREFIX):
        return None
    cp_id = path[len(PATH_PREFIX) :]
    return cp_id if charge_point_id_valid(cp_id) else None


def _device_id_valid(dev_id: Any) -> bool:
    return isinstance(dev_id, str) and 1 <= len(dev_id) <= DEVICE_ID_MAX


def _password_valid(pw: str) -> bool:
    return PASSWORD_MIN <= len(pw) <= PASSWORD_MAX and all(0x21 <= ord(c) <= 0x7E for c in pw)


# ── ocppChargers ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class ChargerEntry:
    """One entry of `ocppChargers`. `password` is "" for a charger with no
    password field; `pinned_ip` is "" while the owner has not confirmed one."""

    device_id: str
    charge_point_id: str
    password: str
    pinned_ip: str

    @property
    def confirmed(self) -> bool:
        return bool(self.password or self.pinned_ip)


def config_entry_parse(entry: Any) -> ChargerEntry | None:
    """One `ocppChargers` entry, or None when it breaks a rule. Both
    `password` and `pinnedIp` must be present; null is their "none". A key the
    host does not know is ignored, so a newer cloud can add one (R-2)."""
    if not isinstance(entry, dict):
        return None
    dev_id = entry.get("id")
    cp_id = entry.get("chargePointId")
    if not _device_id_valid(dev_id) or not charge_point_id_valid(cp_id):
        return None
    if "password" not in entry or "pinnedIp" not in entry:
        return None
    pw = entry["password"]
    ip = entry["pinnedIp"]
    if not (pw is None or (isinstance(pw, str) and _password_valid(pw))):
        return None
    if not (ip is None or ipv4_valid(ip)):
        return None
    return ChargerEntry(dev_id, cp_id, pw or "", ip or "")


def config_parse(entries: Any) -> list[ChargerEntry]:
    """The chargers the host serves: valid entries only, a repeated
    `chargePointId` skipped, the first MAX_CHARGERS kept. Empty for a missing
    or non-list value, which erases the list and refuses every charger."""
    if not isinstance(entries, list):
        return []
    out: list[ChargerEntry] = []
    for raw in entries:
        if len(out) == MAX_CHARGERS:
            break
        parsed = config_entry_parse(raw)
        if parsed is None or any(c.charge_point_id == parsed.charge_point_id for c in out):
            continue
        out.append(parsed)
    return out


# ── security profile 1 ───────────────────────────────────────────────


def _basic_auth_matches(header: str, entry: ChargerEntry) -> bool:
    scheme = "Basic "
    if not header.startswith(scheme):
        return False
    b64 = header[len(scheme) :]
    if not b64 or len(b64) % 4 != 0 or _B64_RE.match(b64) is None:
        return False
    try:
        decoded = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(decoded) >= _BASIC_DECODED_MAX or b"\x00" in decoded:
        return False
    user, sep, password = decoded.partition(b":")
    if not sep or user != entry.charge_point_id.encode("utf-8"):
        return False
    return hmac.compare_digest(password, entry.password.encode("utf-8"))


def auth_check(
    chargers: list[ChargerEntry],
    charge_point_id: str,
    authorization: str | None,
    peer_ip: str,
) -> tuple[str, int | None]:
    """`(auth name, index in chargers)` for a connecting charger.

    A charger with a password sends `Basic base64(<id>:<password>)` whose user
    name is its own ID. A charger without one is matched by the address the
    owner confirmed; a header it sends anyway is ignored."""
    for i, c in enumerate(chargers):
        if c.charge_point_id != charge_point_id:
            continue
        if c.password:
            if not authorization:
                return AUTH_MISSING_PASSWORD, i
            return (AUTH_OK if _basic_auth_matches(authorization, c) else AUTH_BAD_PASSWORD), i
        if not c.pinned_ip:
            return AUTH_PENDING, i
        return (AUTH_OK if c.pinned_ip == peer_ip else AUTH_WRONG_ADDRESS), i
    return AUTH_UNKNOWN_ID, None


def auth_accepts(auth: str) -> bool:
    return auth in (AUTH_OK, AUTH_PENDING)


# ── frames ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FrameInfo:
    type: int
    unique_id: str
    action: str  # CALL only; "" otherwise


def frame_parse(frame: str) -> tuple[FrameInfo, list] | None:
    """The envelope of an OCPP-J frame: `[2,id,action,payload]`,
    `[3,id,payload]` or `[4,id,code,description,details]`. None for anything
    else, including a frame longer than FRAME_MAX bytes."""
    if not isinstance(frame, str) or not frame or utf8_len(frame) > FRAME_MAX:
        return None
    try:
        msg = json.loads(frame)
    except (ValueError, RecursionError):
        return None
    if not isinstance(msg, list) or not msg:
        return None
    t = msg[0]
    if isinstance(t, bool) or not isinstance(t, (int, float)) or t != int(t):
        return None
    t = int(t)
    uid = msg[1] if len(msg) > 1 else None
    if not isinstance(uid, str) or not uid or len(uid.encode("utf-8")) > UNIQUE_ID_MAX:
        return None
    action = ""
    if t == MSG_CALL:
        if len(msg) != 4 or not isinstance(msg[2], str) or not msg[2]:
            return None
        if len(msg[2].encode("utf-8")) > ACTION_MAX or not isinstance(msg[3], dict):
            return None
        action = msg[2]
    elif t == MSG_RESULT:
        if len(msg) != 3 or not isinstance(msg[2], dict):
            return None
    elif t == MSG_ERROR:
        if (
            len(msg) != 5
            or not isinstance(msg[2], str)
            or not isinstance(msg[3], str)
            or not isinstance(msg[4], dict)
        ):
            return None
    else:
        return None
    return FrameInfo(t, uid, action), msg


@dataclass
class Session:
    """What the host keeps for one charger while it runs."""

    last_tx_id: int = 0
    heartbeat_s: int = 0


_INT32_MAX = 2**31 - 1


def _next_tx_id(session: Session, now_epoch_s: int) -> int:
    # Seeded from the clock so an ID after a restart does not repeat one
    # handed out before it; then counted up.
    nxt = session.last_tx_id + 1
    if nxt < now_epoch_s < _INT32_MAX:
        nxt = now_epoch_s
    if nxt <= 0 or nxt >= _INT32_MAX:
        nxt = 1
    session.last_tx_id = nxt
    return nxt


def _fixed_payload(session: Session, action: str, now_epoch_s: int) -> dict | None:
    now = iso_utc(now_epoch_s)
    if action == "BootNotification":
        return {
            "status": "Accepted",
            "currentTime": now,
            "interval": session.heartbeat_s or DEFAULT_HEARTBEAT_S,
        }
    if action == "Heartbeat":
        return {"currentTime": now}
    if action == "StartTransaction":
        return {
            "idTagInfo": {"status": "Accepted"},
            "transactionId": _next_tx_id(session, now_epoch_s),
        }
    if action in ("StopTransaction", "Authorize"):
        return {"idTagInfo": {"status": "Accepted"}}
    if action in (
        "StatusNotification",
        "MeterValues",
        "FirmwareStatusNotification",
        "DiagnosticsStatusNotification",
    ):
        # An empty result: the cloud reads these from the relayed frame.
        return {}
    return None


def answer_charger_call(session: Session, frame: str, now_epoch_s: int) -> str | None:
    """The host's own answer to a CALL from the charger: a CALLRESULT, or a
    CALLERROR `NotImplemented` for an action it does not answer. None when
    the frame is not a valid CALL (a CALLRESULT or CALLERROR answers one of
    the cloud's calls; the host relays it and sends nothing)."""
    parsed = frame_parse(frame)
    if parsed is None or parsed[0].type != MSG_CALL:
        return None
    info = parsed[0]
    payload = _fixed_payload(session, info.action, int(now_epoch_s))
    if payload is None:
        return dumps([MSG_ERROR, info.unique_id, "NotImplemented", "", {}])
    return dumps([MSG_RESULT, info.unique_id, payload])


def cloud_action_allowed(action: Any) -> bool:
    return isinstance(action, str) and action in CLOUD_ACTIONS


# ── evse_ocpp commands ───────────────────────────────────────────────


@dataclass(frozen=True)
class OcppCommand:
    command_id: str
    charger_id: str
    charge_point_id: str
    action: str
    payload: dict


def build_call_frame(unique_id: str, action: str, payload: Any) -> str | None:
    """`[2,"<unique_id>","<action>",<payload>]`, or None when it is longer
    than FRAME_MAX bytes or an argument is bad. The payload keeps the key
    order it arrived with."""
    if not isinstance(payload, dict) or not unique_id or not action:
        return None
    if len(unique_id) > UNIQUE_ID_MAX:
        return None
    text = dumps([MSG_CALL, unique_id, action, payload])
    return None if utf8_len(text) > FRAME_MAX else text


def command_parse(cmd: Any) -> tuple[OcppCommand | None, str | None]:
    """`(command, None)` when an `evse_ocpp` command may be sent, else
    `(None, error)`: `bad_command` for a broken rule (including a call that
    would not fit in FRAME_MAX with the longest message ID) or
    `action_not_allowed`. Does not check the charger list or the signature."""
    bad = (None, "bad_command")
    if not isinstance(cmd, dict):
        return bad
    charger_id = cmd.get("chargerId")
    ocpp = cmd.get("ocpp")
    if not _device_id_valid(charger_id) or not isinstance(ocpp, dict):
        return bad
    cp_id = ocpp.get("chargePointId")
    action = ocpp.get("action")
    payload = ocpp.get("payload")
    if not charge_point_id_valid(cp_id):
        return bad
    if not isinstance(action, str) or not action or len(action.encode("utf-8")) > ACTION_MAX:
        return bad
    if not isinstance(payload, dict):
        return bad
    if not cloud_action_allowed(action):
        return None, "action_not_allowed"
    if build_call_frame("x" * UNIQUE_ID_MAX, action, payload) is None:
        return bad
    command_id = cmd.get("commandId")
    return (
        OcppCommand(
            command_id if isinstance(command_id, str) else "",
            charger_id,
            cp_id,
            action,
            payload,
        ),
        None,
    )


def signed_payload(cmd: Any) -> dict | None:
    """What the owner signs: `{"chargerId", "ocpp": {"chargePointId",
    "action", "payload"}}`, copied from the command as it arrived. None when
    the command lacks those fields."""
    if not isinstance(cmd, dict):
        return None
    charger_id = cmd.get("chargerId")
    ocpp = cmd.get("ocpp")
    if not isinstance(charger_id, str) or not isinstance(ocpp, dict):
        return None
    if not all(k in ocpp for k in ("chargePointId", "action", "payload")):
        return None
    return {
        "chargerId": charger_id,
        "ocpp": {
            "chargePointId": ocpp["chargePointId"],
            "action": ocpp["action"],
            "payload": ocpp["payload"],
        },
    }


def signed_payload_canonical(cmd: Any) -> str | None:
    p = signed_payload(cmd)
    return canonical_json_encode(p) if p is not None else None


# ── relay events ─────────────────────────────────────────────────────


def _at_valid(at: Any) -> bool:
    return isinstance(at, str) and _AT_RE.match(at) is not None


def event_connect(at: str, charge_point_id: str, peer_ip: str, auth: str) -> dict | None:
    if not _at_valid(at) or not charge_point_id_valid(charge_point_id):
        return None
    if auth not in AUTH_NAMES or not ipv4_valid(peer_ip):
        return None
    return {
        "kind": "connect",
        "at": at,
        "chargePointId": charge_point_id,
        "peerIp": peer_ip,
        "auth": auth,
    }


def event_frame(at: str, charge_point_id: str, from_charger: bool, frame: str) -> dict | None:
    if not _at_valid(at) or not charge_point_id_valid(charge_point_id):
        return None
    if not isinstance(frame, str) or not frame or "\x00" in frame or utf8_len(frame) > FRAME_MAX:
        return None
    return {
        "kind": "frame",
        "at": at,
        "chargePointId": charge_point_id,
        "dir": "in" if from_charger else "out",
        "frame": frame,
    }


def event_close(
    at: str, charge_point_id: str, code: int, reason: str | None, by_board: bool
) -> dict | None:
    if not _at_valid(at) or not charge_point_id_valid(charge_point_id):
        return None
    if isinstance(code, bool) or not isinstance(code, int) or not 1000 <= code <= 4999:
        return None
    if reason is not None and utf8_len(reason) > CLOSE_REASON_MAX:
        return None
    e: dict[str, Any] = {"kind": "close", "at": at, "chargePointId": charge_point_id, "code": code}
    if reason is not None:
        e["reason"] = reason
    e["by"] = "board" if by_board else "charger"
    return e


def event_dropped(at: str, count: int) -> dict | None:
    if not _at_valid(at) or not isinstance(count, int) or count <= 0:
        return None
    return {"kind": "dropped", "at": at, "count": count}


def upload_body(events: list[dict]) -> dict | None:
    """The body of `POST /api/v3/executors/ocpp-relay`, or None for an empty
    or oversized batch."""
    if not isinstance(events, list) or not 1 <= len(events) <= EVENTS_MAX:
        return None
    return {"events": events}


# ── acks ─────────────────────────────────────────────────────────────


def ack_answered(frame: str) -> dict | None:
    """The ack when the charger answered; None for an empty or too long frame."""
    if not isinstance(frame, str) or not frame or "\x00" in frame or utf8_len(frame) > FRAME_MAX:
        return None
    return {"status": "ok", "responseFrame": frame}


def ack_failed(error: str) -> dict | None:
    """The ack when the host did not deliver; None for an empty error."""
    if not isinstance(error, str) or not error:
        return None
    return {"status": "failed", "error": error}
