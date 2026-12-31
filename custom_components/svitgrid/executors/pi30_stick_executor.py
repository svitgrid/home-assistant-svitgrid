"""Settings of an Anern EVO behind its Wi-Fi stick (svitgrid D-3743).

The order of the queries, the retries and the answers are those of the phone's
`pi30_stick_settings_executor.dart` and of the ED board's `pi30_anern_stick.c`:

* One write is one connection and one inverter. It reads `QMN`, `QPIRI`,
  `QFLAG` and `QID` first and plans from that read.
* A setter leaves once. Until it left, the write may start again; after that,
  only a read-back tells what happened, never the ACK. A result that nothing
  shows is `pi30_write_unconfirmed`, an answer and not an exception, so that
  nobody sends the setter again.
* A write that finds the stick gone waits up to `RETURN_S` from the loss, or
  from the start when the stick has not connected yet. After that it is
  `pi30_stick_offline` at once.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..eybond_at import anern_input_2
from ..eybond_at.pi30_identity import is_another_by_charge_list, is_charge_list
from ..eybond_at.pi30_line import CollectorFraming, is_zero_qid, qid_of
from ..eybond_at.pi30_reader import decode_qmod
from ..eybond_at.pi30_settings import (
    ANERN_QMN,
    LOCKED,
    READ_ONLY_MODELS,
    Refused,
    Step,
    UnitView,
    parse_qflag,
    plan_write,
    same,
)
from ..eybond_at.read_now import WritesUnderWay
from ..eybond_at.session import (
    Pi30Garbled,
    Pi30NotSent,
    Pi30Refused,
    TransactionFailed,
)
from .base import BaseExecutor

_LOGGER = logging.getLogger(__name__)

# The app gives up after 100 s. No wait for the stick runs past `WAITS_S`, so
# that the queries and the setter still fit.
WRITE_S = 90.0
WAITS_S = 45.0
# A stick is called every 3 s, and a silent one takes up to 33 s to identify
# (`HubConfig.pi30_hold_s`).
RETURN_S = 40.0
REDIAL_S = 30.0
SNAPSHOT_S = 60.0
# The longest wait for one reply.
REPLY_S = 8.0
SETTLE_S = 0.5
READ_BACKS = 3
READ_BACK_GAP_S = 1.0
_POLL_S = 0.1

# A snapshot leaves out a query that went unanswered twice in a row, and asks
# again after this time. On AT text each silence costs the connection.
_SILENCES_TO_DROP = 2
_ASK_AGAIN_S = 3600.0

_LIST = re.compile(r"[0-9]+(\s+[0-9]+)*")


def _is_list(text: str) -> bool:
    return bool(_LIST.fullmatch(text))


_SHAPES: dict[str, Callable[[str], Any]] = {
    "QFLAG": parse_qflag,
    "QMOD": decode_qmod,
    "QMCHGCR": _is_list,
    "QMUCHGCR": _is_list,
}


class _Lost(Exception):
    """The line failed before a setter left: the command may run again."""

    def __init__(self, *, garbled: bool = False, left_out: bool = False) -> None:
        super().__init__("a damaged reply" if garbled else "no reply")
        self.garbled = garbled
        # The next try does without the query that failed.
        self.left_out = left_out


class _Stop(Exception):
    """The command ends here, with this code."""


class _Unreached(Exception):
    """No try read the inverter, and no setter left. The text is the code."""


class SnapshotFailed(Exception):
    """No settings could be read. Nothing partial is ever returned."""


class AnotherUnit(SnapshotFailed):
    """The charge list is not one of the stored model."""

    def __init__(self, charge_list: str) -> None:
        super().__init__(f"the charge currents {charge_list} are those of another inverter")
        self.charge_list = charge_list


@dataclass
class _Run:
    """One command, over all of its tries."""

    ends_at: float
    snapshot: bool = False
    leave_out: set[str] = field(default_factory=set)
    qid_garbled: bool = False
    # A setter has left, so the command may not start again.
    sent: bool = False


def _now() -> float:
    return asyncio.get_running_loop().time()


def _plain(value: float | None) -> float | int | None:
    return int(value) if value is not None and value == int(value) else value


def _result(ok: bool, key, held: float | None = None, **more) -> dict[str, Any]:
    settings = {} if held is None else {key: _plain(held)}
    return {"ok": ok, "key": key, "settings": settings, "held": _plain(held), **more}


class Pi30StickExecutor(BaseExecutor):
    """One per inverter: its writes and its snapshots take turns here."""

    # `dispatch` takes only what the owner writes on the settings page. The
    # cloud queue's rules have a way of their own (`Pi30RuleExecutor`).
    manual_only = True
    # A retry with the same command id gets the first answer, and sends nothing.
    repeats_answer = True

    def __init__(
        self,
        *,
        hub,
        pn: str,
        model_id: str,
        on_read_back: Callable[[str, str], None] | None = None,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        self._hub = hub
        self._pn = pn
        self._model_id = model_id
        # Gets the query and the reply that confirmed a write.
        self._on_read_back = on_read_back
        # Called after a command that changed a setting, or may have.
        self._on_changed = on_changed
        self._changed = False
        self._lock = asyncio.Lock()
        self._writes_waiting = 0
        # A reading on request waits for these.
        self.writes = WritesUnderWay()
        # The inverter's own serial, once a command read it. Only a snapshot
        # moves to another one: the page then shows that inverter's settings.
        self._qid: str | None = None
        # Query to how many silences in a row, and when the last one was.
        self._silences: dict[str, tuple[int, float]] = {}
        self._qid_came_garbled = False
        # The `QMUCHGCR` that showed another inverter than the stored model. No
        # setting or rule is written while it is here. Only a snapshot with a
        # whole list replaces it, so one lost reply opens nothing.
        self._refused_list: str | None = None
        # What the last write read before its setter.
        self._last_read: UnitView | None = None

    async def set_battery_charge(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError("an Anern takes no battery charge command")

    async def dispatch(
        self,
        command_name: str,
        payload: dict[str, Any],
        *,
        signing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if command_name != "set_inverter_setting":
            raise NotImplementedError(f"an Anern does not take {command_name!r}")
        return await self.write(payload.get("setting"), payload.get("value"))

    # ── the line ──────────────────────────────────────────────────────────
    def _session(self):
        return self._hub.session_for_pn(self._pn)

    @property
    def waits_for_stick(self) -> bool:
        """Whether a write would now wait for the stick to connect."""
        away = self._hub.away_for(self._pn) if self._session() is None else None
        return away is not None and away < RETURN_S

    async def _other_session(self, lost, until: float, run: _Run):
        """The stick's connection, when it is not `lost`. None after `until`."""
        while True:
            session = self._session()
            if session is not None and session is not lost:
                return session
            if _now() >= until:
                return None
            self._make_way(run)
            await asyncio.sleep(_POLL_S)

    def _make_way(self, run: _Run) -> None:
        if run.snapshot and self._writes_waiting:
            # The settings are still to be reported, after that write.
            self._changed = True
            raise _Stop("a write came first")

    @staticmethod
    def _reply_s(session) -> float:
        return min(session.answer_timeout_ms / 1000, REPLY_S)

    async def _ask(self, session, command: str, run: _Run) -> str:
        """One query, sent when no late reply can be taken for its own."""
        self._make_way(run)
        reply_s = self._reply_s(session)
        turn_s = run.ends_at - _now() - reply_s
        if turn_s <= 0:
            raise _Stop("bus_busy")
        try:
            return await session.pi30_command(command, reply_s, turn_s=turn_s, after_late=True)
        except Pi30NotSent as err:
            if session.connected:
                raise _Stop("bus_busy") from err
            raise _Lost from err

    async def _need(self, session, command: str, run: _Run) -> str | None:
        """None when the inverter refused it."""
        try:
            return (await self._ask(session, command, run)).strip()
        except Pi30Refused:
            return None
        except TransactionFailed as err:
            raise _Lost(garbled=isinstance(err, Pi30Garbled)) from err

    async def _need_qmn(self, session, run: _Run) -> str | None:
        """The first command. An inverter can refuse it after the Modbus read
        that ends a poll of these models, so it is then asked once more."""
        qmn = await self._need(session, "QMN", run)
        if qmn is None and self._model_id in anern_input_2.MODELS:
            qmn = await self._need(session, "QMN", run)
        return qmn

    async def _want(self, session, command: str, run: _Run) -> str | None:
        """None when the inverter refused it or leaves it unanswered."""
        if command in run.leave_out:
            return None
        if not session.connected:
            raise _Lost
        try:
            reply = await self._ask(session, command, run)
        except Pi30Refused:
            self._silences.pop(command, None)
            return None
        except TransactionFailed as err:
            return self._note_failed(session, command, run, isinstance(err, Pi30Garbled))
        self._silences.pop(command, None)
        return reply.strip()

    def _note_failed(self, session, command: str, run: _Run, garbled: bool) -> None:
        at = session.framing is CollectorFraming.AT
        if not (at or garbled or session.connected):
            raise _Lost  # the stick left, which says nothing about the query
        if garbled and not at:
            self._silences.pop(command, None)  # it did answer
        else:
            self._silences[command] = (self._silences.get(command, (0, 0))[0] + 1, _now())
            if command == "QID":
                self._qid_came_garbled = garbled
        if garbled and command == "QID" and not run.snapshot and not run.qid_garbled:
            # One damaged QID is not "it has none".
            run.qid_garbled = True
            raise _Lost(garbled=True)
        run.leave_out.add(command)
        if not session.connected:
            raise _Lost(garbled=garbled, left_out=True)

    def _silent(self, command: str, times: int) -> bool:
        return self._silences.get(command, (0, 0))[0] >= times

    def _leaves_qid_unanswered(self) -> bool:
        return self._silent("QID", _SILENCES_TO_DROP if self._qid_came_garbled else 1)

    # ── a write ───────────────────────────────────────────────────────────
    async def write(self, key, value) -> dict[str, Any]:
        """Set `key` and return what the inverter holds. Never raises for the
        line or for the inverter: `error` has the code that the app knows."""
        with self.writes.running():
            return await self._write_in_turn(key, value)

    async def _write_in_turn(self, key, value) -> dict[str, Any]:
        run = _Run(ends_at=_now() + WRITE_S)
        waits_end = _now() + WAITS_S
        if not await self._take_turn():
            return _result(False, key, error="bus_busy")
        try:
            await self._refuse_another_unit()
            result = await self._write(key, value, run, waits_end)
            await self._after_owner_write(key, result)
        except _Stop as stop:
            result = _result(False, key, error=str(stop))
        finally:
            self._end_turn()
        _LOGGER.info(
            "setting %s of the inverter on stick %s: %s",
            key,
            self._pn,
            result.get("error") or result.get("skipped") or "written and read back",
        )
        return result

    async def _take_turn(self, limit_s: float = WAITS_S) -> bool:
        """The lock, for a command that writes. False when it did not get it.
        The caller is inside `writes.running()`."""
        self._writes_waiting += 1
        try:
            async with asyncio.timeout(limit_s):
                await self.writes.line_free()
                await self._lock.acquire()
        except TimeoutError:
            return False
        finally:
            self._writes_waiting -= 1
        return True

    def _end_turn(self) -> None:
        self._lock.release()
        if self._changed:
            self._changed = False
            if self._on_changed is not None:
                self._on_changed()

    async def _load_refused_list(self) -> None:
        """One with storage gets the list of its last run here."""

    async def _keep_refused_list(self, reply: str | None) -> None:
        self._refused_list = reply

    async def _refuse_another_unit(self) -> None:
        await self._load_refused_list()
        if self._refused_list is not None:
            raise _Stop("pi30_identity_changed")

    async def _judge_charge_list(self, reply: str | None) -> None:
        """Raises `AnotherUnit` when this or the last whole list says so."""
        if is_charge_list(reply):
            another = is_another_by_charge_list(self._model_id, reply)
            await self._keep_refused_list(reply if another else None)
        if self._refused_list is not None:
            raise AnotherUnit(self._refused_list)

    async def _after_owner_write(self, key, result: dict[str, Any]) -> None:
        """A write by the owner ended with `result`. Nobody else writes yet."""

    async def _write(self, key, value, run: _Run, waits_end: float) -> dict[str, Any]:
        try:
            return await self._over_tries(
                lambda session: self._try_write(session, key, value, run), run, waits_end
            )
        except _Unreached as err:
            return _result(False, key, error=str(err))

    async def _over_tries(
        self,
        attempt: Callable[[Any], Awaitable[dict[str, Any]]],
        run: _Run,
        waits_end: float,
        *,
        wait_for_stick: bool = True,
    ) -> dict[str, Any]:
        """`attempt` on the stick's connection, again when a read was lost.
        Raises `_Unreached` when no try got through.

        Every command that may write comes through here, so a model that takes
        no write is refused here, before the inverter is asked anything."""
        if self._model_id in READ_ONLY_MODELS:
            raise _Stop(LOCKED)
        session = self._session()
        if session is None and wait_for_stick:
            away = self._hub.away_for(self._pn)
            if away is not None and away < RETURN_S:
                until = min(_now() + RETURN_S - away, waits_end)
                session = await self._other_session(None, until, run)
        tries = 0
        silent_on = None
        while session is not None:
            try:
                return await attempt(session)
            except _Lost as err:
                lost = err
            tries += 1
            # A stick that lost its power leaves a dead connection behind.
            dead = session.connected and session is silent_on and not lost.garbled
            silent_on = None if lost.garbled else session
            if tries > 2 or (tries == 2 and not lost.left_out and not dead):
                break
            if not session.connected or dead:
                until = waits_end if dead else min(_now() + REDIAL_S, waits_end)
                session = await self._other_session(session, until, run)
                if session is None:
                    raise _Unreached("pi30_stick_offline")
        else:
            raise _Unreached("pi30_stick_offline")
        raise _Unreached("pi30_not_read" if lost.garbled else "pi30_stick_offline")

    async def _read_unit(self, session, run: _Run) -> tuple[UnitView, str]:
        qmn = await self._need_qmn(session, run)
        if qmn != ANERN_QMN:
            raise _Stop("pi30_identity_changed")
        qpiri = await self._need(session, "QPIRI", run)
        view = UnitView.of(qpiri or "", None, session.framing)
        if view is None:
            raise _Stop("pi30_not_read")
        if not view.is_model(self._model_id):
            raise _Stop("pi30_identity_changed")
        qflag = await self._want(session, "QFLAG", run)
        if self._qid is not None:
            qid = await self._need(session, "QID", run)
            if is_zero_qid(qid):
                raise _Stop("pi30_not_read")
            if qid != self._qid:
                raise _Stop("pi30_identity_changed")
        elif not self._leaves_qid_unanswered():
            # Kept before a retry, so that the retry checks the same inverter.
            self._qid = qid_of(await self._want(session, "QID", run))
        self._last_read = UnitView.of(qpiri, qflag, session.framing)
        return self._last_read, qpiri

    async def _try_write(self, session, key, value, run: _Run) -> dict[str, Any]:
        view, qpiri = await self._read_unit(session, run)
        step = plan_write(self._model_id, key, value, view)
        if isinstance(step, Refused):
            return _result(False, key, step.held, error=step.code)
        before = view.held(key)
        if step is None:
            return _result(True, key, before, skipped="already_held")
        answer = await self._send(session, step, run)
        if answer == "nak":
            return _result(False, key, before, error="pi30_write_refused")
        self._changed = True
        return await self._confirm(session, step, answer, before, qpiri, run)

    async def _send(self, session, step: Step, run: _Run) -> str:
        """The setter, once: "ack", "nak", "garbled" or "silent"."""
        reply_s = self._reply_s(session)
        replies = 1 + READ_BACKS + (2 if step.fallback else 0)
        turn_s = run.ends_at - _now() - replies * (reply_s + READ_BACK_GAP_S)
        if turn_s <= session.late_s:
            raise _Stop("bus_busy")
        try:
            if step.modbus is not None:
                reply = await session.forward_rtu(
                    step.modbus, reply_s, turn_s=turn_s, after_late=True
                )
                _LOGGER.debug("the inverter answered %s to %s", reply.hex(" "), step.key)
                return "ack"
            reply = await session.pi30_command(step.wire, reply_s, turn_s=turn_s, after_late=True)
        except Pi30NotSent as err:
            if session.connected:
                raise _Stop("bus_busy") from err
            raise _Lost from err
        except Pi30Refused:
            return await self._send_fallback(session, step, run) if step.fallback else "nak"
        except TransactionFailed as err:
            return "garbled" if isinstance(err, Pi30Garbled) else "silent"
        return "ack" if reply.strip() == "ACK" else "garbled"

    async def _send_fallback(self, session, step: Step, run: _Run) -> str:
        """`MNCHGC`, for a current that the inverter refused and yet lists."""
        try:
            listed = (await self._ask(session, "QMCHGCR", run)).split()
            if not any(t.isdigit() and int(t) == step.value for t in listed):
                return "nak"
            reply = await self._ask(session, step.fallback, run)
        except (Pi30Refused, _Stop, _Lost):
            return "nak"  # nothing left after the refusal
        except TransactionFailed as err:
            return "garbled" if isinstance(err, Pi30Garbled) else "silent"
        return "ack" if reply.strip() == "ACK" else "garbled"

    async def _confirm(
        self, session, step: Step, answer: str, before: float, qpiri: str, run: _Run
    ) -> dict[str, Any]:
        """Only the connection that took the setter can tell what it did."""
        seen = None
        for attempt in range(READ_BACKS):
            view, reply = await self._read_back(session, step, qpiri, run, attempt)
            if reply is None:
                break
            if view is None:
                continue
            held = seen = view.held(step.key)
            if same(held, step.value):
                self._note_read_back(step, reply)
                return _result(True, step.key, held)
            if answer == "ack":
                return _result(False, step.key, held, error="pi30_not_kept")
        if answer == "garbled" and seen is not None and same(seen, before):
            return _result(False, step.key, seen, error="pi30_write_refused")
        return _result(False, step.key, error="pi30_write_unconfirmed")

    def _note_read_back(self, step: Step, reply: str) -> None:
        if self._on_read_back:
            self._on_read_back(step.read_back, reply.strip())

    async def _read_back(
        self, session, step: Step, qpiri: str, run: _Run, attempt: int
    ) -> tuple[UnitView | None, str | None]:
        """One read after a setter: no view for a lost one, and no reply when
        there is no line or no time for it."""
        await asyncio.sleep(READ_BACK_GAP_S if attempt else SETTLE_S)
        reply_s = self._reply_s(session)
        turn_s = run.ends_at - _now() - reply_s
        if not session.connected or turn_s <= 0:
            return None, None
        try:
            reply = await session.pi30_command(step.read_back, reply_s, turn_s=turn_s)
        except TransactionFailed:
            return None, ""
        # A late answer to the setter has another shape, and is not taken.
        flags = step.read_back == "QFLAG"
        view = UnitView.of(qpiri if flags else reply, reply if flags else None, session.framing)
        known = view and view.is_model(self._model_id) and view.held(step.key) is not None
        return (view if known else None), reply

    # ── a snapshot ────────────────────────────────────────────────────────
    async def read_snapshot(self) -> dict[str, str]:
        """The body of `sync-settings`, without the ids of the inverter.

        `collectorPn` is what the stick that answered told about itself.

        Raises `SnapshotFailed`. Makes way for a write.
        """
        async with self._lock:
            await self._load_refused_list()
            run = _Run(ends_at=_now() + SNAPSHOT_S, snapshot=True)
            session = self._session()
            if session is None:
                raise SnapshotFailed("the Wi-Fi stick is not connected")
            known = self._qid
            try:
                try:
                    return await self._snapshot(session, run)
                except _Lost as lost:
                    if not lost.left_out:
                        raise
                until = min(_now() + REDIAL_S, run.ends_at)
                session = await self._other_session(session, until, run)
                if session is None:
                    raise SnapshotFailed("the Wi-Fi stick did not come back")
                return await self._snapshot(session, run, qid=known)
            except (_Lost, _Stop) as err:
                raise SnapshotFailed(str(err)) from err

    async def _snapshot(self, session, run: _Run, qid: str | None = None) -> dict[str, str]:
        if await self._need_qmn(session, run) != ANERN_QMN:
            raise SnapshotFailed("not an Anern EVO")
        qpiri = await self._need(session, "QPIRI", run)
        view = UnitView.of(qpiri or "", None, session.framing)
        if view is None or not view.is_model(self._model_id):
            raise SnapshotFailed(f"the ratings are not those of {self._model_id}")
        body = {"protocol": "pi30", "qpiri": qpiri}
        for command, shaped in _SHAPES.items():
            if self._paused(command):
                continue
            reply = await self._want(session, command, run)
            if reply and shaped(reply):
                body[command.lower()] = reply
        await self._judge_charge_list(body.get("qmuchgcr"))
        if self._qid is not None:
            seen = qid_of(await self._need(session, "QID", run))
        elif self._paused("QID"):
            seen = None
        else:
            seen = qid_of(await self._want(session, "QID", run))
        if qid is not None and seen != qid:
            raise SnapshotFailed("another inverter came back in the middle")
        self._qid = seen or self._qid
        return body | {"framing": session.framing.value, "collectorPn": session.collector_pn}

    def _paused(self, command: str) -> bool:
        times, at = self._silences.get(command, (0, 0.0))
        return times >= _SILENCES_TO_DROP and _now() - at < _ASK_AGAIN_S
