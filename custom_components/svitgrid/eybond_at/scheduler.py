"""Interleaving scheduler for the collector's single serialized line.

Pure state machine. No sockets, no clock, no Home Assistant imports: time
arrives as a `now_ms` argument, and every effect leaves as an `Action` for the
caller to perform.

── Why this module exists ────────────────────────────────────────────────
The collector has **no transaction id**. A response is matched to its request
by ORDER and by nothing else. The vendor cloud polls the same collector
through us, and we want to inject our own reads without corrupting its
session, so every frame in both directions passes through one place that
knows whose turn it is.

Measured 2026-08-20 across 89 polling cycles: request and response counts
paired exactly, 84/84 Modbus and 67/67 AT. The line is strictly serialized in
both protocols, with no pipelining. AT is request/response too, so an
outstanding `AT+HTBT?` occupies the line exactly as a register read does.

── Why desynchronisation is fatal rather than recoverable ────────────────
With a transaction id, a stray response is discarded and the stream carries
on. Here there is no id to match, so a response that arrives when nothing is
outstanding proves we have lost track of whose turn it is — and every later
attribution would be a guess that produces plausible, wrong data.

Both hazards therefore end the connection:

  * a response with no outstanding request, and
  * a request that never gets one.

That is cheap in practice. The collector redials within about a second, and
the vendor cloud already closes and reopens its own session every 25 to 60
seconds, so a drop costs at most one poll cycle.

── Why a full queue drops the connection too ─────────────────────────────
Discarding a vendor frame to make room would break the customer's SmartESS
session silently, and nobody could diagnose it from the app. Failing loudly
is the lesser harm.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum, auto

from .demux import Frame, FrameKind
from .modbus_rtu import EXCEPTION_MASK

# The shortest time a caller waits for an answer, and the longest an answer is
# waited for before the connection is given up. Past the second one an answer
# could still come, and would be taken for the answer to the next request.
DEFAULT_TXN_TIMEOUT_MS = 3000
MAX_TXN_TIMEOUT_MS = 20000
DEFAULT_MAX_QUEUED = 16
TIMEOUT_REASON = "transaction timeout"


class State(Enum):
    IDLE = auto()
    CLOUD_PENDING = auto()
    OURS_PENDING = auto()
    DESYNCED = auto()


class ActionKind(Enum):
    SEND_TO_COLLECTOR = auto()
    SEND_TO_CLOUD = auto()
    RESOLVE_OURS = auto()
    FAIL_OURS = auto()
    DROP_COLLECTOR = auto()


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    payload: bytes = b""
    reason: str | None = None


class SchedulerBusy(Exception):
    """A second own request was made while one is already outstanding."""


@dataclass
class _Queued:
    payload: bytes
    ours: bool


@dataclass
class TxnScheduler:
    txn_timeout_ms: int = DEFAULT_TXN_TIMEOUT_MS
    max_queued: int = DEFAULT_MAX_QUEUED

    _state: State = field(default=State.IDLE, init=False)
    _deadline_ms: int | None = field(default=None, init=False)
    _queue: deque[_Queued] = field(default_factory=deque, init=False)
    _own_outstanding: bool = field(default=False, init=False)
    _own_request: bytes = field(default=b"", init=False)
    # Frames that did not answer the outstanding own request, and were dropped.
    mismatches: int = field(default=0, init=False)

    @property
    def state(self) -> State:
        return self._state

    def request(self, pdu: bytes, now_ms: int) -> list[Action]:
        """Offer one of our own requests.

        Returns the actions to perform. An empty list means the line was busy
        and the request is held; it goes out when the line frees.
        """
        if self._state is State.DESYNCED:
            raise SchedulerBusy("scheduler is desynchronised; reset after reconnect")
        if self._own_outstanding or any(q.ours for q in self._queue):
            raise SchedulerBusy("an own request is already in flight")
        self._queue.append(_Queued(payload=pdu, ours=True))
        return self._pump(now_ms)

    def on_cloud_frame(self, frame: Frame, now_ms: int) -> list[Action]:
        """A frame from the vendor cloud, bound for the collector."""
        if self._state is State.DESYNCED:
            return []
        if len(self._queue) >= self.max_queued:
            return self._desync("cloud queue overflow; refusing to discard a vendor frame")
        self._queue.append(_Queued(payload=frame.raw, ours=False))
        return self._pump(now_ms)

    def on_collector_frame(self, frame: Frame, now_ms: int) -> list[Action]:
        """A frame from the collector, answering whatever is outstanding."""
        if self._state is State.DESYNCED:
            return []
        if self._state is State.OURS_PENDING:
            # Nothing goes out while a request is unanswered, so this frame can
            # only be ours or a stray. A stray is dropped, never handed over.
            if not answers_request(self._own_request, frame):
                self.mismatches += 1
                return []
            actions = [Action(kind=ActionKind.RESOLVE_OURS, payload=frame.raw)]
        elif self._state is State.CLOUD_PENDING:
            actions = [Action(kind=ActionKind.SEND_TO_CLOUD, payload=frame.raw)]
        else:
            return self._desync("response with no outstanding request")
        self._own_outstanding = False
        self._state = State.IDLE
        self._deadline_ms = None
        return actions + self._pump(now_ms)

    def on_tick(self, now_ms: int) -> list[Action]:
        """Drive the timeout. Call often enough to notice one promptly."""
        if self._deadline_ms is None or now_ms <= self._deadline_ms:
            return []
        actions: list[Action] = []
        if self._state is State.OURS_PENDING:
            # Fail the waiter explicitly, or the poller blocks on a future that
            # nothing will ever resolve.
            actions.append(Action(kind=ActionKind.FAIL_OURS, reason=TIMEOUT_REASON))
        return actions + self._desync(TIMEOUT_REASON)

    def abandon_ours(self, reason: str, now_ms: int) -> list[Action]:
        """Give up on the outstanding own request and free the line.

        Only for an answer that arrived in part: its rest no longer frames as
        an answer.
        """
        if self._state is not State.OURS_PENDING:
            return []
        self._own_outstanding = False
        self._state = State.IDLE
        self._deadline_ms = None
        return [Action(kind=ActionKind.FAIL_OURS, reason=reason), *self._pump(now_ms)]

    def reset(self) -> list[Action]:
        """Clear state for a fresh collector connection."""
        actions: list[Action] = []
        if self._own_outstanding or any(q.ours for q in self._queue):
            actions.append(Action(kind=ActionKind.FAIL_OURS, reason="collector connection closed"))
        self._state = State.IDLE
        self._deadline_ms = None
        self._own_outstanding = False
        self._queue.clear()
        return actions

    def _desync(self, reason: str) -> list[Action]:
        self._state = State.DESYNCED
        self._deadline_ms = None
        self._own_outstanding = False
        self._queue.clear()
        return [Action(kind=ActionKind.DROP_COLLECTOR, reason=reason)]

    def _pump(self, now_ms: int) -> list[Action]:
        """Send the next queued frame, if the line is free."""
        if self._state is not State.IDLE or not self._queue:
            return []
        item = self._queue.popleft()
        self._state = State.OURS_PENDING if item.ours else State.CLOUD_PENDING
        self._own_outstanding = item.ours
        self._own_request = item.payload if item.ours else b""
        self._deadline_ms = now_ms + self.txn_timeout_ms
        return [Action(kind=ActionKind.SEND_TO_COLLECTOR, payload=item.payload)]


def answers_request(request: bytes, frame: Frame) -> bool:
    """Whether `frame` has the shape of an answer to `request`.

    An AT line of the same command, or a Modbus answer of the same function
    and, for a read, the byte count asked for. A Modbus exception of that
    function answers it too.
    """
    at = request.startswith(b"AT+")
    if at != (frame.kind is FrameKind.AT):
        return False
    if at:
        return _at_command(request) == _at_command(frame.raw)
    if len(request) < 6 or len(frame.raw) < 5 or frame.raw[0] != request[0]:
        return False
    function = request[1]
    if frame.raw[1] == function | EXCEPTION_MASK:
        return True
    if frame.raw[1] != function:
        return False
    return function not in (3, 4) or frame.raw[2] == int.from_bytes(request[4:6], "big") * 2


def _at_command(line: bytes) -> bytes:
    for stop in (b"?", b"=", b":", b"\r"):
        line = line.split(stop)[0]
    return line
