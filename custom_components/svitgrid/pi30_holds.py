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
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing

from .const import DOMAIN, READINGS_DB_SUBDIR
from .eybond_at.pi30_rules import Hold, ended_with

_LOGGER = logging.getLogger(__name__)

FILE_NAME = "pi30_holds.db"
RETRY_S = 60
_LOCKED_S = 3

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

    # ── the inverters ─────────────────────────────────────────────────────
    def set_place(self, inverter_id: str, place: dict) -> None:
        if self._places.get(inverter_id) != place:
            self._places[inverter_id] = place
            self._unsaved = self._unsaved or inverter_id in self._held(self._memory or {})

    def place(self, inverter_id: str) -> dict | None:
        return self._places.get(inverter_id)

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

    async def move(self, inverter_id: str, to: str) -> dict[str, Hold]:
        """The same inverter was set up again, under the id `to`. Returns the
        records for which `to` has one already: those are dropped."""
        held, left = await self.open_holds(), {}
        for family, hold in held.get(inverter_id, {}).items():
            if family in held.get(to, {}):
                left[family] = hold
                continue
            _hold, ended = await self.state(to, family)
            await self.keep(to, family, hold, ended)
        await self.drop(inverter_id)
        return left

    # ── the file ──────────────────────────────────────────────────────────
    async def _loaded(self) -> dict[_Key, _State]:
        if self._memory is None:
            if self._failing and time.monotonic() < self._retry_at:
                raise HoldsUnavailable(self._path)
            self._memory, places = await self._run(self._read_all)
            self._places = places | self._places
        return self._memory

    async def _write(self, memory: dict[_Key, _State]) -> None:
        """All that changed, in one commit."""
        places = dict(self._places)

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
                [(i, json.dumps(places[i])) for i in self._held(memory) if i in places],
            )

        await self._run(work)
        self._unsaved = False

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
    def _read_all(conn: sqlite3.Connection) -> tuple[dict[_Key, _State], dict[str, dict]]:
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
        return out, places
