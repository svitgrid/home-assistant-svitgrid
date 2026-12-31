"""A reading on request, for an inverter behind a Wi-Fi stick.

The request wakes the inverter's own read loop, so a stick never has two
readers. It waits for a write and its read-back to end first.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from weakref import WeakKeyDictionary

from ..harvest.read_now import ReadNowTrigger

# Requests this close to the start of a stored reading get that reading.
RECENT_S = 10.0
# A command waits this long for its read to start. The app gives up after 25 s.
START_LIMIT_S = 15.0

STICK_OFFLINE = "stick_offline"
BUS_BUSY = "bus_busy"


class WritesUnderWay:
    """Whether a write to one inverter runs, with its checks and read-back."""

    def __init__(self) -> None:
        self._count = 0
        self._over = asyncio.Event()
        self._over.set()
        # Clear while a poll keeps writes from starting.
        self._line_free = asyncio.Event()
        self._line_free.set()
        self.ended_at = float("-inf")

    @property
    def busy(self) -> bool:
        return self._count > 0

    @contextlib.contextmanager
    def running(self):
        self._count += 1
        self._over.clear()
        try:
            yield
        finally:
            self._count -= 1
            self.ended_at = time.monotonic()
            if not self._count:
                self._over.set()

    @contextlib.contextmanager
    def held_off(self):
        """For the one poll of the inverter: writes wait at `line_free` until
        it is done. Yields False, and holds nothing, while one runs."""
        if self.busy:
            yield False
            return
        self._line_free.clear()
        try:
            yield True
        finally:
            self._line_free.set()

    async def line_free(self) -> None:
        """Wait inside `running()`, which lets no other poll begin."""
        await self._line_free.wait()

    async def wait_over(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._over.wait(), seconds)


class StickReadNow(ReadNowTrigger):
    def __init__(self) -> None:
        super().__init__()
        # Both are set once the hub runs. Until then no stick can be read.
        self.is_here: Callable[[], bool] = lambda: False
        self.writes = WritesUnderWay()
        self.recent_s = RECENT_S
        self.start_limit_s = START_LIMIT_S
        self._read_at = float("-inf")
        # Done when the next read starts.
        self._next_start: asyncio.Future | None = None
        self._start_of: WeakKeyDictionary[asyncio.Future, asyncio.Future] = WeakKeyDictionary()

    def request(self) -> asyncio.Future | None:
        if self.in_flight and self._is_after_writes():
            return None
        if self._has_recent_reading():
            return self._answered(self.last_outcome)
        if not self.is_here():
            return self._answered(self._away())
        # Also while a read runs that a write made old: one more read follows.
        fut = self._queue()
        if self._next_start is None:
            self._next_start = asyncio.get_running_loop().create_future()
        self._start_of[fut] = self._next_start
        return fut

    def _has_recent_reading(self) -> bool:
        return (
            not self.in_flight
            and (self.last_outcome or {}).get("outcome") == "stored"
            and time.monotonic() - self._read_at < self.recent_s
            and self._is_after_writes()
        )

    def _is_after_writes(self) -> bool:
        """Whether the last read that started shows what every write left."""
        return not self.writes.busy and self.writes.ended_at < self._read_at

    @staticmethod
    def _away() -> dict:
        return {
            "outcome": "unreachable",
            "detail": "the Wi-Fi stick is not connected",
            "not_started": STICK_OFFLINE,
        }

    @staticmethod
    def _answered(outcome: dict) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(outcome)
        return fut

    async def started(self, request: asyncio.Future | None) -> str | None:
        if request is None:
            return None  # a read runs already
        start = self._start_of.get(request)
        if start is not None:
            await asyncio.wait(
                {request, start},
                timeout=self.start_limit_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if start.done():
                return None
        if request.done():
            return request.result().get("not_started")
        request.cancel()  # answered as failed, so it must not run later
        return BUS_BUSY

    async def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`. True when a requested read may start now."""
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while (left := end - loop.time()) > 0:
            if not await super().wait(left):
                return False
            if all(fut.done() for fut in self._waiters):
                self._waiters = []
                self._event.clear()
            elif not self.writes.busy:
                return True
            else:
                await self.writes.wait_over(end - loop.time())
        return False

    def begin_tick(self) -> list[asyncio.Future]:
        self._read_at = time.monotonic()
        if self._next_start is not None:
            self._next_start.set_result(None)
            self._next_start = None
        return super().begin_tick()

    def refuse_away(self) -> None:
        """The stick left before the read could start."""
        self._next_start = None
        self._event.clear()
        waiters, self._waiters = self._waiters, []
        for fut in waiters:
            if not fut.done():
                fut.set_result(self._away())
