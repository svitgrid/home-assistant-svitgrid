"""The owner's values that a rule or an event has replaced on an Anern EVO.

One record per inverter and family of settings, with the ids of the commands
that are over (`eybond_at/pi30_rules.py`). They must survive a restart of Home
Assistant: without them nobody gives the owner's values back (svitgrid D-3743).

When the file fails, no value may get lost without a word:

* A file that can't be read (locked, no access, a full disk) raises
  `HoldsUnavailable`. The caller then writes nothing to the inverter. The file
  is tried again after `RETRY_S`.
* A record that can't be saved before its setter raises too, and the setter
  stays unsent.
* What happened after a setter is kept in memory, and is saved with the next
  record or by `flush`. Until then the file has the record from before the
  setter, which already names the value that was sent.
* A damaged file is moved aside, never deleted, and an error is logged. The
  payloads of the API then bring the owner's values back.

It also keeps how each hold ended that no command of the cloud ended. The cloud
learns it with the readings (`ends_report`), as it does from an ED board.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from typing import Any

from .const import DOMAIN, READINGS_DB_SUBDIR
from .eybond_at.pi30_rules import FAMILIES, Hold, ended_with

_LOGGER = logging.getLogger(__name__)

FILE_NAME = "pi30_holds.db"
RETRY_S = 60
_LOCKED_S = 3
# The most ends that the cloud takes in one report.
_ENDS_MAX = 24

_Key = tuple[str, str]
_State = tuple[Hold | None, tuple[str, ...]]
_NOTHING: _State = (None, ())


def pi30_hold_store(hass) -> Pi30HoldStore:
    """The one store. A reload keeps it, with what the file has not taken yet."""
    domain = hass.data.setdefault(DOMAIN, {})
    if "pi30_holds" not in domain:
        path = os.path.join(hass.config.path(READINGS_DB_SUBDIR), FILE_NAME)
        domain["pi30_holds"] = Pi30HoldStore(path, hass)
    return domain["pi30_holds"]


class HoldsUnavailable(Exception):
    """The file can't be used now."""


