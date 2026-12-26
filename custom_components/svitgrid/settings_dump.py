"""The operator probe's read-only commands on an SMG II unit (svitgrid D-4285).

Svitgrid's operator probe sends ``read_inverter_settings``,
``scan_registers`` and ``register_dump`` UNSIGNED. No owner signed them, so
every read goes through a ``ReadOnlyWindow``: it sends holding-register reads
(FC03) through the collector session and has no write method at all. The
answers have the ED-1 board's shape (``eybond_register_scan.c`` in the
monorepo), so the probe reads a board, a phone and this add-on the same way.
"""

from __future__ import annotations

import time
from collections import deque

from .eybond_at.register_map import MAX_BLOCK_REGISTERS, PLATFORMS
from .eybond_at.session import TransactionFailed, TransactionRefused

# The most registers one ``scan_registers`` reads, as on the board.
PROBE_SCAN_MAX_COUNT = 50

# At most this many unsigned probes per inverter in any hour.
PROBES_PER_HOUR = 12
_HOUR_S = 3600

# ``error`` of a register the unit refused, and of one it never answered
# (RTU_SCAN_ERR_EXCEPTION and RTU_SCAN_ERR_NO_RESPONSE on the board).
_ERR_EXCEPTION = -3
_ERR_NO_RESPONSE = -1

# Every holding register; a probe command picks its own range inside it.
ALL_REGISTERS: tuple[tuple[int, int], ...] = ((0, 0x10000),)


class ReadOnlyWindow:
    """Passes on only reads inside ``allowed``; has no write method at all.

    A read outside the ranges raises ``PermissionError`` and sends nothing.
    ``identity`` shows the session's handshake, which the settings read uses
    to name the unit.
    """

    def __init__(self, link, allowed):
        self._link = link
        self._allowed = tuple(allowed)

    @property
    def identity(self):
        return getattr(self._link, "identity", None)

    def _inside(self, address: int, count: int) -> bool:
        return count > 0 and any(
            address >= start and address + count <= start + size for start, size in self._allowed
        )

    async def read_registers(self, address: int, count: int, timeout_s: float | None = None):
        if not self._inside(address, count):
            raise PermissionError(f"read {address}+{count} is outside the probe ranges")
        if timeout_s is None:
            return await self._link.read_registers(address, count)
        return await self._link.read_registers(address, count, timeout_s=timeout_s)


def _detail(err: BaseException) -> str:
    return str(err) or type(err).__name__


async def scan_collector_registers(
    link, start: int, count: int, function_code: int | None, *, timeout_s: float
) -> dict:
    """``scan_registers`` through the collector, answered as the board does.

    Reads holding registers from ``start``, ``count`` clamped to 1..50, in
    chunks of ``MAX_BLOCK_REGISTERS``. A refused chunk is read again one
    register at a time (``batchException``). Any other failure ends the
    scan: the rest is ``no_response`` and ``error`` says why. Function code 4
    is refused: the collector reads the holding bank only.
    """
    n = max(1, min(count, PROBE_SCAN_MAX_COUNT))
    registers: list[dict] = []
    result: dict = {
        "startRegister": start,
        "count": n,
        "functionCode": 3,
        "transport": "eybond_at",
        "registers": registers,
    }
    if function_code == 4:
        result["error"] = "the collector reads holding registers only (FC03); nothing read"
        return result
    if start < 0 or start + n > 0x10000:
        result["error"] = "the range is empty or runs past register 65535; nothing read"
        return result

    def value(reg: int, word: int) -> None:
        registers.append({"reg": reg, "value": word})

    def error(reg: int, refused: bool) -> None:
        registers.append(
            {
                "reg": reg,
                "error": _ERR_EXCEPTION if refused else _ERR_NO_RESPONSE,
                "errorKind": "exception" if refused else "no_response",
            }
        )

    at = 0
    while at < n:
        chunk = min(n - at, MAX_BLOCK_REGISTERS)
        failure: BaseException | None = None
        try:
            words = await link.read_registers(start + at, chunk, timeout_s=timeout_s)
            if len(words) != chunk:
                raise TransactionFailed(f"answered {len(words)} of {chunk} registers")
            for i, word in enumerate(words):
                value(start + at + i, word)
            at += chunk
            continue
        except TransactionRefused:
            # One undefined address refuses the whole chunk.
            if chunk > 1:
                result["batchException"] = True
            end = at + chunk
            while at < end:
                reg = start + at
                if chunk == 1:
                    error(reg, True)
                    at += 1
                    continue
                try:
                    one = await link.read_registers(reg, 1, timeout_s=timeout_s)
                    if len(one) != 1:
                        raise TransactionFailed("answered no register")
                    value(reg, one[0])
                except TransactionRefused:
                    error(reg, True)
                except (TransactionFailed, TimeoutError) as err:
                    failure = err
                    break
                at += 1
            if failure is None:
                continue
        except (TransactionFailed, TimeoutError) as err:
            failure = err
        # Silence, no collector, a busy session: asking for the rest would
        # hold the harvest off for one more wait per read.
        result["error"] = _detail(failure)
        for reg in range(start + at, start + n):
            error(reg, False)
        at = n
    return result


class CollectorDumpError(Exception):
    """Why ``register_dump`` read nothing, with the board's ``code``: -1 no
    map for the protocol, -5 nothing answered."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


async def dump_collector_registers(link, protocol: int, *, timeout_s: float) -> dict[int, int]:
    """``register_dump`` through the collector, as the board reads it: every
    block of the register map of ``protocol``. A refused block is skipped;
    any other failure ends the dump. Returns the raw words by address."""
    register_map = PLATFORMS.get(protocol)
    if register_map is None:
        raise CollectorDumpError(-1, "no register layout for this model; use scan_registers")
    pairs: dict[int, int] = {}
    for start, count in register_map.read_plan():
        try:
            words = await link.read_registers(start, count, timeout_s=timeout_s)
        except TransactionRefused:
            continue
        except (TransactionFailed, TimeoutError):
            break
        for i, word in enumerate(words[:count]):
            pairs[start + i] = word
    if not pairs:
        raise CollectorDumpError(-5, "register read failed")
    return pairs


class ProbeLimiter:
    """At most ``PROBES_PER_HOUR`` unsigned probes per inverter in any hour.

    In memory: it starts again when Home Assistant restarts.
    """

    def __init__(self, now_fn=time.monotonic):
        self._now = now_fn
        self._runs: dict[str, deque[float]] = {}

    def take(self, inverter_id: str) -> dict | None:
        """The refusal of a probe the limit does not allow now, or None after
        it counts the probe. A probe that fails still used its place."""
        now = self._now()
        runs = self._runs.setdefault(inverter_id, deque())
        while runs and now - runs[0] >= _HOUR_S:
            runs.popleft()
        if len(runs) >= PROBES_PER_HOUR:
            wait = _HOUR_S - (now - runs[0])
            return {"rejected": True, "reason": "rate_limited", "retryAfterS": int(-(-wait // 1))}
        runs.append(now)
        return None

    def reset(self) -> None:
        self._runs.clear()
