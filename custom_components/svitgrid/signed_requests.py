"""Which signed LAN requests this Home Assistant has taken (svitgrid D-4234).

A signed request is good for minutes, so a copy of it must stay refused after
a restart. Each one is committed to `signed_requests.db` before anything is
sent for it, and `INSERT` itself is the check. So nothing has to be loaded
first, and a crash after it leaves the request spent.

The answer to a `commandId` is kept too: the app's retry is then answered
after a restart as before it.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from contextlib import closing
from typing import Any

from .const import READINGS_DB_SUBDIR

_LOGGER = logging.getLogger(__name__)

# How long a `commandId` keeps its answer.
ANSWER_TTL_MS = 5 * 60 * 1000
# Rows are kept a day longer than they are needed: this clock can be set back.
_SPARE_MS = 24 * 60 * 60 * 1000

_LOCK = threading.Lock()
# A damaged file is replaced, and what was spent is lost with it. Path to when:
# a request stamped before that could be a copy.
_REPLACED_AT_MS: dict[str, int] = {}


class StoreUnavailable(Exception):
    """The file cannot be written: the request must not run."""


def db_path(hass) -> str:
    return os.path.join(hass.config.path(READINGS_DB_SUBDIR), "signed_requests.db")


def _connect(path: str) -> sqlite3.Connection:
    # SQLite's defaults, on purpose: a commit is on the disk when it returns.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS spent (id TEXT PRIMARY KEY, until_ms INTEGER)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS answers (id TEXT PRIMARY KEY, at_ms INTEGER, answer TEXT)"
        )
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _run(path: str, now_ms: int, work) -> Any:
    with _LOCK:
        try:
            with closing(_connect(path)) as conn, conn:
                return work(conn)
        except sqlite3.OperationalError as err:  # locked, full, read-only
            raise StoreUnavailable(str(err)) from err
        except sqlite3.DatabaseError as err:
            _LOGGER.error("%s is damaged (%s) and is replaced", path, err)
            try:
                for name in (path, f"{path}-journal"):
                    if os.path.exists(name):
                        os.remove(name)
            except OSError as remove_err:
                raise StoreUnavailable(str(remove_err)) from remove_err
            _REPLACED_AT_MS[path] = now_ms
            raise StoreUnavailable(str(err)) from err
        except OSError as err:
            raise StoreUnavailable(str(err)) from err


def stamped_before_loss(hass, ts: float) -> bool:
    return ts <= _REPLACED_AT_MS.get(db_path(hass), -1)


async def async_spend(hass, request_id: str, *, until_ms: int, now_ms: int) -> bool:
    """Take a request, for good. False when it was taken before."""

    def work(conn) -> bool:
        conn.execute("DELETE FROM spent WHERE until_ms < ?", (now_ms - _SPARE_MS,))
        row = conn.execute("INSERT OR IGNORE INTO spent VALUES (?, ?)", (request_id, until_ms))
        return row.rowcount == 1

    return await hass.async_add_executor_job(_run, db_path(hass), now_ms, work)


async def async_give_back(hass, request_id: str, *, now_ms: int) -> None:
    """Undo `async_spend`, for a request that is known to have done nothing."""

    def work(conn) -> None:
        conn.execute("DELETE FROM spent WHERE id = ?", (request_id,))

    try:
        await hass.async_add_executor_job(_run, db_path(hass), now_ms, work)
    except StoreUnavailable as err:
        _LOGGER.warning("A failed request stays spent: %s", err)


async def async_answer(hass, command_id: str, *, now_ms: int) -> Any | None:
    def work(conn) -> Any | None:
        row = conn.execute(
            "SELECT answer FROM answers WHERE id = ? AND at_ms >= ?",
            (command_id, now_ms - ANSWER_TTL_MS),
        ).fetchone()
        return None if row is None else json.loads(row[0])

    return await hass.async_add_executor_job(_run, db_path(hass), now_ms, work)


async def async_keep_answer(hass, command_id: str, answer: Any, *, now_ms: int) -> None:
    """Never fails: the command has run, and its nonce is spent anyway."""

    def work(conn) -> None:
        conn.execute("DELETE FROM answers WHERE at_ms < ?", (now_ms - _SPARE_MS,))
        conn.execute(
            "INSERT OR REPLACE INTO answers VALUES (?, ?, ?)",
            (command_id, now_ms, json.dumps(answer)),
        )

    try:
        await hass.async_add_executor_job(_run, db_path(hass), now_ms, work)
    except (StoreUnavailable, TypeError) as err:
        _LOGGER.warning("The answer to a command is not kept: %s", err)