def _connect(path: str) -> sqlite3.Connection:
    # SQLite's defaults, on purpose: a commit is on the disk when it returns.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=_LOCKED_S)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS holds (inverter_id TEXT, family TEXT, "
            "record TEXT, ended TEXT, PRIMARY KEY (inverter_id, family))"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS places (inverter_id TEXT PRIMARY KEY, place TEXT)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS damaged (inverter_id TEXT, family TEXT, record TEXT, "
            "PRIMARY KEY (inverter_id, family, record))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ends (inverter_id TEXT, family TEXT, report TEXT, "
            "PRIMARY KEY (inverter_id, family))"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS refused (inverter_id TEXT PRIMARY KEY, list TEXT)")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


class Pi30HoldStore:
    """One per Home Assistant. It outlives a reload of the entry."""

    def __init__(self, path: str, hass=None) -> None:
        self._path = path
        self._hass = hass
        self._lock = asyncio.Lock()
        # None until the file was read.
        self._memory: dict[_Key, _State] | None = None
        self._unsaved = False
        self._failing = False
        self._retry_at = 0.0
        # By inverter: the stick and the listener that reach it, for a hold that
        # outlives the inverter's setup. Saved beside a record.
        self._places: dict[str, dict] = {}
        # The last hold of each inverter and family that ended without a command.
        self._ends: dict[_Key, dict[str, Any]] = {}
        # By inverter: the `QMUCHGCR` that showed another model, or None once a
        # later one did not.
        self._refused: dict[str, str | None] = {}
        self._times_forgotten: Counter[str] = Counter()
        # By inverter and key: what the owner wrote while the file could not be
        # read. Here, so that a reload keeps it.
        self.unread_choices: dict[str, dict[str, tuple]] = {}

    async def state(self, inverter_id: str, family: str) -> _State:
        """The record and the ended ids. Raises `HoldsUnavailable`."""
        async with self._lock:
            memory = await self._loaded()
            return memory.get((inverter_id, family), _NOTHING)

    async def save(
        self, inverter_id: str, family: str, hold: Hold | None, ended: tuple[str, ...]
    ) -> None:
        """For a record that must be on the disk before the next step. Raises
        `HoldsUnavailable`, and nothing has changed then."""
        # Not cut in half by a reload: the disk and the memory would differ.
        await asyncio.shield(self._save(inverter_id, family, hold, ended))

    async def _save(self, inverter_id, family, hold, ended) -> None:
        async with self._lock:
            memory = await self._loaded()
            await self._write(memory | {(inverter_id, family): (hold, ended)})
            memory[inverter_id, family] = (hold, ended)

    async def keep(
        self, inverter_id: str, family: str, hold: Hold | None, ended: tuple[str, ...]
    ) -> None:
        """For what has already happened on the inverter. After `state` gave
        a record, this never fails."""
        await asyncio.shield(self._keep(inverter_id, family, hold, ended))

    async def _keep(self, inverter_id, family, hold, ended) -> None:
        async with self._lock:
            memory = await self._loaded()
            memory[inverter_id, family] = (hold, ended)
            self._unsaved = True
        await self.flush()

    async def flush(self) -> None:
        """Save what only the memory has."""
        async with self._lock:
            if self._unsaved and self._memory is not None:
                with contextlib.suppress(HoldsUnavailable):
                    await self._write(self._memory)

    # ── a unit of another model ───────────────────────────────────────────
    async def refused_list(self, inverter_id: str) -> str | None:
        """Raises `HoldsUnavailable`."""
        async with self._lock:
            await self._loaded()
            return self._refused.get(inverter_id)

    def times_forgotten(self, inverter_id: str) -> int:
        """Changes when the inverter goes: what was read before is not kept."""
        return self._times_forgotten[inverter_id]

    async def forget_refused(self, gone: Callable[[str], bool]) -> None:
        """The lists of the known inverters that went. Never fails: a file that can't be
        read now keeps its lists, and the next setup looks again."""
        async with self._lock:
            if self._memory is not None or await self._in_executor(
                lambda: os.path.exists(self._path)
            ):
                with contextlib.suppress(HoldsUnavailable):
                    await self._loaded()
            for inverter_id in {*self._places, *self._refused}:
                if gone(inverter_id):
                    self._forget_refused(inverter_id)
        await asyncio.shield(self.flush())

    def _forget_refused(self, inverter_id: str) -> None:
        self._times_forgotten[inverter_id] += 1
        if self._refused.get(inverter_id) is not None:
            self._refused[inverter_id] = None
            self._unsaved = True

    async def keep_refused_list(self, inverter_id: str, reply: str | None) -> None:
        """Never fails: what the file does not take is saved later."""
        async with self._lock:
            with contextlib.suppress(HoldsUnavailable):
                await self._loaded()
            if self._refused.get(inverter_id) == reply:
                return
            self._refused[inverter_id] = reply
            self._unsaved = True
        await asyncio.shield(self.flush())

    # ── the ends ──────────────────────────────────────────────────────────
    # Each change goes to the disk with the next record, or with `flush`.
    def note_end(self, inverter_id: str, family: str, end: dict[str, Any]) -> None:
        """How a hold ended, or why it has not yet. A try that fails like the one
        before keeps its time, so the report does not change every minute."""
        old = self._ends.get((inverter_id, family))
        if old and not (old["ok"] or end["ok"]) and old["cmdId"] == end["cmdId"]:
            end = {k: v for k, v in end.items() if k != "at"} | {
                k: v for k, v in old.items() if k == "at"
            }
        if old != end:
            self._ends[inverter_id, family] = end
            self._unsaved = True

    def clear_failed_end(self, inverter_id: str, family: str) -> None:
        """A command took the hold over or ended it: nothing is wrong now."""
        end = self._ends.get((inverter_id, family))
        if end is not None and not end["ok"]:
            del self._ends[inverter_id, family]
            self._unsaved = True

    def forget_ends(self, gone: Callable[[str], bool]) -> None:
        """Those of the inverters that this Home Assistant does not read now."""
        for key in [key for key in self._ends if gone(key[0])]:
            del self._ends[key]
            self._unsaved = True

    def ends_report(self, inverter_ids: Iterable[str]) -> dict[str, Any] | None:
        """`lastLocalRevert` of an ED board: one end, with the others in `more`.
        A state, not an event: it is sent until a later hold ends."""
        keys = [(i, family.name) for i in inverter_ids for family in FAMILIES]
        ends = [self._ends[key] for key in keys if key in self._ends][:_ENDS_MAX]
        if not ends:
            return None
        return ends[0] | ({"more": ends[1:]} if len(ends) > 1 else {})

    # ── the inverters ─────────────────────────────────────────────────────
    def set_place(self, inverter_id: str, place: dict) -> None:
        if self._places.get(inverter_id) != place:
            self._places[inverter_id] = place
            on_record = {*self._held(self._memory or {}), *self._refused_now()}
            self._unsaved = self._unsaved or inverter_id in on_record

    def place(self, inverter_id: str) -> dict | None:
        return self._places.get(inverter_id)

    def note_bms(self, inverter_id: str, family: str, cmd_id: str, keys: list[str]) -> None:
        """The settings that the battery's BMS had at the last try to give this
        hold back. Beside the record, whose form an ED board shares."""
        place = self._places.get(inverter_id)
        if place is not None and self.bms_keys(inverter_id, family, cmd_id) != keys:
            on_bms = place.get("onBms", {}) | {family: [cmd_id, keys]}
            self.set_place(inverter_id, place | {"onBms": on_bms})

    def bms_keys(self, inverter_id: str, family: str, cmd_id: str) -> list[str]:
        of_hold, keys = (self.place(inverter_id) or {}).get("onBms", {}).get(family, (None, []))
        return keys if of_hold == cmd_id else []

    async def open_holds(self) -> dict[str, dict[str, Hold]]:
        """Each record, by inverter and family. Raises `HoldsUnavailable`. Makes
        no file: most stations have no Anern."""
        async with self._lock:
            if self._memory is None and not await self._in_executor(
                lambda: os.path.exists(self._path)
            ):
                return {}
            return self._held(await self._loaded())

    @staticmethod
    def _held(memory: dict[_Key, _State]) -> dict[str, dict[str, Hold]]:
        out: dict[str, dict[str, Hold]] = {}
        for (inverter_id, family), (hold, _ended) in memory.items():
            if hold is not None:
                out.setdefault(inverter_id, {})[family] = hold
        return out

    async def drop(self, inverter_id: str) -> None:
        """Nobody here gives these values back any more."""
        for family, hold in (await self.open_holds()).get(inverter_id, {}).items():
            _hold, ended = await self.state(inverter_id, family)
            await self.keep(inverter_id, family, None, ended_with(ended, hold.cmd_id))
        self._times_forgotten[inverter_id] += 1  # also when it is not known here
        await self.forget_refused(lambda i: i == inverter_id)

    async def move(self, inverter_id: str, to: str) -> dict[str, Hold]:
        """The same inverter was set up again, under the id `to`. Returns the
        records for which `to` has one already: those are dropped."""
        held, left = await self.open_holds(), {}
        for family, hold in held.get(inverter_id, {}).items():
            if family in held.get(to, {}):
                left[family] = hold
                continue
            _hold, ended = await self.state(to, family)
            if note := (self.place(inverter_id) or {}).get("onBms", {}).get(family):
                place = self.place(to) or {}  # the setup adds the rest
                on_bms = place.get("onBms", {}) | {family: note}
                self.set_place(to, place | {"onBms": on_bms})
            await self.keep(to, family, hold, ended)
        await self.drop(inverter_id)
        return left

    # ── the file ──────────────────────────────────────────────────────────
    async def _loaded(self) -> dict[_Key, _State]:
        if self._memory is None:
            if self._failing and time.monotonic() < self._retry_at:
                raise HoldsUnavailable(self._path)
            self._memory, places, ends, refused = await self._run(self._read_all)
            self._refused = refused | self._refused
            self._places = places | self._places
            self._ends = ends | self._ends
        return self._memory

    def _refused_now(self) -> dict[str, str]:
        return {i: reply for i, reply in self._refused.items() if reply is not None}

    async def _write(self, memory: dict[_Key, _State]) -> None:
        """All that changed, in one commit."""
        places, ends = dict(self._places), dict(self._ends)
        refused = self._refused_now()

        def work(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "INSERT OR REPLACE INTO holds VALUES (?, ?, ?, ?)",
                [
                    (*key, json.dumps(hold and hold.to_json()), json.dumps(ended))
                    for key, (hold, ended) in memory.items()
                ],
            )
            conn.executemany(
                "INSERT OR REPLACE INTO places VALUES (?, ?)",
                [
                    (i, json.dumps(places[i]))
                    for i in {*self._held(memory), *(i for i, _family in ends), *refused}
                    if i in places
                ],
            )
            conn.execute("DELETE FROM ends")
            conn.executemany(
                "INSERT INTO ends VALUES (?, ?, ?)",
                [(*key, json.dumps(end)) for key, end in ends.items()],
            )
            conn.execute("DELETE FROM refused")
            conn.executemany("INSERT INTO refused VALUES (?, ?)", refused.items())

        await self._run(work)
        self._unsaved = ends != self._ends  # one may have come meanwhile

    async def _run(self, work: Callable[[sqlite3.Connection], object]):
        def job():
            for last in (False, True):
                try:
                    with closing(_connect(self._path)) as conn, conn:
                        return work(conn)
                except (sqlite3.Error, OSError) as err:
                    if last or not self._moved_aside(err):
                        raise

        try:
            result = await self._in_executor(job)
        except (sqlite3.Error, OSError) as err:
            if not self._failing:
                _LOGGER.error(
                    "%s cannot be used (%s): rules and events of an Anern wait until it can",
                    self._path,
                    err,
                )
            self._failing, self._retry_at = True, time.monotonic() + RETRY_S
            raise HoldsUnavailable(self._path) from err
        if self._failing:
            _LOGGER.info("%s can be used again", self._path)
        self._failing = False
        return result

    async def _in_executor(self, job: Callable[[], object]):
        if self._hass is not None:
            return await self._hass.async_add_executor_job(job)
        return await asyncio.get_running_loop().run_in_executor(None, job)

    def _moved_aside(self, err: Exception) -> bool:
        """Whether `err` was damage, and the file is out of the way."""
        if type(err) is not sqlite3.DatabaseError:  # its subclasses are other faults
            return False
        aside = f"{self._path}.damaged-{int(time.time())}"
        try:
            os.replace(self._path, aside)
            if os.path.exists(f"{self._path}-journal"):
                os.replace(f"{self._path}-journal", f"{aside}-journal")
        except OSError:
            return False
        _LOGGER.error(
            "%s was damaged (%s) and is now %s. The owner's values that events had "
            "replaced come from the Svitgrid cloud from now on",
            self._path,
            err,
            aside,
        )
        return True

    @staticmethod
    def _read_all(
        conn: sqlite3.Connection,
    ) -> tuple[dict[_Key, _State], dict[str, dict], dict[_Key, dict], dict[str, str]]:
        out: dict[_Key, _State] = {}
        for inverter_id, family, record, ended in conn.execute("SELECT * FROM holds"):
            try:
                raw, ids = json.loads(record), json.loads(ended)
                hold = Hold.of_json(raw) if raw is not None else None
                out[inverter_id, family] = (hold, tuple(str(cmd_id) for cmd_id in ids))
            except (ValueError, KeyError, TypeError, AttributeError) as err:
                _LOGGER.error(
                    "The saved %s of inverter %s is damaged (%r): %s",
                    family,
                    inverter_id,
                    err,
                    record,
                )
                with contextlib.suppress(sqlite3.Error):  # the next record replaces it
                    conn.execute(
                        "INSERT OR IGNORE INTO damaged VALUES (?, ?, ?)",
                        (inverter_id, family, record),
                    )
        places = {}
        for inverter_id, text in conn.execute("SELECT * FROM places"):
            with contextlib.suppress(ValueError):
                places[inverter_id] = json.loads(text)
        ends = {}
        for inverter_id, family, text in conn.execute("SELECT * FROM ends"):
            with contextlib.suppress(ValueError):
                ends[inverter_id, family] = json.loads(text)
        refused = dict(conn.execute("SELECT * FROM refused").fetchall())
        return out, places, ends, refused
