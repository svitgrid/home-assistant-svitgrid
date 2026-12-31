"""The protocol of an Anern SPI behind its Wi-Fi stick, read only.

Pure functions and one buffer. No sockets, no clock, no Home Assistant imports.
The phone's `protocol/spi/framing.dart` and `decode.dart` are the reference in
svitgrid's `packages/inverter_protocol` (svitgrid D-3743), and both are tested
against `spi_frames.json`.

The inverter takes an ASCII command, `01` and CR. The command goes inside the
stick's 8-byte header (`pi30_line.py`) with a device code of its own. The solar
controller is a second device on the same line. It takes a bare frame of 21
bytes, and answers with one that starts with `AABB`, both without the header.

**An `AABB` reply can read as a header.** Its bytes 4 and 5 are the solar
voltage and its byte 7 is the low byte of the power in tens of watts, so at 40 W
it reads as function 4, with the voltage as the length. `SpiLine` looks for a
solar reply first, and no request of it has the number 0xAABB.

There is no request to write: nobody has recorded one. The unit measures no
grid power and no load in watts. A value that isn't measured is None, never 0.
"""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from .pi30_line import (
    FC_FORWARD,
    FC_HEARTBEAT,
    HEADER_LEN,
    BinaryFrame,
    BinaryFramingError,
    build_binary,
    take_binary_frame,
)

# The catalogue id of the SPI-4000 to SPI-12000.
SPI_MODEL = "anern_spi"
# A solar reply starts with it, so no request may have it as its number.
SOLAR_TID = 0xAABB

_DEVICE_CODE = 0x02FF
_STICK_ADDRESS = 0xFF
_CR = 0x0D
_NAK = b"NAK\r"
_SOLAR_START = b"\xaa\xbb\x02"
_SOLAR_READINGS, _SOLAR_SETTINGS = 0x00, 0x02
_SOLAR_REQUEST = b"\x5a\xa5\x02" + bytes(17) + b"\x02"


