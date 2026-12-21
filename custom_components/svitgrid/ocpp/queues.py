"""The relay queue and the pending cloud calls (svitgrid D-3732).

Ports of the board's `ocpp_relay_queue.c` and `ocpp_pending.c`. Pure: no
Home Assistant, no I/O and no clock of their own, so the tests drive them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .contract import EVENTS_MAX, MSG_ERROR, MSG_RESULT, event_dropped

QUEUE_CAP = 64  # events kept while the cloud does not answer
PENDING_MAX = 8
_PENDING_CMD_MAX = 63


class RelayQueue:
    """The relay events that wait for their upload, oldest first.

    Bounded. As the contract says, it keeps the newest events: when it is
    full the oldest event goes and is counted, and the next batch starts with
    one `dropped` event that carries the count, so the cloud knows its
    picture of a session has a gap."""

    def __init__(self, cap: int = QUEUE_CAP) -> None:
        self.cap = cap
        self.events: list[dict] = []
        self.dropped = 0

    def __len__(self) -> int:
        return len(self.events)

    @property
    def waiting(self) -> int:
        return len(self.events) + self.dropped

    def _trim(self) -> None:
        over = len(self.events) - self.cap
        if over > 0:
            del self.events[:over]
            self.dropped += over

    def push(self, event: dict | None) -> bool:
        """Adds one event. False when an older event was dropped to make room
        (or `event` is None)."""
        if event is None:
            return False
        self.events.append(event)
        fitted = len(self.events) <= self.cap
        self._trim()
        return fitted

    def take(self, at: str) -> list[dict] | None:
        """The next batch of at most EVENTS_MAX events, oldest first, with a
        leading `dropped` event stamped `at` when events were lost. None when
        there is nothing to send."""
        if not self.events and self.dropped == 0:
            return None
        batch: list[dict] = []
        room = EVENTS_MAX
        if self.dropped > 0:
            lost = event_dropped(at, self.dropped)
            if lost is not None:
                batch.append(lost)
                room -= 1
            self.dropped = 0
        batch.extend(self.events[:room])
        del self.events[:room]
        return batch

    def put_back(self, batch: list[dict]) -> None:
        """Returns a batch whose upload failed to the front of the queue. Its
        `dropped` event goes back into the count. Past the cap the oldest
        events go and are counted as dropped."""
        kept: list[dict] = []
        for e in batch:
            if e.get("kind") == "dropped":
                count = e.get("count")
                if isinstance(count, int) and count > 0:
                    self.dropped += count
            else:
                kept.append(e)
        self.events[:0] = kept
        self._trim()

    def clear(self) -> None:
        self.events.clear()
        self.dropped = 0


@dataclass
class PendingCall:
    command_id: str
    charger: str  # the charge point ID; "" once its charger went
    uid: str
    deadline: float
    ctx: Any = None


@dataclass
class PendingCalls:
    """The cloud calls the host sent to a charger and still waits on. The
    host picks each call's uniqueId (`sg-<n>`), and acks the command when the
    charger's CALLRESULT or CALLERROR with that uniqueId arrives, or with a
    failure at its deadline."""

    calls: list[PendingCall] = field(default_factory=list)
    next_uid: int = 0

    def add(self, command_id: str, charger: str, deadline: float, ctx: Any = None) -> str | None:
        """Records a call and returns its uniqueId; None when the table is
        full or the command ID is too long."""
        if len(self.calls) >= PENDING_MAX or len(command_id) > _PENDING_CMD_MAX:
            return None
        self.next_uid += 1
        uid = f"sg-{self.next_uid}"
        self.calls.append(PendingCall(command_id, charger, uid, deadline, ctx))
        return uid

    def has(self, command_id: str) -> bool:
        return any(c.command_id == command_id for c in self.calls)

    def remove(self, command_id: str) -> PendingCall | None:
        for c in self.calls:
            if c.command_id == command_id:
                self.calls.remove(c)
                return c
        return None

    def match(self, charger: str, msg: list) -> PendingCall | None:
        """When `msg` (a parsed frame) from `charger` is the CALLRESULT or
        CALLERROR to a pending call, removes and returns that call."""
        if not isinstance(msg, list) or len(msg) < 2:
            return None
        if msg[0] not in (MSG_RESULT, MSG_ERROR) or not isinstance(msg[1], str):
            return None
        for c in self.calls:
            if c.charger == charger and c.uid == msg[1]:
                self.calls.remove(c)
                return c
        return None

    def expire(self, now: float) -> list[PendingCall]:
        """Removes and returns every call whose deadline is at or before `now`."""
        gone = [c for c in self.calls if c.deadline <= now]
        for c in gone:
            self.calls.remove(c)
        return gone

    def take_for_charger(self, charger: str) -> list[PendingCall]:
        """Removes and returns every call of a charger whose connection closed
        or whose entry went."""
        gone = [c for c in self.calls if c.charger == charger]
        for c in gone:
            self.calls.remove(c)
        return gone
