"""PI30 behind a Wi-Fi stick: its text framing and the stick's two framings.

Pure functions. No sockets, no clock, no Home Assistant imports. The phone's
`pi30_line.dart`, `framing.dart` and `eybond_frame.dart` are the reference in
svitgrid's `packages/inverter_protocol` (svitgrid D-3743).

A stick speaks one of two framings, and each connection finds out which:

* **AT text** and bare bytes, as the Anenji stick does. PI30 goes out bare and
  its reply ends at the first CR. Nobody has seen PI30 on it yet.
* **The 8-byte EyBond header**, big-endian: transaction id, device code, the
  length minus 6, device address, function. PI30 travels on function 4, and
  the heartbeat, function 1, carries the stick's PN.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import Enum, auto

_CR = 0x0D
_RESERVED = (0x28, 0x0D, 0x0A)

HEADER_LEN = 8
MAX_FRAME = 512
FC_HEARTBEAT = 0x01
FC_FORWARD = 0x04
# What every public PI30 forward carries.
_FORWARD_DEVCODE = 0x0994
# Unverified: no host heartbeat is published, so this is the phone's.
_HEARTBEAT_DEVCODE = 0x0001
_DEVADDR = 0xFF


class CollectorFraming(Enum):
    """How one connection frames its bytes. Never stored: a stick is replaced."""

    AT = "at"
    BINARY = "binary"


class Pi30ProtocolError(Exception):
    """A PI30 reply is damaged. It says nothing about what the inverter did."""


class Pi30NakError(Pi30ProtocolError):
    """A NAK with a good checksum. The only reply that means "refused"."""


class BinaryFramingError(Exception):
    """The header cannot be one. There is no checksum, so this is a desync."""


# ── PI30 text ─────────────────────────────────────────────────────────────


def crc_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc


def _checksum(data: bytes) -> bytes:
    """A checksum byte is never `(`, CR or LF: the device would take it for one."""
    return bytes(b + 1 if b in _RESERVED else b for b in crc_xmodem(data).to_bytes(2, "big"))


def frame_request(command: str) -> bytes:
    if not command or not command.isascii() or not command.isprintable():
        raise ValueError(f"not a PI30 command: {command!r}")
    payload = command.encode("ascii")
    return payload + _checksum(payload) + bytes([_CR])


def parse_response(raw: bytes) -> str:
    """The text of one reply, without its bracket, checksum and CR."""
    body = raw.removesuffix(bytes([_CR]))
    if len(body) < 4 or body[0] != 0x28:
        raise Pi30ProtocolError(f"not a PI30 reply: {raw[:24].hex() or 'empty'}")
    if body[-2:] != _checksum(body[:-2]):
        raise Pi30ProtocolError(f"wrong checksum in a PI30 reply: {raw[:24].hex()}")
    text = body[1:-2].decode("latin-1").strip()
    if text.startswith("NAK"):
        raise Pi30NakError("the inverter answered NAK")
    return text


def printable(text: str, limit: int = 32) -> str | None:
    """`text` trimmed, or None when it is empty, too long or not plain ASCII."""
    text = text.strip()
    if not text or len(text) > limit or not text.isascii() or not text.isprintable():
        return None
    return text


def is_zero_qid(reply: str | None) -> bool:
    """Whether a `QID` is only zeros, as of an inverter that is still starting.
    It names no inverter."""
    return bool(reply) and not reply.strip().strip("0")


def qid_of(reply: str | None) -> str | None:
    """The number of the inverter, or None when the reply names none."""
    return None if is_zero_qid(reply) else printable(reply or "")


# ── the binary header ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class BinaryFrame:
    tid: int
    function: int
    payload: bytes


def build_binary(tid: int, devcode: int, function: int, payload: bytes) -> bytes:
    if HEADER_LEN + len(payload) > MAX_FRAME:
        raise ValueError(f"payload too large: {len(payload)} bytes")
    return struct.pack(">HHHBB", tid, devcode, len(payload) + 2, _DEVADDR, function) + payload


def build_forward(tid: int, payload: bytes) -> bytes:
    """Bytes for the inverter: a framed PI30 command, or a Modbus RTU frame."""
    return build_binary(tid, _FORWARD_DEVCODE, FC_FORWARD, payload)


def build_heartbeat(tid: int) -> bytes:
    return build_binary(tid, _HEARTBEAT_DEVCODE, FC_HEARTBEAT, b"")


def take_binary_frame(buf: bytes) -> tuple[BinaryFrame | None, bytes]:
    """One frame off the front of `buf`, or None and `buf` while it is short."""
    if len(buf) < HEADER_LEN:
        return None, buf
    tid, _devcode, length, _devaddr, function = struct.unpack(">HHHBB", buf[:HEADER_LEN])
    if not 2 <= length <= MAX_FRAME - 6:
        raise BinaryFramingError(f"implausible length {length}: {buf[:24].hex()}")
    end = length + 6
    if len(buf) < end:
        return None, buf
    return BinaryFrame(tid, function, buf[HEADER_LEN:end]), buf[end:]


class Heartbeat(Enum):
    YES = auto()
    NO = auto()
    NEED_MORE = auto()


def heartbeat_verdict(buf: bytes, slave_id: int = 1) -> Heartbeat:
    """Whether bytes that are no AT line and no Modbus frame start a heartbeat."""
    # A damaged answer to our first read is never waited on.
    if len(buf) >= 3 and buf[0] == slave_id and (buf[1] == 0x83 or buf[1:3] == b"\x03\x02"):
        return Heartbeat.NO
    if len(buf) < HEADER_LEN:
        return Heartbeat.NEED_MORE
    length = int.from_bytes(buf[4:6], "big")
    known = buf[7] == FC_HEARTBEAT and 2 <= length <= MAX_FRAME - 6
    return Heartbeat.YES if known else Heartbeat.NO


__all__ = [
    "BinaryFrame",
    "BinaryFramingError",
    "CollectorFraming",
    "FC_FORWARD",
    "FC_HEARTBEAT",
    "Heartbeat",
    "Pi30NakError",
    "Pi30ProtocolError",
    "build_binary",
    "build_forward",
    "build_heartbeat",
    "crc_xmodem",
    "frame_request",
    "heartbeat_verdict",
    "parse_response",
    "printable",
    "take_binary_frame",
]