class SpiProtocolError(Exception):
    """A reply that is broken, refused or not what was asked.

    `code` is one of `checksum`, `length`, `nak`, `shape`, `unstable`.
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class SpiQuery(Enum):
    """What can be asked: the command, the length of the whole reply, the bytes
    of its checksum, and whether it starts with `01`, which is no part of it."""

    MD = ("MD", 24, 0, False)  # the firmware, which names the platform
    F = ("F", 22, 0, False)  # the ratings
    MP = ("MP", 38, 0, True)  # the settings, only read
    Q1 = ("Q1", 51, 2, True)  # the live status
    RH = ("RH", 30, 1, True)  # more flags: one vouches for the current in RB
    RB = ("RB", 40, 1, True)  # the battery, as its BMS tells it
    SOLAR = ("", 21, 1, False)  # the solar controller

    def __init__(self, command: str, reply_len: int, sum_len: int, starts_with_01: bool) -> None:
        self.command = command
        self.reply_len = reply_len
        self.sum_len = sum_len
        self.starts_with_01 = starts_with_01


def _begins(data: bytes, start: bytes) -> bool:
    """Whether `data` can still become `start`, or already has."""
    return data[: len(start)] == start[: len(data)]


class SpiLine:
    """The bytes of one connection to the stick of an SPI: one request at a
    time, and the reply that belongs to it.

    `on_other` gets every frame with a header that isn't the reply waited for: a
    heartbeat of the stick, or a late reply.
    """

    def __init__(self, on_other: Callable[[BinaryFrame], None] = lambda _frame: None) -> None:
        self._on_other = on_other
        self._buf = b""
        self._waiting: SpiQuery | None = None
        self._tid = 0

    def ask(self, query: SpiQuery, tid: int) -> bytes:
        """The bytes to send. The reply repeats `tid`; a solar one has none."""
        if self._waiting is not None:
            raise RuntimeError(f"{self._waiting.name} still waits for its reply")
        if tid == SOLAR_TID:
            raise ValueError("a solar reply starts with this number")
        self._waiting, self._tid = query, tid
        if query is SpiQuery.SOLAR:
            return _SOLAR_REQUEST
        payload = query.command.encode("ascii") + bytes([0x01, _CR])
        return build_binary(tid, _DEVICE_CODE, FC_FORWARD, payload)

    def cancel(self) -> None:
        """Give up on the request. Bytes that came so far are dropped."""
        self._waiting = None
        self._buf = b""

    def add(self, data: bytes) -> bytes | None:
        """The body of the reply once it is complete, or None while it isn't.

        Skips a late reply to an earlier request. Raises `SpiProtocolError` for a
        reply that can't be used, and the request is then over. With no request
        it returns None, and raises for bytes that are no frame.
        """
        self._buf += data
        try:
            body = self._take(self._waiting)
        except SpiProtocolError:
            self.cancel()
            raise
        if body is not None:
            self._waiting = None
            # What came behind the reply answers nothing that was asked.
            try:
                self._take(None)
            except SpiProtocolError:
                self.cancel()
        return body

    def _take(self, query: SpiQuery | None) -> bytes | None:
        while self._buf:
            # Before the header, always: see the note on this file.
            if _begins(self._buf, _SOLAR_START):
                if len(self._buf) < SpiQuery.SOLAR.reply_len:
                    return None
                frame = self._cut(SpiQuery.SOLAR.reply_len)
                if sum(frame[2:20]) & 0xFF != frame[20]:
                    raise SpiProtocolError("checksum", "solar")
                if frame[3] not in (_SOLAR_READINGS, _SOLAR_SETTINGS):
                    raise SpiProtocolError("shape", "an unknown solar frame")
                if query is SpiQuery.SOLAR and frame[3] == _SOLAR_READINGS:
                    return frame
                continue
            # A refusal without a header was recorded for the solar request only.
            if _begins(self._buf, _NAK):
                if len(self._buf) < len(_NAK):
                    return None
                self._cut(len(_NAK))
                self._buf = self._buf.removeprefix(b"\n")
                if query is SpiQuery.SOLAR:
                    raise SpiProtocolError("nak", "solar")
                continue
            header = self._buf[:HEADER_LEN]
            try:
                frame, self._buf = take_binary_frame(self._buf)
            except BinaryFramingError as err:
                raise SpiProtocolError("shape", str(err)) from err
            if frame is None:
                return None
            if (
                query in (None, SpiQuery.SOLAR)
                or frame.tid != self._tid
                or frame.function == FC_HEARTBEAT
            ):
                self._on_other(frame)
                continue
            _tid, devcode, _length, address, function = struct.unpack(">HHHBB", header)
            if (devcode, address, function) != (_DEVICE_CODE, _STICK_ADDRESS, FC_FORWARD):
                raise SpiProtocolError("shape", "the header of another device")
            return _open(query, frame.payload)
        return None

    def _cut(self, length: int) -> bytes:
        out, self._buf = self._buf[:length], self._buf[length:]
        return out


def _open(query: SpiQuery, reply: bytes) -> bytes:
    """The body of a reply inside the header: without `01`, checksum and CR."""
    if len(reply) <= 5 and _begins(reply, _NAK):
        raise SpiProtocolError("nak", query.command)
    if len(reply) != query.reply_len:
        raise SpiProtocolError("length", f"{query.command}: {len(reply)} bytes")
    if reply[-1] != _CR or (query.starts_with_01 and reply[0] != 0x01):
        raise SpiProtocolError("shape", query.command)
    end = len(reply) - 1 - query.sum_len
    body = reply[int(query.starts_with_01) : end]
    told = int.from_bytes(reply[end:-1], "big")
    if query.sum_len and told != sum(body) % 256**query.sum_len:
        raise SpiProtocolError("checksum", query.command)
    return body


# ── what the replies say ──────────────────────────────────────────────────

_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)")


def _u16(body: bytes, at: int) -> int:
    return int.from_bytes(body[at : at + 2], "big")


def _number(body: bytes, at: int, length: int, what: str) -> float:
    text = body[at : at + length].decode("latin-1").strip()
    if not _NUMBER.fullmatch(text):
        raise SpiProtocolError("shape", f"{what} is not a number")
    return float(text)


def _rounded(value: float) -> int:
    """Half away from zero, as the phone rounds."""
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


@dataclass(frozen=True)
class SpiStatus:
    """Q1: the live status."""

    input_volts: float
    output_volts: float
    # A whole percent of the rated power, or None: on battery the unit says 0
    # at 600 to 750 W, so 0 is no measurement there.
    load_percent: int | None
    # Of the output, or of the mains: the vendor's field file says both.
    hertz: float
    # Of one 12 V block. The pack has `SpiIdentity.blocks` of them.
    block_volts: float
    temperature: float
    inverter_on: bool
    fault: bool
    mains_present: bool
    mains_connected: bool
    battery_low: bool
    has_solar: bool
    error_code: int


def decode_q1(body: bytes) -> SpiStatus:
    flags = body[37:44]
    if set(flags) - set(b"01"):
        raise SpiProtocolError("shape", "Q1 flags")
    on = [f == ord("1") for f in flags]
    connected = not on[3]
    load = _rounded(_number(body, 18, 3, "the load"))
    return SpiStatus(
        input_volts=_number(body, 0, 5, "the input voltage"),
        output_volts=_number(body, 12, 5, "the output voltage"),
        load_percent=None if load == 0 and not connected else load,
        hertz=_number(body, 22, 4, "the frequency"),
        block_volts=_number(body, 27, 4, "the battery voltage"),
        temperature=_number(body, 32, 4, "the temperature"),
        inverter_on=on[0],
        fault=on[1],
        mains_present=not on[2],
        mains_connected=connected,
        battery_low=on[4],
        has_solar=on[5],
        error_code=body[44],
    )


def decode_rh(body: bytes) -> bool:
    """Whether the current in RB can be trusted. Its scale is known only then."""
    return body[8] == 1


# The API and the app take no battery temperature above this.
_MAX_BATTERY_C = 100


@dataclass(frozen=True)
class SpiBattery:
    """RB: the battery, as its BMS tells it."""

    volts: float
    soc: int
    # Positive while the battery charges. None when RH doesn't vouch for it.
    amps: float | None
    # None above 100 °C. The vendor's field file gives the value as unsigned, so
    # nobody knows what the inverter sends below 0 °C.
    cell_temperature: float | None

    @property
    def watts(self) -> int | None:
        return None if self.amps is None else _rounded(self.amps * self.volts)


def decode_rb(body: bytes, *, current_trusted: bool) -> SpiBattery | None:
    """None when the inverter has lost its BMS: it then sends 0 V and 0%."""
    volts, soc = _u16(body, 0), body[2]
    if volts == 0 and soc == 0:
        return None
    if soc > 100:
        raise SpiProtocolError("shape", f"a charge of {soc}%")
    celsius = _u16(body, 7) / 10
    return SpiBattery(
        volts=volts / 10,
        soc=soc,
        amps=(_u16(body, 3) - _u16(body, 5)) / 10 if current_trusted else None,
        cell_temperature=celsius if celsius <= _MAX_BATTERY_C else None,
    )


@dataclass(frozen=True)
class SpiSolar:
    """The solar controller."""

    volts: float
    watts: int
    # The whole pack, unlike `SpiStatus.block_volts`.
    battery_volts: float
    temperature: float
    # 1 tracks the sun, 2 is night, 3 holds the voltage.
    mode: int
    today_kwh: float
    total_kwh: float
    fault: int


def decode_solar(frame: bytes) -> SpiSolar:
    return SpiSolar(
        volts=_u16(frame, 4) / 10,
        watts=_u16(frame, 6) * 10,
        battery_volts=_u16(frame, 8) / 10,
        temperature=_u16(frame, 10) / 10,
        mode=frame[14],
        today_kwh=_u16(frame, 15) / 10,
        total_kwh=_u16(frame, 17) / 10,
        fault=frame[19],
    )


@dataclass(frozen=True)
class SpiIdentity:
    """A unit of 4 to 12 kW that named itself. It never tells a serial number
    or the brand: another brand sells the same unit."""

    firmware: str
    rated_volts: float
    rated_amps: int
    # The nominal voltage of the pack, and how many 12 V blocks it has.
    battery_volts: float
    blocks: int

    @property
    def rated_volt_amps(self) -> int:
        return _rounded(self.rated_volts * self.rated_amps)


_FIRMWARE = re.compile(r"S2-8127-[0-9]{6}-V[0-9A-Z.]+")
_RATINGS = re.compile(r"#([0-9]{3}\.[0-9]) ([0-9]{3}) ([0-9]{2}\.[0-9]{2}) ([0-9]{2}\.[0-9])")


def identify(md: bytes, f: bytes, mp: bytes, mp_again: bytes) -> SpiIdentity | None:
    """The unit that these replies come from, or None for any other one.

    The firmware names the platform, and the number of blocks in MP must fit the
    battery voltage in F. MP has no checksum, so it is read twice. Raises
    `unstable` when the two differ.
    """
    if mp != mp_again:
        raise SpiProtocolError("unstable", "MP")
    firmware = md.decode("latin-1").replace("\0", "").strip()
    ratings = _RATINGS.fullmatch(f.decode("latin-1").strip())
    if not _FIRMWARE.fullmatch(firmware) or ratings is None:
        return None
    volts, amps, battery, _hertz = ratings.groups()
    blocks = mp[35]
    if blocks == 0 or float(battery) != blocks * 12:
        return None
    return SpiIdentity(firmware, float(volts), int(amps), float(battery), blocks)


__all__ = [
    "SOLAR_TID",
    "SPI_MODEL",
    "SpiBattery",
    "SpiIdentity",
    "SpiLine",
    "SpiProtocolError",
    "SpiQuery",
    "SpiSolar",
    "SpiStatus",
    "decode_q1",
    "decode_rb",
    "decode_rh",
    "decode_solar",
    "identify",
]
