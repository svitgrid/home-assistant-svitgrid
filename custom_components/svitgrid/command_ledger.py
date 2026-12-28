"""The commands that this integration started, so that none of them runs twice:
not when the broker repeats a message, not when the poll brings the same id
after the server gave up on MQTT, not after a reload, and not after a restart
of Home Assistant (svitgrid P-159).

A port of the board's `direct_command_seen.c`. A run is an id and an attempt:
the server raises the attempt only when this integration itself reported that
the command failed and can go again.

The start is on disk, flushed, before the command runs. The end follows once
the server has the answer. A start with no end after a restart means "it may
have run, and the server may not know": it never runs again, and it is answered
as interrupted. The same records hold the highest `order` of each socket.

One ledger belongs to one config entry and outlives its reloads
(`hass.data`), so an old setup and a new one never write the file at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .direct_message import CLOCK_AHEAD_MS, VALID_MAX_MS, CommandRef

_LOGGER = logging.getLogger(__name__)

RECORDS_MAX = 256
# The server hands out one command for at most three times 180 s.
KEEP_MS = 15 * 60 * 1000
_VERSION = 1


class Begin(Enum):
    RUN = "run"
    KNOWN = "known"
    # From the poll: it runs, and at most RAM knows it.
    RUN_UNSAVED = "run_unsaved"
    # Direct: it does not run.
    NOT_SAVED = "not_saved"
    # A newer command for the same socket started before.
    SUPERSEDED = "superseded"


@dataclass
class Record:
    id: str
    charger: bool = False
    attempt: int = 0
    order: int = 0
    socket: str = ""
    keep_until_ms: int = 0
    # The server has the answer, or will never take it.
    settled: bool = False
    # Only in RAM.
    running: bool = False
    direct: bool = False  # this run came over MQTT, and its answer goes back so
    answer: dict[str, Any] | None = None
    # The record before this run, when the run is a further attempt.
    earlier: Record | None = None


def _stored(record: Record) -> dict[str, Any]:
    return {
        "id": record.id,
        "charger": record.charger,
        "attempt": record.attempt,
        "order": record.order,
        "socket": record.socket,
        "keepUntilMs": record.keep_until_ms,
        "settled": record.settled,
    }


def _read(raw: Any) -> Record | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    try:
        return Record(
            id=raw["id"],
            charger=raw.get("charger") is True,
            attempt=int(raw.get("attempt") or 0),
            order=int(raw.get("order") or 0),
            socket=str(raw.get("socket") or ""),
            keep_until_ms=int(raw.get("keepUntilMs") or 0),
            settled=raw.get("settled") is True,
        )
    except (TypeError, ValueError):
        return None


class LedgerFile:
    """The records as one JSON file, replaced as a whole. Blocking: call it in
    the executor. A cancelled caller leaves its write running, so an older
    write never replaces a newer one."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._written = 0

    def load(self) -> list[Any]:
        """Raises OSError when the file is there and cannot be read."""
        try:
            with open(self._path, encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError:
            return []
        except ValueError:
            _LOGGER.error("The list of started commands is damaged; starting a new one")
            return []
        records = data.get("records") if isinstance(data, dict) else None
        return records if isinstance(records, list) else []

    def save(self, number: int, records: list[dict[str, Any]]) -> None:
        """Returns when the records are on the disk. Raises OSError."""
        with self._lock:
            if number <= self._written:
                return
            folder = os.path.dirname(self._path)
            os.makedirs(folder, exist_ok=True)
            temporary = f"{self._path}.new"
            with open(temporary, "w", encoding="utf-8") as file:
                json.dump({"version": _VERSION, "records": records}, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._path)
            self._written = number
            # The new name must survive a power cut too. Some file systems
            # cannot flush a folder.
            with contextlib.suppress(OSError):
                handle = os.open(folder, os.O_RDONLY)
                try:
                    os.fsync(handle)
                finally:
                    os.close(handle)

    def remove(self) -> None:
        """With the entry. A file that stays behind is never read again."""
        with self._lock, contextlib.suppress(OSError):
            os.remove(self._path)


class CommandLedger:
    """Used only on the event loop. `execute` runs a blocking function off it."""

    def __init__(self, file: LedgerFile, execute: Callable[..., Awaitable[Any]]) -> None:
        self._file = file
        self._execute = execute
        self._records: dict[str, Record] = {}
        self._loaded = False
        self._number = 0
        # A start is one step: a repeat waits until the first one is on disk.
        self._lock = asyncio.Lock()

    async def load(self) -> bool:
        """False when the file could not be read. Then no direct command runs."""
        async with self._lock:
            return await self._load()

    async def _load(self) -> bool:
        if self._loaded:
            return True
        try:
            raw = await self._execute(self._file.load)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The list of started commands could not be read")
            return False
        for item in raw:
            record = _read(item)
            if record is not None:
                self._records.setdefault(record.id, record)
        self._loaded = True
        return True

    def find(self, command_id: str) -> Record | None:
        return self._records.get(command_id)

    def superseded(self, ref: CommandRef) -> bool:
        """Whether a newer command for the same socket started before."""
        return bool(ref.socket and ref.order) and any(
            r.socket == ref.socket and r.order > ref.order
            for r in self._records.values()
            if r.id != ref.id
        )

    async def begin(self, ref: CommandRef, *, direct: bool, now_ms: int) -> Begin:
        """Just before `ref` runs, or is put in the queue. A start that cannot
        be stored stops a direct command only: one from the poll has no other
        way to run."""
        async with self._lock:
            readable = await self._load()
            before = self._records.get(ref.id)
            if before is not None and (before.running or ref.attempt <= before.attempt):
                return Begin.KNOWN
            superseded = self.superseded(ref)
            if not readable or (before is None and not self._make_room(now_ms)):
                if superseded:
                    return Begin.SUPERSEDED
                return Begin.NOT_SAVED if direct else Begin.RUN_UNSAVED
            self._records[ref.id] = Record(
                id=ref.id,
                charger=ref.charger,
                attempt=ref.attempt,
                order=ref.order,
                socket=ref.socket,
                keep_until_ms=now_ms + KEEP_MS,
                running=True,
                direct=direct,
                earlier=before,
            )
            saved = await self._save()
            if not saved and direct and not superseded:
                self._take_back(ref.id)
                return Begin.NOT_SAVED
            if superseded:
                return Begin.SUPERSEDED
            return Begin.RUN if saved else Begin.RUN_UNSAVED

    def _take_back(self, command_id: str) -> None:
        record = self._records.pop(command_id)
        if record.earlier is not None:
            self._records[command_id] = record.earlier

    async def not_run(self, command_id: str) -> None:
        """The command that began was left alone, and it can come again."""
        async with self._lock:
            record = self._records.get(command_id)
            if record is None or not record.running:
                return
            self._take_back(command_id)
            # A failed write leaves the start on disk. After a restart the
            # command is then answered as interrupted.
            await self._save()

    def end(self, command_id: str, answer: dict[str, Any], now_ms: int) -> Record | None:
        """The command ran, and `answer` is its ack. None when it does not run."""
        record = self._records.get(command_id)
        if record is None or not record.running:
            return None
        record.running = False
        record.earlier = None
        record.answer = answer
        record.keep_until_ms = now_ms + KEEP_MS
        return record

    async def settle(self, command_id: str, now_ms: int, *, taken: bool = True) -> None:
        """The server has the answer, or (`taken` false) it will never take it."""
        async with self._lock:
            record = self._records.get(command_id)
            if record is None or record.running or record.settled:
                return
            record.settled = True
            if taken:
                # The poll never brings it again. Only its message can, while
                # it is valid.
                enough = now_ms + VALID_MAX_MS + CLOCK_AHEAD_MS
                record.keep_until_ms = min(record.keep_until_ms, enough)
            await self._save()

    async def interrupt(self) -> list[Record]:
        """At the start of a setup: nothing runs any more. Gives the records
        whose answer the server may not have. One without `answer` was cut off."""
        async with self._lock:
            await self._load()
            for record in self._records.values():
                record.running = False
                record.earlier = None
            return [r for r in self._records.values() if not r.settled]

    def _make_room(self, now_ms: int) -> bool:
        """Drops records that no longer matter once the list is full. The
        newest order of a socket goes only when there is nothing else."""
        if len(self._records) < RECORDS_MAX:
            return True
        newest: dict[str, int] = {}
        for r in self._records.values():
            if r.socket and r.order:
                newest[r.socket] = max(newest.get(r.socket, 0), r.order)
        # A time past now + KEEP_MS comes from a wrong clock. It must not hold
        # a place forever.
        old = [
            r
            for r in self._records.values()
            if not r.running and not now_ms <= r.keep_until_ms <= now_ms + KEEP_MS + VALID_MAX_MS
        ]
        drop = [r for r in old if not r.order or newest.get(r.socket) != r.order]
        for r in drop or old[:1]:
            del self._records[r.id]
        return len(self._records) < RECORDS_MAX

    async def _save(self) -> bool:
        self._number += 1
        records = [_stored(r) for r in self._records.values()]
        try:
            await self._execute(self._file.save, self._number, records)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The list of started commands could not be stored")
            return False
        return True
