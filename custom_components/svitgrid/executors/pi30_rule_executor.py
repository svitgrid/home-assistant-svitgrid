"""Rules and events on an Anern EVO behind its Wi-Fi stick (svitgrid D-3743).

The Svitgrid cloud decides when a rule runs. This executor carries out its
signed commands, keeps the owner's values while a rule holds a setting, and
gives them back at the deadline without the cloud. `pi30_rules.py` says what to
write, `pi30_holds.py` keeps the record, and the line, its retries and its lock
are those of a write by the owner (`pi30_stick_executor.py`).

The order inside a command is what makes it safe: the record of a key is on
the disk before its setter leaves, a setter leaves once, and only a read-back
counts as success.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

from ..eybond_at.pi30_identity import is_another_by_charge_list
from ..eybond_at.pi30_line import is_zero_qid, qid_of
from ..eybond_at.pi30_rules import (
    FAMILIES,
    FAMILY_BY_NAME,
    Family,
    Hold,
    PayloadRefused,
    Row,
    SetCommand,
    SetPlan,
    SetRefused,
    Tries,
    after_owner_write,
    answer_of,
    check_end,
    check_restore,
    ended_with,
    family_of_command,
    family_of_key,
    named_id,
    plan_restore,
    plan_set,
    read_restore,
    read_set,
    refused_restore,
    stays_in_order,
)
from ..eybond_at.pi30_settings import ANERN_QMN, UnitView, bms_refusal, same, step_for
from ..pi30_holds import HoldsUnavailable, Pi30HoldStore
from .pi30_stick_executor import (
    READ_BACKS,
    RETURN_S,
    WAITS_S,
    Pi30StickExecutor,
    _Lost,
    _now,
    _plain,
    _Run,
    _Stop,
    _Unreached,
)

_LOGGER = logging.getLogger(__name__)

# Two setters and the way back of the first one, each with its read-backs. No
# app waits for a rule, as it does for the owner's write.
RULE_S = 180.0
# How often the deadlines are looked at.
CHECK_S = 60.0
# How often an error that stays is told again.
TELL_AGAIN_S = 86400.0
# Before this the clock of Home Assistant was never set (2025-01-01).
_CLOCK_SET_MS = 1735689600_000

OK, REFUSED, NOT_KEPT, UNKNOWN = "ok", "refused", "not_kept", "unknown"
_CODES = {REFUSED: "pi30_write_refused", NOT_KEPT: "pi30_not_kept"}


def wall_clock_ms() -> int | None:
    now_ms = int(time.time() * 1000)
    return now_ms if now_ms >= _CLOCK_SET_MS else None


class _OtherUnit(_Stop):
    """Another inverter answers on this stick."""

    def __init__(self) -> None:
        super().__init__("pi30_identity_changed")


class _NotSent(Exception):
    """A later setter of a command could not leave. The text is the code."""


@dataclass
class _Set:
    """One set, over all of its tries."""

    command: SetCommand
    own_id: str
    run: _Run
    dropped: str | None = None


@dataclass
class _Written:
    """What the setters of a set did. With no `code`, all of them worked."""

    unit: UnitView
    record: Hold
    code: str | None = None
    key: str | None = None
    held: float | None = None
    # `unit` is what the inverter holds, and not only what it held before.
    known: bool = True


def _settings(family: Family, unit: UnitView) -> dict[str, float | int | None]:
    return {key: _plain(unit.held(key)) for key in family.keys}


def _done(family: Family, unit: UnitView, **more) -> dict[str, Any]:
    return {"ok": True, "settings": _settings(family, unit), **more}


def _failed(
    family: Family, code: str, key: str, unit: UnitView | None, held: float | None
) -> dict[str, Any]:
    parts = {"ok": False, "error": code, "key": key}
    if held is not None:
        parts["held"] = _plain(held)
    return parts | {"settings": _settings(family, unit)} if unit is not None else parts


class Pi30RuleExecutor(Pi30StickExecutor):
    """The owner's writes, and the signed commands of the cloud's rules."""

    def __init__(
        self,
        *,
        inverter_id: str,
        holds: Pi30HoldStore,
        now_ms: Callable[[], int | None],
        on_deadline: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        on_back: Callable[[str, Iterable[str]], None] = lambda _cmd_id, _keys: None,
        on_lost: Callable[[Family, Hold], None] = lambda _family, _hold: None,
        on_bms: Callable[[Hold, list[str]], None] = lambda _hold, _keys: None,
        **stick,
    ) -> None:
        super().__init__(**stick)
        self.inverter_id = inverter_id
        self._holds = holds
        # The wall clock, or None while it is not set.
        self._now_ms = now_ms
        self._on_deadline = on_deadline
        # The hold of this command id owes nothing more for these keys.
        self._on_back = on_back
        # Another inverter answers, so nobody gives the values of this hold back.
        self._on_lost = on_lost
        # Which settings of this hold the battery's BMS has, at each try.
        self._on_bms = on_bms
        self.tries: dict[str, Tries] = {}
        # The station was deleted: every hold is due, one that a rule is about
        # to begin too.
        self.leaving = False
        self.rules_at_work = 0
        self._refused_list_loaded = False
        self._times_forgotten = holds.times_forgotten(inverter_id)
        # By family: the hold and the error that was told last, and when.
        self._told_errors: dict[str, tuple[tuple, float]] = {}

    # ── the commands ──────────────────────────────────────────────────────
    async def dispatch_rule(
        self, cmd_id: str, command: str, payload: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]:
        """Whether a signed command of the cloud succeeded, and its answer."""
        parts = await self.run_rule(cmd_id, command, payload)
        return parts["ok"], answer_of(command, parts)

    async def run_rule(self, cmd_id: str, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        """The result, in the parts that the contract names."""
        family = family_of_command(command)
        is_set = command == family.set_command

        async def work() -> dict[str, Any]:
            if is_set:
                parts = await self._set(family, cmd_id, payload)
            else:
                parts = await self._restore(family, payload)
            if parts["ok"] and (is_set or (await self._state(family))[0] is None):
                self._holds.clear_failed_end(self.inverter_id, family.name)
                await self._holds.flush()
            return parts

        self.rules_at_work += 1
        try:
            parts = await self._in_turn(work)
        finally:
            self.rules_at_work -= 1
        self._log(command, parts)
        return parts

    async def check_deadlines(self) -> None:
        """Give back what is due. Runs every minute, and once at the start."""
        for family in FAMILIES:
            try:
                hold, _ended = await self._holds.state(self.inverter_id, family.name)
                parts = await self.check_deadline(family.name)
                if parts is not None:
                    await self._tell(family, hold.cmd_id if hold else None, parts)
            except HoldsUnavailable:
                continue
            except Exception:  # noqa: BLE001 - the other families have deadlines too
                _LOGGER.exception("The deadline of %s could not be checked", family.name)
        await self._holds.flush()

    async def _tell(self, family: Family, cmd_id: str | None, parts: dict[str, Any]) -> None:
        # A stick that stays away fails every minute, and is told once a day.
        what = (cmd_id, parts.get("error"))
        if not parts["ok"]:
            told, at = self._told_errors.get(family.name, (None, 0.0))
            if told == what and _now() - at < TELL_AGAIN_S:
                return
            if told == what:
                _LOGGER.error(
                    "The owner's %s on stick %s is still not given back: %s",
                    family.name,
                    self.pn,
                    what[1],
                )
        self._told_errors[family.name] = (what, _now())
        self._log(f"the deadline of {family.name}", parts)
        if self._on_deadline is not None:
            await self._on_deadline(family.restore_command, parts)

    async def give_back(self) -> None:
        """Every value of the owner now, before this inverter leaves the setup.
        What does not work stays on record, and is due."""
        for family in FAMILIES:
            try:
                hold, _ended = await self._holds.state(self.inverter_id, family.name)
                if hold is None:
                    continue
                parts = await self._in_turn(lambda f=family: self._deadline(f, at_once=True))
                if parts is not None:
                    await self._tell(family, hold.cmd_id, parts)
            except HoldsUnavailable:
                continue
            except Exception:  # noqa: BLE001 - as above
                _LOGGER.exception("The owner's %s could not be given back", family.name)

    async def check_deadline(self, family_name: str) -> dict[str, Any] | None:
        """The result of a try, or None when there was nothing to do."""
        family = FAMILY_BY_NAME[family_name]
        try:
            # Only a look: a command may be at work on this record.
            hold, _ended = await self._holds.state(self.inverter_id, family.name)
        except HoldsUnavailable:
            return None
        if hold is None or not self._is_due(hold):
            return None
        return await self._in_turn(lambda: self._deadline(family))

    async def _in_turn(self, work) -> dict[str, Any] | None:
        with self.writes.running():
            return await self._work_in_turn(work)

    async def _work_in_turn(self, work) -> dict[str, Any] | None:
        # The one before it may wait for the stick first. No app waits for a rule.
        if not await self._take_turn(WAITS_S + RETURN_S):
            return {"ok": False, "error": "bus_busy"}
        try:
            return await work()
        except (PayloadRefused, _Unreached, _Stop) as err:
            return {"ok": False, "error": str(err)}
        except HoldsUnavailable:
            # Nothing was sent: the owner's value could not be kept.
            return {"ok": False, "error": "bus_busy"}
        finally:
            self._end_turn()

    @property
    def pn(self) -> str:
        return self._pn

    def _log(self, what: str, parts: dict[str, Any]) -> None:
        _LOGGER.info(
            "%s on stick %s: %s",
            what,
            self._pn,
            parts.get("error") or parts.get("skipped") or "written and read back",
        )

    # ── the record ────────────────────────────────────────────────────────
    async def _state(self, family: Family) -> tuple[Hold | None, tuple[str, ...]]:
        hold, ended = await self._holds.state(self.inverter_id, family.name)
        for key in family.keys:
            if choice := self._holds.unread_choices.get(self.inverter_id, {}).pop(key, None):
                hold = await self._take_owner_write(family, hold, ended, key, *choice)
        return hold, ended

    async def _keep(self, family: Family, hold: Hold | None, ended: tuple[str, ...]) -> None:
        await self._holds.keep(self.inverter_id, family.name, hold, ended)

    async def _load_refused_list(self) -> None:
        if self._refused_list_loaded:
            return
        try:
            kept = await self._holds.refused_list(self.inverter_id)
        except HoldsUnavailable:
            return
        self._refused_list_loaded = True
        # The model may have changed since then, so the list is judged again.
        if self._refused_list is None and is_another_by_charge_list(self._model_id, kept):
            self._refused_list = kept

    async def _keep_refused_list(self, reply: str | None) -> None:
        await super()._keep_refused_list(reply)
        # From now on what this run saw counts, and not the file.
        self._refused_list_loaded = True
        # An inverter that went leaves no list, and a read may still run.
        if self._holds.times_forgotten(self.inverter_id) == self._times_forgotten:
            await self._holds.keep_refused_list(self.inverter_id, reply)

    async def _after_owner_write(self, key, result: dict[str, Any]) -> None:
        """The owner's own write, `already_held` included, moves the saved value."""
        family = family_of_key(key)
        if family is None or not result["ok"] or self._last_read is None:
            return
        try:
            hold, ended = await self._state(family)
        except HoldsUnavailable:
            choices = self._holds.unread_choices.setdefault(self.inverter_id, {})
            choices[key] = (result["held"], self._last_read, self._qid)
            return
        after = await self._take_owner_write(
            family, hold, ended, key, result["held"], self._last_read, self._qid
        )
        if after is not hold:
            result["windowCmdId"] = after.cmd_id

    async def _take_owner_write(self, family, hold, ended, key, value, unit, qid) -> Hold | None:
        if hold is None or key not in hold.rows:
            return hold
        if hold.qid and qid and hold.qid != qid:
            return hold  # the record is of the inverter that was here before
        hold = after_owner_write(hold, key, value, unit)
        await self._keep(family, hold, ended)
        return hold

    # ── the line ──────────────────────────────────────────────────────────
    async def _read_for_rule(
        self, session, run: _Run, known_qid: str | None
    ) -> tuple[UnitView, str | None]:
        """The inverter and its QID. The record says which one it must be, not
        what this run of Home Assistant has seen: a new inverter starts fresh."""
        qmn = await self._need_qmn(session, run)
        if qmn is None:
            raise _Stop("pi30_not_read")
        if qmn != ANERN_QMN:
            raise _OtherUnit
        qpiri = await self._need(session, "QPIRI", run)
        view = UnitView.of(qpiri or "", None, session.framing)
        if view is None:
            raise _Stop("pi30_not_read")
        if not view.is_model(self._model_id):
            if view.names_an_evo():
                raise _OtherUnit
            # Such as the zeros of an inverter that is still starting. A hold
            # ends only on proof of another one, so this is tried again.
            raise _Stop("pi30_not_read")
        qflag = await self._want(session, "QFLAG", run)
        if known_qid is not None:
            qid = await self._need(session, "QID", run)
            if is_zero_qid(qid):
                raise _Stop("pi30_not_read")
        elif self._leaves_qid_unanswered():
            qid = None
        else:
            qid = await self._want(session, "QID", run)
        return UnitView.of(qpiri, qflag, session.framing), qid_of(qid)

    async def _write_key(
        self, session, key: str, value: float, run: _Run
    ) -> tuple[str, UnitView | None]:
        """One setter: what it did, and the last read after it. Raises `_Lost`
        or `_Stop` when it did not leave."""
        step = step_for(key, value)
        answer = await self._send(session, step, run)
        run.sent = True
        if answer == "nak":
            return REFUSED, None
        self._changed = True
        # Another value proves something only when every reply came whole.
        clean, seen = answer == "ack", None
        for attempt in range(READ_BACKS):
            view, reply = await self._read_back(session, step, "", run, attempt)
            if reply is None:
                break
            if view is None:
                clean = False
                continue
            seen = view
            self._note_read_back(step, reply)
            if same(view.held(key), value):
                return OK, view
            if clean:
                return NOT_KEPT, view
        return UNKNOWN, seen

    async def _write_next(self, session, key: str, value: float, run: _Run):
        """`_write_key`, for a command that has sent a setter or not. Once one
        has left, the command may not start again."""
        try:
            return await self._write_key(session, key, value, run)
        except (_Lost, _Stop) as err:
            if not run.sent:
                raise
            code = str(err) if isinstance(err, _Stop) else "pi30_stick_offline"
            raise _NotSent(code) from err

    # ── a set ─────────────────────────────────────────────────────────────
    async def _set(self, family: Family, own_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        hold, ended = await self._state(family)
        if own_id in ended:
            return {"ok": False, "skipped": "superseded"}
        # Never in a restore: the owner's values go back to any inverter that
        # passes for the one of the record.
        await self._refuse_another_unit()
        read_told = hold is None and named_id(payload) not in ended
        command = read_set(family, payload, self._now_ms(), read_told=read_told)
        job = _Set(command, own_id, _Run(ends_at=_now() + RULE_S))
        parts = await self._over_tries(
            lambda session: self._try_set(session, job), job.run, _now() + WAITS_S
        )
        return parts | {"dropped": job.dropped} if job.dropped else parts

    async def _try_set(self, session, job: _Set) -> dict[str, Any]:
        command, own_id = job.command, job.own_id
        family = command.family
        hold, ended = await self._state(family)
        unit, qid = await self._read_for_rule(session, job.run, hold and hold.qid)
        if hold is not None and hold.qid and qid and hold.qid != qid:
            job.dropped = hold.cmd_id
            self._on_lost(family, hold)
            hold, ended = None, ended_with(ended, hold.cmd_id)
            await self._keep(family, hold, ended)
            if own_id in ended:
                return {"ok": False, "skipped": "superseded"}
        if hold is not None and hold.cmd_id == own_id:
            return self._again(command, hold, unit)

        told = replace(command.told, qid=qid) if hold is None and command.told else None
        base = hold or told
        plan = plan_set(self._model_id, command, base, unit)
        if isinstance(plan, SetRefused):
            return _failed(family, plan.code, plan.key, unit, unit.held(plan.key))
        prev = {key: row.prior for key, row in plan.rows.items()}
        if base is None and not plan.steps:
            return _done(family, unit, skipped="already_held", prev=prev)
        # The end may have passed while the set waited for its turn or the stick.
        check_end(command.revert_at_ms, self._now_ms())

        empty = base or Hold(own_id, command.revert_at_ms, {}, qid)
        written = await self._write_set(session, job, plan, hold, empty, unit, ended)
        unit = written.unit
        if written.code is not None:
            kept = written.record if written.record.rows else None
            if kept is None or kept.cmd_id != own_id:
                ended = ended_with(ended, own_id)
            await self._keep(family, kept, ended)
            parts = _failed(
                family, written.code, written.key, unit if written.known else None, written.held
            )
            return parts | {"prev": prev, "partial": True} if kept else parts
        rows = {
            key: replace(row, written=(command.values[key],))
            for key, row in plan.rows.items()
            if key in plan.steps or (base is not None and key in base.rows)
        }
        after = Hold(own_id, command.revert_at_ms, rows, qid or (base.qid if base else None))
        over = base.cmd_id if base is not None and base.cmd_id != own_id else None
        await self._settle(family, after, ended_with(ended, over) if over else ended, job.run)
        if hold is not None and over:  # its values are now for this event to give back
            self._on_back(over, family.keys)
        skipped = {} if plan.steps else {"skipped": "already_held"}
        return _done(family, unit, prev=prev, **skipped)

    async def _settle(self, family, hold, ended, run: _Run) -> None:
        """The record at the end of a set. With nothing sent it must be on the
        disk, or the set fails."""
        if run.sent:
            await self._keep(family, hold, ended)
        else:
            await self._holds.save(self.inverter_id, family.name, hold, ended)

    def _again(self, command: SetCommand, hold: Hold, unit: UnitView) -> dict[str, Any]:
        """The same command id: an earlier answer got lost. An id runs once."""
        prev = {k: hold.rows[k].prior if k in hold.rows else unit.held(k) for k in command.values}
        for key, value in command.values.items():
            if not same(unit.held(key), value):
                code = "pi30_write_unconfirmed"
                return _failed(command.family, code, key, unit, unit.held(key)) | {"prev": prev}
        return _done(command.family, unit, skipped="already_held", prev=prev)

    async def _write_set(
        self, session, job: _Set, plan: SetPlan, hold, empty: Hold, unit: UnitView, ended
    ) -> _Written:
        """The setters of a set, each with its row on the disk first. `hold` is
        the record that the host had, and `empty` the one to add rows to."""
        family, values, start = job.command.family, job.command.values, unit
        record = empty
        for key in plan.steps:
            before = record
            row = plan.rows[key].after(unit.held(key), values[key])
            record = record.with_marks(plan.rows).with_row(key, row)
            try:
                await self._save(family, record, ended, job.run)
                outcome, seen = await self._write_next(session, key, values[key], job.run)
            except _NotSent as err:
                return _Written(unit, before, str(err), key, unit.held(key))
            except (_Lost, _Stop):
                await self._keep(family, hold, ended)
                raise
            known, unit = seen is not None, seen or unit
            if outcome == OK:
                record = record.with_row(key, replace(row, written=(values[key],)))
                continue
            if outcome == UNKNOWN:
                return _Written(unit, record, "pi30_write_unconfirmed", key, None, known)
            return await self._way_back(
                session, job, plan, empty, record, start, unit, ended, _CODES[outcome], key
            )
        return _Written(unit, record)

    async def _save(self, family, record: Hold, ended, run: _Run) -> None:
        try:
            await self._holds.save(self.inverter_id, family.name, record, ended)
        except HoldsUnavailable as err:
            if not run.sent:
                raise
            raise _NotSent("bus_busy") from err

    async def _way_back(
        self, session, job: _Set, plan: SetPlan, empty: Hold, record: Hold, start, unit, ended,
        code: str, failed: str,
    ) -> _Written:  # fmt: skip
        """After a refusal, each changed key gets what it held at the start, the
        last one first, once each. What does not come back stays on record."""
        family, held = job.command.family, unit.held(failed)
        still: dict[str, Row] = {}
        lost = None
        known = True
        for key in reversed(plan.steps[: plan.steps.index(failed) + 1]):
            back, row = start.held(key), plan.rows[key]
            if same(unit.held(key), back):
                continue
            still[key] = row.after(unit.held(key))
            if lost is not None:
                continue
            both = row.after(unit.held(key), back)
            record = record.with_row(key, both)
            try:
                await self._save(family, record, ended, job.run)
                outcome, seen = await self._write_next(session, key, back, job.run)
            except _NotSent:
                continue
            unit = seen or unit
            if outcome == UNKNOWN:
                lost, still[key], known = key, both, seen is not None
            elif outcome == OK:
                del still[key]
            else:
                still[key] = row.after(unit.held(key))
        if still:
            empty = empty.with_marks(plan.rows)
        for key, row in still.items():
            # A key that landed on the owner's value has nothing of the event.
            empty = empty.with_row(
                key, row if row.written else replace(row, written=(start.held(key),))
            )
        if lost is not None:
            return _Written(unit, empty, "pi30_write_unconfirmed", lost, None, known)
        return _Written(unit, empty, code, failed, held)

    # ── a restore ─────────────────────────────────────────────────────────
    async def _restore(self, family: Family, payload: dict[str, Any]) -> dict[str, Any]:
        hold, ended = await self._state(family)
        named = named_id(payload)
        if named in ended:
            return {"ok": True, "skipped": "superseded"}
        check_restore(family, payload)
        if hold is not None and named is not None and named != hold.cmd_id:
            return {"ok": True, "skipped": "superseded"}
        told = read_restore(family, payload) if hold is None else {}
        run = _Run(ends_at=_now() + RULE_S)
        return await self._over_tries(
            lambda session: self._try_restore(session, family, run, named, told),
            run,
            _now() + WAITS_S,
        )

    def _is_due(self, hold: Hold) -> bool:
        now_ms = self._now_ms()
        return self.leaving or hold.reached or now_ms is None or now_ms >= hold.revert_at_ms

    async def _deadline(self, family: Family, *, at_once: bool = False) -> dict[str, Any] | None:
        hold, ended = await self._state(family)
        if hold is None or not (at_once or self._is_due(hold)):
            return None
        if (at_once or self._now_ms() is not None) and not hold.reached:
            hold = replace(hold, reached=True)
            await self._keep(family, hold, ended)
        tries = self.tries.get(family.name)
        if tries is not None and tries.cmd_id != hold.cmd_id:
            tries = None
        if tries is not None and tries.too_soon(_now()) and not at_once:
            return None
        run = _Run(ends_at=_now() + RULE_S)
        try:
            parts = await self._over_tries(
                lambda session: self._try_restore(session, family, run, None, {}, by_itself=True),
                run,
                _now() + WAITS_S,
                wait_for_stick=False,  # the next check is a minute away
            )
            if not parts["ok"]:
                self._note_end(family, hold, parts)
            return parts
        except (_Unreached, _Stop) as err:
            self._note_end(family, hold, {"ok": False, "error": str(err)})
            raise
        finally:
            if run.sent:
                now = _now()
                self.tries[family.name] = Tries(hold.cmd_id, tries.first if tries else now, now)

    def _note_end(self, family: Family, hold: Hold, parts: dict[str, Any]) -> None:
        """For the cloud, which gets no answer when no command ended the hold."""
        now_ms = self._now_ms()
        end = {"at": now_ms // 1000} if now_ms is not None else {}
        end |= {"cmdId": hold.cmd_id, "ok": parts["ok"], "action": family.action}
        end |= {name: parts[name] for name in ("error", "left") if name in parts}
        self._holds.note_end(self.inverter_id, family.name, end)

    async def _try_restore(
        self,
        session,
        family: Family,
        run: _Run,
        named: str | None,
        told: dict[str, Row],
        *,
        by_itself: bool = False,
    ) -> dict[str, Any]:
        hold, ended = await self._state(family)
        over = ended_with(ended, hold.cmd_id if hold is not None else named)
        try:
            unit, qid = await self._read_for_rule(session, run, hold and hold.qid)
            if hold is not None and hold.qid and qid and hold.qid != qid:
                raise _OtherUnit
        except _OtherUnit:
            if hold is not None:  # its values belong to the inverter that left
                self._on_lost(family, hold)
                await self._keep(family, None, over)
            raise
        if hold is not None:
            on_bms = [key for key in hold.rows if bms_refusal(self._model_id, key, unit)]
            self._holds.note_bms(self.inverter_id, family.name, hold.cmd_id, on_bms)
            self._on_bms(hold, on_bms)
        rows = hold.rows if hold is not None else told
        if hold is None and (refused := refused_restore(self._model_id, rows, unit)):
            return _failed(family, refused.code, refused.key, unit, unit.held(refused.key))

        plan = plan_restore(rows, unit)
        open_rows = {key: rows[key] for key in (*plan.steps, *plan.left)}
        failure = None
        for key in plan.steps:
            row = rows[key]
            if failure is not None and not stays_in_order(unit, key, row.prior):
                continue
            try:
                outcome, seen = await self._write_next(session, key, row.prior, run)
            except _NotSent as err:
                failure = failure or _failed(family, str(err), key, unit, unit.held(key))
                break
            unit = seen or unit
            if outcome == OK:
                del open_rows[key]
                if hold is not None:
                    await self._keep(family, replace(hold, rows=dict(open_rows)), ended)
                continue
            if outcome == UNKNOWN:
                failure = _failed(family, "pi30_write_unconfirmed", key, seen, None)
                break
            if not row.wrote(unit.held(key)):  # what our setter made of it
                open_rows[key] = replace(row, written=(unit.held(key),))
            failure = failure or _failed(family, _CODES[outcome], key, unit, unit.held(key))

        if failure is not None:
            if hold is not None:
                await self._keep(family, replace(hold, rows=open_rows), ended)
            if failure.get("settings"):
                failure["settings"] = _settings(family, unit)
            return failure | {"partial": len(open_rows) < len(rows)}
        parts = _done(family, unit)
        if not plan.steps:
            parts["skipped"] = "already_held" if plan.all_back else "superseded"
        if plan.left:
            parts["left"] = {key: _plain(unit.held(key)) for key in plan.left}
        if by_itself and hold is not None:
            self._note_end(family, hold, parts)  # saved with the end of the hold
        await self._keep(family, None, over)
        if over_id := hold.cmd_id if hold is not None else named:
            self._on_back(over_id, [key for key in family.keys if key not in plan.left])
        return parts


async def check_deadlines_safely(executor: Pi30RuleExecutor) -> None:
    try:
        await executor.check_deadlines()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("The deadlines of an Anern could not be checked")


async def run_deadline_loop(
    hass,
    executors: list[Pi30RuleExecutor],
    is_over: Callable[[], Awaitable[bool]] | None = None,
    wake: asyncio.Event | None = None,
) -> None:
    """Gives back what a rule left on an Anern, with or without the cloud. A
    stick that is not here yet at the start is tried a minute later."""
    while not hass.is_stopping:
        await asyncio.gather(*map(check_deadlines_safely, executors))
        try:
            if is_over is not None and await is_over():
                return
        except Exception:  # noqa: BLE001 - the deadlines go on
            _LOGGER.exception("Whether the stick of an Anern may go could not be told")
        if wake is None:
            await asyncio.sleep(CHECK_S)
            continue
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CHECK_S):
                await wake.wait()
        wake.clear()
