"""The read-only settings dump of an SMG II unit (svitgrid D-4285).

The operator's probe asks the add-on for it with an UNSIGNED
``read_inverter_settings``. No owner signed the request, so the read is held
to fixed ranges: the identity (171, 184, 626-633) and the settings spans of
the unit's protocol number (``SMG_SYNC_SPANS``). Every read goes through a
``ReadOnlyWindow``, which only sends holding-register reads (FC03) inside
those ranges and has no write method. The same dump as the app's
``readSmgSettingsDump`` in the monorepo.
"""

from __future__ import annotations

import time

from .eybond_at.identity import (
    FIRMWARE_REGISTERS,
    REG_DEVICE_TYPE,
    REG_FIRMWARE,
    REG_PROTOCOL,
)
from .eybond_at.modbus_rtu import words_to_ascii
from .eybond_at.session import TransactionFailed
from .settings_read_plan import SMG_SYNC_SPANS

# The identity words a dump reads, as ``(start, count)``.
DUMP_IDENTITY_SPANS: tuple[tuple[int, int], ...] = (
    (REG_DEVICE_TYPE, 1),
    (REG_PROTOCOL, 1),
    (REG_FIRMWARE, FIRMWARE_REGISTERS),
)

# At most one unsigned dump per inverter in this many seconds.
DUMP_MIN_INTERVAL_S = 3600

# Device types whose firmware text keeps its padding (`smgVariantFields`).
_PADDED_FIRMWARE_TYPES = (0x3501, 0x2300)


class SettingsDumpError(Exception):
    """Why a dump could not be read; ``reason`` is the code the ack carries."""

    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason if detail is None else f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class ReadOnlyWindow:
    """Passes on only reads inside ``allowed``; has no write method at all.

    A read outside the ranges raises ``PermissionError`` and sends nothing.
    """

    def __init__(self, link, allowed):
        self._link = link
        self._allowed = tuple(allowed)

    def _inside(self, address: int, count: int) -> bool:
        return count > 0 and any(
            address >= start and address + count <= start + size for start, size in self._allowed
        )

    async def read_registers(self, address: int, count: int, timeout_s: float | None = None):
        if not self._inside(address, count):
            raise PermissionError(f"read {address}+{count} is outside the dump ranges")
        return await self._link.read_registers(address, count, timeout_s=timeout_s)


async def read_settings_dump(link, *, timeout_s: float = 5.0) -> dict:
    """The identity and the settings spans of the unit on ``link``.

    Returns ``protocolNumber``, ``deviceType``, ``firmware`` (when the unit
    carries it), ``identityRegisters`` and ``blocks``: the body the cloud's
    ``sync-settings`` route takes, plus the raw identity words.
    """
    identity = ReadOnlyWindow(link, DUMP_IDENTITY_SPANS)
    try:
        protocol_words = await identity.read_registers(REG_PROTOCOL, 1, timeout_s=timeout_s)
        type_words = await identity.read_registers(REG_DEVICE_TYPE, 1, timeout_s=timeout_s)
    except (TransactionFailed, TimeoutError) as err:
        raise SettingsDumpError("identity_unreadable", str(err)) from err
    if len(protocol_words) != 1 or len(type_words) != 1:
        raise SettingsDumpError("identity_unreadable", "short reply")
    protocol = protocol_words[0]
    device_type = type_words[0]
    firmware_words = None
    try:
        words = await identity.read_registers(REG_FIRMWARE, FIRMWARE_REGISTERS, timeout_s=timeout_s)
        if len(words) == FIRMWARE_REGISTERS:
            firmware_words = list(words)
    except (TransactionFailed, TimeoutError):
        pass  # A unit may not carry the firmware text; the dump goes on.

    spans = SMG_SYNC_SPANS.get(protocol)
    if spans is None:
        raise SettingsDumpError("unknown_protocol", f"protocol {protocol}")
    settings = ReadOnlyWindow(link, [(s.start, s.count) for s in spans])
    blocks = []
    for span in spans:
        try:
            read = await settings.read_registers(span.start, span.count, timeout_s=timeout_s)
        except (TransactionFailed, TimeoutError) as err:
            if span.optional:
                continue
            raise SettingsDumpError(
                "required_block_failed", f"{span.start}+{span.count}: {err}"
            ) from err
        if len(read) != span.count or any(not 0 <= w <= 0xFFFF for w in read):
            if span.optional:
                continue
            raise SettingsDumpError("required_block_failed", f"{span.start}+{span.count} short")
        blocks.append({"startRegister": span.start, "registers": list(read)})

    dump: dict = {"protocolNumber": protocol}
    if 0 <= device_type <= 0xFFFF:
        dump["deviceType"] = device_type
        if firmware_words is not None:
            text = words_to_ascii(firmware_words)
            if text.strip() and all(" " <= c <= "~" for c in text) and len(text) <= 32:
                dump["firmware"] = text if device_type in _PADDED_FIRMWARE_TYPES else text.strip()
    dump["identityRegisters"] = {
        str(REG_DEVICE_TYPE): list(type_words),
        str(REG_PROTOCOL): list(protocol_words),
        **({str(REG_FIRMWARE): firmware_words} if firmware_words is not None else {}),
    }
    dump["blocks"] = blocks
    return dump


class DumpLimiter:
    """At most one unsigned dump per inverter per ``DUMP_MIN_INTERVAL_S``."""

    def __init__(self, now_fn=time.monotonic):
        self._now = now_fn
        self._last: dict[str, float] = {}

    def refusal(self, inverter_id: str) -> dict | None:
        last = self._last.get(inverter_id)
        if last is None:
            return None
        wait = DUMP_MIN_INTERVAL_S - (self._now() - last)
        if wait <= 0:
            return None
        return {"rejected": True, "reason": "rate_limited", "retryAfterS": int(-(-wait // 1))}

    def record(self, inverter_id: str) -> None:
        self._last[inverter_id] = self._now()

    def reset(self) -> None:
        self._last.clear()
