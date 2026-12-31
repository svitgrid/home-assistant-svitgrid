"""One collector's connection: its framing buffer, its turn-taking, its relay.

Everything here is **per connection**, which is the unit the protocol actually
constrains. The "exactly one at a time" rule is per collector, not per network:
three collectors on one LAN are three independent serialized lines, and each
needs its own demultiplexer buffer, its own scheduler, and its own vendor
relay.

Getting that wrong is not subtle. Sharing one scheduler across collectors would
attribute collector A's response to collector B's request — and with no
transaction id in this protocol, nothing downstream could ever detect it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto

from .at_codec import AtProtocolError, build_query, parse_response
from .demux import Direction, FrameKind, split_frames
from .line_gate import LineGate
from .modbus_rtu import (
    ModbusError,
    ModbusExceptionError,
    build_read,
    build_write_multiple,
    describe_write_exception,
    parse_read_response,
    parse_write_multiple_response,
)
from .pi30_line import (
    FC_FORWARD,
    FC_HEARTBEAT,
    MAX_FRAME,
    BinaryFrame,
    BinaryFramingError,
    CollectorFraming,
    Heartbeat,
    Pi30NakError,
    Pi30ProtocolError,
    build_forward,
    build_heartbeat,
    frame_request,
    heartbeat_verdict,
    printable,
    take_binary_frame,
)
from .pi30_line import (
    parse_response as parse_pi30,
)
from .scheduler import (
    DEFAULT_TXN_TIMEOUT_MS,
    MAX_TXN_TIMEOUT_MS,
    TIMEOUT_REASON,
    ActionKind,
    SchedulerBusy,
    TxnScheduler,
)
from .spi import SOLAR_TID, SpiIdentity, SpiLine, SpiProtocolError, SpiQuery

_LOGGER = logging.getLogger(__name__)

# How long a line may sit silent before we send AT+HTBT?.
#
# The vendor cloud sends one roughly every 20 s, and a session that goes quiet
# gets dropped: measured 2026-08-21, Home Assistant's sessions closed at 91,
# 92, 93, 115, 119 and 120 seconds while polling only every 300 s. A direct
# comparison against the collector gave a silent session a 90 s maximum and a
# heartbeated one 156 s.
#
# That evidence is suggestive rather than conclusive -- the sample is small --
# but it costs one AT query per 20 s on an otherwise idle line, and it matches
# what the vendor's own server does.
HEARTBEAT_IDLE_MS = 20_000

# A binary stick that sent no byte for this long, and left two heartbeats
# unanswered, is gone. One that lost its power never closes the connection,
# and is not called back while it counts as here. The ED board's rule.
GONE_MS = 60_000


class TransactionFailed(Exception):
    """A request could not be completed: no collector, timeout, or desync."""


class WriteRefused(TransactionFailed):
    """The device answered a write with a Modbus exception.

    Distinct from every other `TransactionFailed` because it is a real ANSWER,
    not an absence of one: the device parsed the frame and declined it, and
    the code says why. "The inverter will not change this in its current
    working mode" and "the line dropped" need opposite things from the user,
    so they must not arrive as the same failure.

    Subclasses `TransactionFailed` so the callers that already catch that --
    the harvest loop, setup, the hub -- keep working unchanged.
    """

    def __init__(self, *, code: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        # Stable and machine-readable; see `describe_write_exception`.
        self.reason = reason


class TransactionRefused(TransactionFailed):
    """The device answered a read with a Modbus exception: it heard and refused.

    Code 2 means the address is not in its map. The Sumry/GES map refuses
    register 171 with code 2, and only a refusal makes `identify` try that
    map's identity: a timeout says nothing about the map (svitgrid D-3840).
    """

    def __init__(self, code: int) -> None:
        super().__init__(f"modbus exception 0x{code:02X}")
        self.code = code


class Pi30Refused(TransactionFailed):
    """The inverter answered NAK. The only failure that means "refused"."""


class Pi30Garbled(TransactionFailed):
    """A reply came and is damaged. Whether a setter took effect is unknown."""


class Pi30Unanswered(TransactionFailed):
    """The command went out and got no reply. Its effect is unknown."""


class Pi30NotSent(TransactionFailed):
    """The command never left. The only failure after which a setter may be
    sent again."""


class _Want(Enum):
    """What the request on the wire, outside the scheduler, waits for."""

    FORWARD = auto()  # function 4 with our transaction id
    HEARTBEAT = auto()  # function 1, any transaction id
    PROBE = auto()  # a heartbeat, on a connection not yet binary
    BARE = auto()  # bytes up to the first CR
    SPI = auto()  # what `SpiLine` takes for the reply


@dataclass
class _Waiter:
    want: _Want
    tid: int
    reply: asyncio.Future


# Nothing is sent this soon after a late or a cut answer.
QUIET_MS = 500

# How long after a silence the inverter's reply may still come. A stick can put
# the id of a newer request on it (the ED board's longest wait for a reply).
LATE_MS = 8_000


class CollectorSession:
    """One accepted collector connection."""

    def __init__(
        self,
        *,
        writer: asyncio.StreamWriter,
        address: str,
        slave_id: int,
        txn_timeout_ms: int,
        clock,
        on_diag=None,
        max_timeout_ms: int | None = None,
        line: LineGate | None = None,
        may_be_pi30: Callable[[], bool] = lambda: False,
        late_until_ms: dict[str, int] | None = None,
    ) -> None:
        self.address = address
        self.slave_id = slave_id
        # Set once the identity block has been read. The hub routes on it, so
        # a session stays unclaimed until then.
        self.identity = None
        # Found out on each connection, and only when the hub looks for PI30.
        self.framing = CollectorFraming.AT
        # The stick's own part number. Routes a PI30 connection, once ready.
        self.collector_pn: str | None = None
        self.pi30_qmn: str | None = None
        # The ratings, as the inverter answered a pairing flow.
        self.pi30_qpiri: str | None = None
        self.pi30_ready = False
        # Set by the hub once an Anern SPI named itself behind a stick with a PN.
        self.spi_identity: SpiIdentity | None = None
        # Splits the bytes of this connection from the first question to an SPI
        # on: its solar controller sends frames that the header parser misreads.
        self._spi_line: SpiLine | None = None
        # It answered nothing, and stayed open for the hub to try PI30.
        self.kept_after_silence = False
        self.spoke_modbus = False
        # It began a binary greeting, and the rest never came.
        self.cut_greeting = False
        self.spoke_at = False
        self._may_be_pi30 = may_be_pi30
        self._waiter: _Waiter | None = None
        self._tid = 0

        self._writer = writer
        self._clock = clock
        self._on_diag = on_diag
        self._min_timeout_ms = txn_timeout_ms
        self._max_timeout_ms = max_timeout_ms or (
            txn_timeout_ms * MAX_TXN_TIMEOUT_MS // DEFAULT_TXN_TIMEOUT_MS
        )
        # The one line to this collector, shared by its connections.
        self._line = line or LineGate()
        # Set while a request is on the wire: until it is answered, given up,
        # or lost with the connection.
        self._wire: asyncio.Future | None = None
        self._sent_ms = 0
        # How long answers take: the slowest seen, forgotten slowly.
        self._answer_ms: int | None = None
        self.last_answer_ms: int | None = None
        self._quiet_until_ms = 0
        # Until when a late reply can come, by PN. The hub's: a stick can bring
        # one to its next connection.
        self._late_by_pn = {} if late_until_ms is None else late_until_ms
        self._late_until_ms = 0
        self._scheduler = TxnScheduler(txn_timeout_ms=self._max_timeout_ms)
        self._buf = b""
        self._pending: asyncio.Future | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._last_activity_ms = int(clock() * 1000)
        self._last_rx_ms = self._partial_since_ms = self._last_activity_ms
        self._heartbeat_ms = 0
        self._unheard = 0

        self._upstream_writer: asyncio.StreamWriter | None = None
        self._upstream_buf = b""
        self._upstream_task: asyncio.Task | None = None

    # ── properties ────────────────────────────────────────────────────────
    @property
    def connected(self) -> bool:
        return not self._closed

    @property
    def upstream_connected(self) -> bool:
        return self._upstream_writer is not None

    @property
    def serial(self) -> str | None:
        return self.identity.serial if self.identity else None

    @property
    def stick_ready(self) -> bool:
        """Whether the PN routes this connection: a PI30 inverter or an SPI is
        behind the stick."""
        return self.pi30_ready or self.spi_identity is not None

    @property
    def route_id(self) -> str | None:
        """What the hub routes on: the inverter's serial, or the stick's PN."""
        return self.collector_pn if self.stick_ready else self.serial

    @property
    def identifying(self) -> bool:
        return self.identity is None and not self.stick_ready

    @property
    def relays(self) -> bool:
        """Whether the vendor cloud may be relayed. It would put its requests
        between a bare PI30 command and the reply, which carry no id."""
        return self.framing is CollectorFraming.AT and not self.kept_after_silence

    @property
    def answer_timeout_ms(self) -> int:
        """How long a caller waits: three times the slowest answer, 3 s to 20 s."""
        return max(self._min_timeout_ms, min(self._max_timeout_ms, (self._answer_ms or 0) * 3))

    @property
    def line_grace_ms(self) -> int:
        """How long another connection of this address waits for this one."""
        if self.last_answer_ms is None:
            return 2 * self._min_timeout_ms
        return self.answer_timeout_ms

    def _diag(self, reason: str) -> None:
        _LOGGER.debug("eybond_at[%s]: %s", self.address, reason)
        if self._on_diag:
            self._on_diag(f"[{self.address}] {reason}")

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    # ── inbound ───────────────────────────────────────────────────────────
    async def feed(self, data: bytes) -> bool:
        """Feed bytes from the collector. Returns False when the session died."""
        self._last_activity_ms = self._last_rx_ms = self._now_ms()
        self._unheard = 0
        if not self._buf:
            self._partial_since_ms = self._last_rx_ms
        self._buf += data
        if self._waiter is not None and self._waiter.want is _Want.PROBE:
            return await self._feed_probe(self._waiter)
        if self._spi_line is not None:
            data, self._buf = self._buf, b""
            self._feed_spi(self._spi_line, data)
            return True
        if self.framing is CollectorFraming.BINARY:
            return await self._feed_binary()
        if self._waiter is not None:
            self._feed_bare(self._waiter)
            return True
        try:
            frames, self._buf = split_frames(self._buf, Direction.RESPONSE)
        except ModbusError as err:
            verdict = self._heartbeat_verdict()
            if verdict is Heartbeat.YES:
                return await self._become_binary()
            if verdict is Heartbeat.NEED_MORE:
                return True
            await self.close(f"framing error: {err}")
            return False
        for frame in frames:
            if frame.kind is FrameKind.AT:
                self.spoke_at = True
            else:
                self.spoke_modbus = True
            actions = self._scheduler.on_collector_frame(frame, self._now_ms())
            if await self._apply(actions):
                return False
        return True

    # ── PI30 and the binary framing ───────────────────────────────────────
    def _heartbeat_verdict(self) -> Heartbeat:
        """Whether bytes that framed as nothing are a binary stick's greeting."""
        if self.identity or self.spoke_modbus or self.spoke_at or not self._may_be_pi30():
            return Heartbeat.NO
        return heartbeat_verdict(self._buf, self.slave_id)

    async def _become_binary(self) -> bool:
        reason = "the collector speaks the binary framing"
        self._diag(reason)
        self.framing = CollectorFraming.BINARY
        # The Modbus read on the wire: a binary stick does not answer it.
        self._scheduler.reset()
        self._fail(reason)
        return await self._feed_binary()

    async def _feed_binary(self) -> bool:
        while not self._closed:
            try:
                frame, self._buf = take_binary_frame(self._buf)
            except BinaryFramingError as err:
                await self.close(f"framing error: {err}")
                return False
            if frame is None:
                return True
            self._partial_since_ms = self._last_rx_ms
            self._on_binary_frame(frame)
        return False

    def _on_binary_frame(self, frame: BinaryFrame) -> None:
        # One connection keeps one identity.
        if frame.function == FC_HEARTBEAT and not self.stick_ready:
            pn = printable(frame.payload.decode("latin-1"), 64)
            self.collector_pn = pn or self.collector_pn
        waiter = self._waiter
        if waiter is not None and (
            (waiter.want is _Want.HEARTBEAT and frame.function == FC_HEARTBEAT)
            or (
                waiter.want is _Want.FORWARD
                and frame.function == FC_FORWARD
                and frame.tid == waiter.tid
            )
        ):
            self._answer(waiter, frame.payload)
        elif frame.function != FC_HEARTBEAT:
            self._diag(f"dropped a binary frame that answers nothing asked, tid {frame.tid}")

    def _feed_spi(self, line: SpiLine, data: bytes) -> None:
        waiter = self._waiter
        if waiter is not None and waiter.want is not _Want.SPI:
            waiter = None
        try:
            body = line.add(data)
        except SpiProtocolError as err:
            if waiter is None or waiter.reply.done():
                self._diag(f"dropped bytes that answer nothing asked: {err}")
            else:
                waiter.reply.set_exception(err)
            return
        if body is not None and waiter is not None:
            self._answer(waiter, body)

    async def _feed_probe(self, waiter: _Waiter) -> bool:
        verdict = heartbeat_verdict(self._buf, self.slave_id)
        if verdict is Heartbeat.NO:
            self._buf = b""
            if not waiter.reply.done():
                waiter.reply.set_exception(Pi30Garbled("not a binary heartbeat"))
            return True
        if verdict is Heartbeat.NEED_MORE or take_binary_frame(self._buf)[0] is None:
            return True
        self._diag("the collector answered a binary heartbeat")
        self.framing = CollectorFraming.BINARY
        waiter.want = _Want.HEARTBEAT
        return await self._feed_binary()

    def _feed_bare(self, waiter: _Waiter) -> None:
        # The checksum is stuffed so that neither of its bytes is a CR.
        end = self._buf.find(b"\r") + 1
        if not end and len(self._buf) < MAX_FRAME:
            return
        self._answer(waiter, self._buf[:end] if end else self._buf)
        self._buf = b""

    @staticmethod
    def _answer(waiter: _Waiter, payload: bytes) -> None:
        if not waiter.reply.done():
            waiter.reply.set_result(payload)

    @property
    def late_s(self) -> float:
        """How long the reply of an unanswered command can still come."""
        until = max(self._late_until_ms, self._late_by_pn.get(self.collector_pn, 0))
        return max(0, until - self._now_ms()) / 1000

    async def pi30_command(
        self,
        command: str,
        timeout_s: float | None = None,
        *,
        turn_s: float | None = None,
        after_late: bool = False,
    ) -> str:
        """Send one PI30 command, once, and return the text of its reply.

        `timeout_s` counts from the moment the command goes out, and `turn_s`
        is the most that it waits to go out. With `after_late` it first waits
        until no reply of an earlier command can come. Raises `Pi30Refused`, `Pi30Garbled`,
        `Pi30Unanswered` or `Pi30NotSent`.

        On AT text nothing ties a reply to its command, so after silence or a
        damaged reply the connection ends: the real reply can still come, and
        would be taken for the next command's.
        """
        request = frame_request(command)
        if self.framing is CollectorFraming.BINARY:
            raw = await self.forward_rtu(request, timeout_s, turn_s=turn_s, after_late=after_late)
        else:
            raw = await self._raw_turn(
                _Want.BARE, lambda _tid: request, timeout_s, turn_s, after_late
            )
        try:
            return parse_pi30(raw)
        except Pi30NakError as err:
            raise Pi30Refused(f"{command}: {err}") from err
        except Pi30ProtocolError as err:
            if self.framing is CollectorFraming.AT:
                await self.close("a damaged answer to a bare PI30 command")
            raise Pi30Garbled(f"{command}: {err}") from err

    async def forward_rtu(
        self,
        frame: bytes,
        timeout_s: float | None = None,
        *,
        turn_s: float | None = None,
        after_late: bool = False,
    ) -> bytes:
        """Pass `frame` to the inverter as it is, and return what came back.

        Only the binary framing can carry it. The waits are `pi30_command`'s.
        """
        if self.framing is not CollectorFraming.BINARY:
            raise Pi30NotSent("the AT framing forwards nothing")
        return await self._raw_turn(
            _Want.FORWARD, lambda tid: build_forward(tid, frame), timeout_s, turn_s, after_late
        )

    async def spi_ask(self, query: SpiQuery, timeout_s: float | None = None) -> bytes:
        """Ask an Anern SPI once, and return the body of its reply.

        Raises `SpiProtocolError` for a reply that can't be used, and
        `Pi30Unanswered` or `Pi30NotSent` as `pi30_command` does. A broken reply
        leaves the connection open: the number in the header tells a late one
        from the next. Only a stick with the binary framing can carry it.
        """
        if self.framing is not CollectorFraming.BINARY:
            raise Pi30NotSent("the AT framing forwards nothing")
        if self._spi_line is None:
            self._spi_line = SpiLine(self._on_binary_frame)
        line = self._spi_line
        return await self._raw_turn(_Want.SPI, lambda tid: line.ask(query, tid), timeout_s)

    async def probe_binary_heartbeat(self) -> None:
        """Ask a silent connection for a heartbeat. The answer sets `framing`."""
        with contextlib.suppress(TransactionFailed):
            await self._raw_turn(_Want.PROBE, build_heartbeat, self._min_timeout_ms / 1000)

    async def binary_heartbeat(self) -> None:
        """One heartbeat. The answer brings the PN, and shows a stick is there."""
        try:
            await self._raw_turn(_Want.HEARTBEAT, build_heartbeat, None)
        except Pi30Unanswered as err:
            self._diag(f"heartbeat failed: {err}")
            self._unheard += 1
            if (
                self.stick_ready
                and self._unheard >= 2
                and self._now_ms() - self._last_rx_ms >= GONE_MS
            ):
                await self.close("the stick sent nothing for a minute")
        except Pi30NotSent as err:
            self._diag(f"heartbeat not sent: {err}")

    async def _take_turn_within(self, turn_s: float | None, after_late: bool):
        free = None
        try:
            async with asyncio.timeout(turn_s):
                free = await self._take_turn()
                # Inside the turn, so that no other command can go unanswered
                # in the meantime.
                while after_late and self.late_s and not self._closed:  # noqa: ASYNC110
                    await asyncio.sleep(min(self.late_s, 0.5))
            return free
        except BaseException as err:
            if free is not None:
                free()
            if isinstance(err, TimeoutError):
                raise Pi30NotSent("the line stayed busy") from err
            raise

    async def _raw_turn(
        self,
        want: _Want,
        build: Callable[[int], bytes],
        timeout_s: float | None,
        turn_s: float | None = None,
        after_late: bool = False,
    ) -> bytes:
        """One request outside the scheduler, in turn with every other one."""
        free = await self._take_turn_within(turn_s, after_late)
        waiter = None
        try:
            await self._keep_quiet()
            if self._closed:
                raise Pi30NotSent("collector disconnected")
            self._tid = self._tid % 0xFFFF + 1
            if self._tid == SOLAR_TID:
                self._tid += 1
            waiter = _Waiter(want, self._tid, asyncio.get_running_loop().create_future())
            waiter.reply.add_done_callback(lambda f: f.cancelled() or f.exception())
            self._waiter = waiter
            if want in (_Want.PROBE, _Want.BARE):
                # Bytes from before the request answer nothing in it.
                self._buf = b""
            if want is _Want.HEARTBEAT:
                self._heartbeat_ms = self._now_ms()
            await self._write(build(self._tid))
            reply = await asyncio.wait_for(
                waiter.reply,
                self.answer_timeout_ms / 1000 if timeout_s is None else timeout_s,
            )
            self.last_answer_ms = self._now_ms()
            return reply
        except SpiProtocolError:
            # The inverter answered all the same.
            self.last_answer_ms = self._now_ms()
            raise
        except TimeoutError as err:
            await self._end_a_stuck_frame()
            raise Pi30Unanswered("timed out waiting for the collector") from err
        finally:
            self._waiter = None
            if want is _Want.SPI:
                self._spi_line.cancel()
            if want is _Want.FORWARD and waiter is not None and not _answered(waiter):
                self._late_until_ms = self._now_ms() + LATE_MS
                if self.collector_pn is not None:
                    self._late_by_pn[self.collector_pn] = self._late_until_ms
            free()
            # Also when the caller was cancelled: see `pi30_command`.
            if want is _Want.BARE and waiter is not None and not _answered(waiter):
                await self.close("no answer to a bare PI30 command")

    async def _end_a_stuck_frame(self) -> None:
        """A header that promised more than came takes in every later reply."""
        if (
            self.framing is CollectorFraming.BINARY
            and self._buf
            and self._now_ms() - self._partial_since_ms >= self._min_timeout_ms
        ):
            await self.close(f"framing error: cut after {self._buf[:24].hex()}")

    def _keep_for_pi30(self, reason: str | None) -> bool:
        """The first silence of a connection that may be PI30 does not end it."""
        if (
            reason != TIMEOUT_REASON
            or self.kept_after_silence
            or self.identity is not None
            or self.spoke_modbus
            or not self._may_be_pi30()
        ):
            return False
        self._diag("answered nothing; kept open to try PI30")
        self.kept_after_silence = True
        self._scheduler.reset()
        self._buf = b""
        return True

    async def feed_upstream(self, data: bytes) -> bool:
        """Feed bytes from the vendor cloud, bound for the collector."""
        if not self.relays:
            return False
        self._upstream_buf += data
        try:
            frames, self._upstream_buf = split_frames(self._upstream_buf, Direction.REQUEST)
        except ModbusError as err:
            # A broken vendor frame is the vendor's problem. Drop the upstream
            # connection, never the collector.
            self._diag(f"upstream framing error: {err}")
            return False
        for frame in frames:
            actions = self._scheduler.on_cloud_frame(frame, self._now_ms())
            if await self._apply(actions):
                return False
        return True

    async def tick(self) -> None:
        now = self._now_ms()
        if self._buf and self._wire and now - self._last_activity_ms > self._min_timeout_ms:
            # Half an answer and then nothing. The bytes go; if the rest comes
            # after all it does not frame, and that closes the connection.
            self._diag(f"gave up on an answer cut after {len(self._buf)} bytes")
            # A cut Modbus answer begins with the slave id, and is no greeting.
            self.cut_greeting = (
                self._buf[0] != self.slave_id and self._heartbeat_verdict() is Heartbeat.NEED_MORE
            )
            self._buf = b""
            self._quiet_until_ms = now + QUIET_MS
            await self._apply(self._scheduler.abandon_ours("the answer was cut short", now))
        actions = self._scheduler.on_tick(now)
        if actions:
            await self._apply(actions)

    async def heartbeat_if_idle(self, idle_ms: int = HEARTBEAT_IDLE_MS) -> None:
        """Send AT+HTBT? when the line has been silent too long.

        Our poll cadence is 300 s and the collector drops a session after
        roughly 90. Without this the connection churns constantly: it works,
        because a reconnect re-identifies and reads, but every reading costs a
        fresh handshake and the log fills with disconnects.
        """
        if self.framing is CollectorFraming.BINARY:
            await self._binary_heartbeat_if_due(idle_ms)
            return
        if self.kept_after_silence and not self.pi30_ready:
            return  # the hub is asking it for PI30
        # The line is in use, or somebody is about to use it: not idle.
        if self._closed or self._wire or self._lock.locked():
            return
        if self._now_ms() - self._last_activity_ms < idle_ms:
            return
        try:
            await self.at_query("HTBT")
        except TransactionFailed as err:
            self._diag(f"heartbeat failed: {err}")

    async def _binary_heartbeat_if_due(self, idle_ms: int) -> None:
        """After an idle time, or when the stick said nothing while we asked.

        Polls to a silent inverter keep the line busy and say nothing about
        the stick, so the heartbeat then waits for its turn between them.
        """
        if self._closed or not self.stick_ready:
            return
        now = self._now_ms()
        unheard_for = now - max(self._last_rx_ms, self._heartbeat_ms)
        if now - self._last_activity_ms >= idle_ms or unheard_for >= idle_ms:
            await self.binary_heartbeat()

    # ── outbound ──────────────────────────────────────────────────────────
    async def _apply(self, actions) -> bool:
        """Returns True when the session was closed."""
        for action in actions:
            if action.kind is ActionKind.SEND_TO_COLLECTOR:
                await self._write(action.payload)
            elif action.kind is ActionKind.SEND_TO_CLOUD:
                await self._write_upstream(action.payload)
            elif action.kind is ActionKind.RESOLVE_OURS:
                self._resolve(action.payload)
            elif action.kind is ActionKind.FAIL_OURS:
                self._fail(action.reason or "transaction failed")
            elif action.kind is ActionKind.DROP_COLLECTOR:
                if self._keep_for_pi30(action.reason):
                    continue
                await self.close(action.reason or "desynchronised")
                return True
        return False

    async def _write(self, data: bytes) -> None:
        if self._closed:
            return
        try:
            self._writer.write(data)
            await self._writer.drain()
            self._last_activity_ms = self._now_ms()
        except (OSError, ConnectionError) as err:
            await self.close(f"write failed: {err}")

    async def _write_upstream(self, data: bytes) -> None:
        writer = self._upstream_writer
        if writer is None:
            return  # local-only, or the cloud is away. Not an error.
        try:
            writer.write(data)
            await writer.drain()
        except (OSError, ConnectionError) as err:
            self._diag(f"upstream write dropped ({err}); collector unaffected")
            self._upstream_writer = None

    def attach_upstream(self, writer: asyncio.StreamWriter | None) -> None:
        self._upstream_writer = writer
        self._upstream_buf = b""

    def _resolve(self, payload: bytes) -> None:
        now = self._now_ms()
        took, known = now - self._sent_ms, self._answer_ms
        self._answer_ms = took if known is None or took > known else known - (known - took) // 8
        self.last_answer_ms = now
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(payload)
        else:
            # Its caller gave up. It answers nothing else, so it ends here.
            self._diag(f"dropped an answer that came after {took} ms")
            self._quiet_until_ms = now + QUIET_MS
        self._free_wire()

    def _fail(self, reason: str) -> None:
        if self._pending is not None and not self._pending.done():
            self._pending.set_exception(TransactionFailed(reason))
        self._free_wire()

    def _free_wire(self) -> None:
        wire, self._wire = self._wire, None
        if wire is not None and not wire.done():
            wire.set_result(None)

    # ── transactions ──────────────────────────────────────────────────────
    async def _transact(self, payload: bytes, timeout_s: float | None) -> bytes:
        """One request and its answer. Callers take turns, here and over every
        connection of this collector (`LineGate`).

        `timeout_s` is how long THIS caller waits, its turn included. The line
        stays closed after it, until the answer comes or the connection is
        given up: a request sent before that could be given the earlier one's
        answer.
        """
        if timeout_s is None:
            return await self._in_turn(payload)
        try:
            return await asyncio.wait_for(self._in_turn(payload), timeout_s)
        except TimeoutError as err:
            raise TransactionFailed("timed out waiting for the collector") from err

    async def _take_turn(self) -> Callable[..., None]:
        """Wait for the line. Returns what gives it back."""
        await self._lock.acquire()
        try:
            end_turn = await self._line.acquire(lambda: self.line_grace_ms / 1000)
        except BaseException:
            self._lock.release()
            raise

        def free(_=None) -> None:
            end_turn()
            self._lock.release()

        return free

    async def _keep_quiet(self) -> None:
        quiet_ms = self._quiet_until_ms - self._now_ms()
        if quiet_ms > 0 and not self._closed:
            await asyncio.sleep(quiet_ms / 1000)

    async def _in_turn(self, payload: bytes) -> bytes:
        free = await self._take_turn()
        sent = False
        try:
            await self._keep_quiet()
            if self._closed:
                raise TransactionFailed("collector disconnected")
            if self.framing is CollectorFraming.BINARY:
                raise TransactionFailed("the collector speaks the binary framing")
            loop = asyncio.get_running_loop()
            pending = self._pending = loop.create_future()
            # Nobody waits for it once the caller has given up.
            pending.add_done_callback(lambda f: f.cancelled() or f.exception())
            self._sent_ms = self._now_ms()
            try:
                actions = self._scheduler.request(payload, self._now_ms())
            except SchedulerBusy as err:
                self._pending = None
                raise TransactionFailed(str(err)) from err
            self._wire = loop.create_future()
            self._wire.add_done_callback(free)
            sent = True
        finally:
            if not sent:
                free()
        try:
            await self._apply(actions)
            # Until it has identified, nothing is known about how slow it is,
            # so its first answers are waited for to the end. The scheduler
            # ends that wait.
            wait_ms = (
                self._max_timeout_ms + 1000 if self.identity is None else self.answer_timeout_ms
            )
            return await asyncio.wait_for(pending, wait_ms / 1000)
        except TimeoutError as err:
            raise TransactionFailed("timed out waiting for the collector") from err
        finally:
            if self._pending is pending:
                self._pending = None

    async def read_registers(
        self, address: int, count: int, timeout_s: float | None = None
    ) -> list[int]:
        raw = await self._transact(build_read(self.slave_id, address, count), timeout_s)
        try:
            return parse_read_response(raw)
        except ModbusExceptionError as err:
            raise TransactionRefused(err.code) from err
        except ModbusError as err:
            raise TransactionFailed(str(err)) from err

    async def write_register(
        self, address: int, value: int, timeout_s: float | None = None
    ) -> None:
        """Write one register with FC16, the only write this protocol defines.

        Returns nothing, deliberately. An FC16 acknowledgement carries the
        QUANTITY of registers written, never the value, so there is no value
        here that could be mistaken for confirmation -- and confirmation is
        not what an acknowledgement is. It proves the device parsed the
        request. Only a read-back proves the setting took effect; see
        `write_register_verified`.

        Raises `WriteRefused` when the device declines, so the caller can say
        which of the three documented refusals it was.
        """
        raw = await self._transact(build_write_multiple(self.slave_id, address, [value]), timeout_s)
        try:
            acked_address, acked_quantity = parse_write_multiple_response(raw)
        except ModbusExceptionError as err:
            described = describe_write_exception(err.code)
            raise WriteRefused(
                code=err.code,
                reason=described.reason,
                message=f"write to register {address} refused: {described.message}",
            ) from err
        except ModbusError as err:
            raise TransactionFailed(str(err)) from err

        # No transaction id, so a reply describing a different request is a
        # desync, not something to trust -- see the module docstring. Both
        # fields are checked: an ack for the right register but the wrong
        # count still describes a frame we did not send.
        if acked_address != address:
            raise TransactionFailed(
                f"write ack is for register {acked_address}, expected {address}"
            )
        if acked_quantity != 1:
            raise TransactionFailed(f"write ack covers {acked_quantity} registers, expected 1")

    async def at_query(self, command: str, timeout_s: float | None = None) -> str:
        raw = await self._transact(build_query(command), timeout_s)
        try:
            response = parse_response(raw)
        except AtProtocolError as err:
            raise TransactionFailed(str(err)) from err
        if response.command != command:
            raise TransactionFailed(f"reply is for {response.command!r}, expected {command!r}")
        return response.value

    async def still_there(self, timeout_s: float) -> bool:
        """Whether the stick itself answers on this connection.

        Asked in the framing it speaks, after the request that holds the line:
        a silent inverter is no dead stick. Anything that comes in counts.
        """
        heard = self._last_rx_ms
        try:
            if self.framing is CollectorFraming.BINARY:
                turn_s = self.answer_timeout_ms / 1000 + timeout_s
                await self._raw_turn(_Want.HEARTBEAT, build_heartbeat, timeout_s, turn_s)
            else:
                await self.at_query("HTBT", timeout_s=timeout_s)
        except (TransactionFailed, ConnectionError):
            return self.connected and self._last_rx_ms != heard
        return self.connected

    # ── teardown ──────────────────────────────────────────────────────────
    async def close(self, reason: str = "closed") -> None:
        if self._closed:
            return
        self._closed = True
        self._diag(f"closing: {reason}")
        for action in self._scheduler.reset():
            if action.kind is ActionKind.FAIL_OURS:
                self._fail(action.reason or reason)
        self._fail(reason)
        if self._waiter is not None and not self._waiter.reply.done():
            self._waiter.reply.set_exception(Pi30Unanswered(f"collector disconnected: {reason}"))
        self._buf = b""
        if self._upstream_task:
            self._upstream_task.cancel()
        for writer in (self._writer, self._upstream_writer):
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()
                    await writer.wait_closed()
        self._upstream_writer = None


def _answered(waiter: _Waiter) -> bool:
    return waiter.reply.done() and not waiter.reply.cancelled() and not waiter.reply.exception()
