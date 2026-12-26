"""Which signed LAN requests this Home Assistant has taken (svitgrid D-4234).

A signed request is good for minutes, so a copy of it must stay refused after
a restart. Each one is committed to `signed_requests.db` before anything is
sent for it, so a crash after that leaves the request used.

The answer to a `commandId` is kept too: the app's retry is then answered
after a restart as before it.

All of this run is in memory as well. When the file cannot be used (a full or
read-only disk), the memory alone decides: on an island the owner has no other
way to control the inverter, and that outweighs a copy sent after a restart.
The file is tried again later, and then gets everything the memory holds.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE

from .const import READINGS_DB_SUBDIR

_LOGGER = logging.getLogger(__name__)

NEW, USED, LOST = "new", "used", "lost"

# How long a `commandId` keeps its answer.
ANSWER_TTL_MS = 5 * 60 * 1000
# A used request is kept a day longer than needed: this clock can be set back.
_SPARE_MS = 24 * 60 * 60 * 1000
# How long a file that failed is left alone.
RETRY_S = 60
# How long another process may hold the file. Every request waits behind it.
_LOCKED_S = 3

_STARTED_MS = int(time.time() * 1000)


@dataclass
class _Memory:
    """What this run took, by the path of its file."""

    spent: dict[str, int] = field(default_factory=dict)
    answers: dict[str, tuple[int, str]] = field(default_factory=dict)
    # Something here is not in the file.
    unsaved: bool = False
    failing: bool = False
    retry_at: float = 0
    # A damaged file was replaced: what earlier runs took is not known.
    lost: bool = False


_LOCK = threading.Lock()
_MEMORY: dict[str, _Memory] = {}


def db_path(hass) -> str:
    return os.path.join(hass.config.path(READINGS_DB_SUBDIR), "signed_requests.db")


def _connect(path: str) -> sqlite3.Connection:
    # SQLite's defaults, on purpose: a commit is on the disk when it returns.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=_LOCKED_S)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS spent (id TEXT PRIMARY KEY, until_ms INTEGER)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS answers (id TEXT PRIMARY KEY, at_ms INTEGER, answer TEXT)"
        )
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _replaced(path: str, memory: _Memory, err: Exception) -> bool:
    """Whether `err` was damage, and the file is out of the way."""
    if type(err) is not sqlite3.DatabaseError:  # its subclasses are other faults
        return False
    try:
        for name in (path, f"{path}-journal"):
            if os.path.exists(name):
                os.remove(name)
    except OSError:
        return False
    _LOGGER.warning("%s was damaged (%s) and is replaced", path, err)
    memory.unsaved = memory.lost = True
    return True


def _in_file(path: str, memory: _Memory, work: Callable, default: Any) -> Any:
    """`work` on the file, or `default` when the file cannot be used."""
    if memory.failing and time.monotonic() < memory.retry_at:
        return default
    for _ in range(2):
        try:
            with closing(_connect(path)) as conn, conn:
                if memory.unsaved:
                    conn.executemany(
                        "INSERT OR IGNORE INTO spent VALUES (?, ?)", memory.spent.items()
                    )
                    conn.executemany(
                        "INSERT OR REPLACE INTO answers VALUES (?, ?, ?)",
                        [(k, at_ms, text) for k, (at_ms, text) in memory.answers.items()],
                    )
                result = work(conn)
        except (sqlite3.Error, OSError) as err:
            if _replaced(path, memory, err):
                continue
            if not memory.failing:
                _LOGGER.warning(
                    "%s cannot be used (%s): used requests are remembered until a restart only",
                    path,
                    err,
                )
            break
        if memory.failing:
            _LOGGER.info("%s can be used again", path)
        memory.unsaved = memory.failing = False
        return result
    memory.failing = True
    memory.retry_at = time.monotonic() + RETRY_S
    return default


async def _run(hass, job: Callable[[_Memory, Callable], Any]) -> Any:
    path = db_path(hass)

    def locked() -> Any:
        with _LOCK:
            memory = _MEMORY.setdefault(path, _Memory())
            return job(memory, lambda work, default: _in_file(path, memory, work, default))

    return await hass.async_add_executor_job(locked)


def storable(command_id: Any) -> bool:
    """Whether the id can be written to the file. A lone surrogate cannot, and
    in memory it would fail every later write. A nonce is signed, so it can."""
    try:
        str(command_id).encode()
    except UnicodeEncodeError:
        return False
    return True


async def async_save_memory(hass) -> None:
    """Write what only the memory holds, however recently the file failed."""

    def job(memory: _Memory, in_file) -> None:
        if memory.unsaved:
            memory.retry_at = 0
            in_file(lambda conn: None, None)

    await _run(hass, job)


def save_memory_at_stop(hass) -> None:
    """The file may work again with no request since that would have tried it."""

    async def save(_event) -> None:
        await async_save_memory(hass)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_FINAL_WRITE, save)


async def async_spend(
    hass, request_id: str, *, until_ms: int, now_ms: int, stamp_ms: float | None = None
) -> str:
    """Take a request, for good: `NEW`. `USED` when it was taken before, and
    `LOST` when it is stamped before this run and earlier runs are not known."""

    def work(conn) -> bool:
        conn.execute("DELETE FROM spent WHERE until_ms < ?", (now_ms - _SPARE_MS,))
        conn.execute("DELETE FROM answers WHERE at_ms < ?", (now_ms - ANSWER_TTL_MS,))
        row = conn.execute("INSERT OR IGNORE INTO spent VALUES (?, ?)", (request_id, until_ms))
        return row.rowcount == 1

    def job(memory: _Memory, in_file) -> str:
        for key in [k for k, until in memory.spent.items() if until < now_ms - _SPARE_MS]:
            del memory.spent[key]
        if request_id in memory.spent:
            return USED
        in_db = in_file(work, None)
        if in_db is False:
            return USED
        memory.spent[request_id] = until_ms
        memory.unsaved = memory.unsaved or in_db is None
        # A start later than now came from a clock that has been set right.
        if memory.lost and stamp_ms is not None and stamp_ms <= _STARTED_MS <= now_ms:
            return LOST
        return NEW

    return await _run(hass, job)


async def async_give_back(hass, request_id: str) -> None:
    """Undo `async_spend`, for a request that is known to have done nothing."""

    def work(conn) -> None:
        conn.execute("DELETE FROM spent WHERE id = ?", (request_id,))

    def job(memory: _Memory, in_file) -> None:
        memory.spent.pop(request_id, None)
        in_file(work, None)

    await _run(hass, job)


async def async_answer(hass, command_id: str, *, now_ms: int) -> Any | None:
    def work(conn) -> tuple[int, str] | None:
        return conn.execute(
            "SELECT at_ms, answer FROM answers WHERE id = ?", (command_id,)
        ).fetchone()

    def job(memory: _Memory, in_file) -> Any | None:
        kept = memory.answers.get(command_id) or in_file(work, None)
        if kept is None or kept[0] < now_ms - ANSWER_TTL_MS:
            return None
        return json.loads(kept[1])

    return await _run(hass, job)


async def async_keep_answer(hass, command_id: str, answer: Any, *, now_ms: int) -> None:
    """Never fails: the command has run, and its nonce is used anyway."""
    try:
        text = json.dumps(answer)
    except TypeError as err:
        _LOGGER.warning("The answer to a command is not kept: %s", err)
        return

    def work(conn) -> bool:
        conn.execute("INSERT OR REPLACE INTO answers VALUES (?, ?, ?)", (command_id, now_ms, text))
        return True

    def job(memory: _Memory, in_file) -> None:
        for key in [k for k, (at, _) in memory.answers.items() if at < now_ms - ANSWER_TTL_MS]:
            del memory.answers[key]
        memory.answers[command_id] = (now_ms, text)
        if not in_file(work, False):
            memory.unsaved = True

    await _run(hass, job)
