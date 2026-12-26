"""One request in flight per collector, over every connection it has open.

A collector has one serial line behind it. It dials a new connection on every
announce (measured 2026-08-20) and may still hold the older one, so "one
request per connection" can still put two on the line. The hub gives every
session of one peer address the same gate (owner, 2026-11-30, svitgrid D-2826).

Two collectors behind one address (NAT) share a gate as well: they take turns,
which costs them time and nothing else.

The same class is `line_gate.dart` in svitgrid's `packages/inverter_protocol`.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable


class _Turn:
    def __init__(self, grace_s: Callable[[], float]) -> None:
        self._grace_s = grace_s
        self.started = asyncio.Event()
        self.over = asyncio.Event()
        self.started_at = 0.0
        # Set when this one left the queue: whoever waits for it waits for that.
        self.before: _Turn | None = None

    def start(self) -> None:
        self.started_at = time.monotonic()
        self.started.set()

    async def over_or_abandoned(self) -> None:
        # A waiter that was cancelled is over without ever starting. The one it
        # waited for may still be on the wire.
        while not self.started.is_set() and not self.over.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.started.wait(), 0.1)
        if self.before is not None:
            await self.before.over_or_abandoned()
            return
        while not self.over.is_set():
            left = self._grace_s() - (time.monotonic() - self.started_at)
            if left <= 0:
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.over.wait(), left)


class LineGate:
    def __init__(self, pause_s: float = 0.1) -> None:
        self.pause_s = pause_s
        self._last: _Turn | None = None
        self._ended_at: float | None = None

    async def acquire(self, grace_s: Callable[[], float]) -> Callable[[], None]:
        """Wait for the turn. Returns what ends it.

        `grace_s` says how long this turn may last before another connection
        stops waiting for it: one whose peer is gone never ends its turn.
        """
        before, mine = self._last, _Turn(grace_s)
        self._last = mine
        try:
            if before is not None:
                await before.over_or_abandoned()
            if self._ended_at is not None:
                left = self.pause_s - (time.monotonic() - self._ended_at)
                if left > 0:
                    await asyncio.sleep(left)
        except asyncio.CancelledError:
            mine.before = before
            mine.over.set()
            raise
        mine.start()

        def end() -> None:
            self._ended_at = time.monotonic()
            mine.over.set()

        return end
