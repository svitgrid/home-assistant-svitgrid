"""The list of started commands (svitgrid P-159): what a repeat, a full list,
a failing disk and a restart do."""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest

from custom_components.svitgrid.command_ledger import (
    KEEP_MS,
    RECORDS_MAX,
    Begin,
    CommandLedger,
    LedgerFile,
)
from custom_components.svitgrid.direct_message import describe

NOW = 1_798_200_000_000


async def _execute(func, *args):
    return await asyncio.get_running_loop().run_in_executor(None, func, *args)


def _ledger(tmp_path) -> CommandLedger:
    return CommandLedger(LedgerFile(str(tmp_path / "svitgrid" / "started.json")), _execute)


def _ref(command_id="c1", **over):
    return describe({"commandId": command_id, "command": "poll_now", "order": 1, **over})


def _tap(command_id, order, socket="s1"):
    return _ref(command_id, command="set_state", smartDeviceId=socket, order=order)


async def _begin(ledger, ref, *, direct=True, now=NOW):
    return await ledger.begin(ref, direct=direct, now_ms=now)


async def test_the_start_is_flushed_to_disk_before_begin_answers(tmp_path, monkeypatch):
    flushed = []
    real = os.fsync

    def _fsync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            flushed.append(os.fstat(fd).st_size)
        real(fd)

    monkeypatch.setattr(os, "fsync", _fsync)
    assert await _begin(_ledger(tmp_path), _ref()) is Begin.RUN
    assert flushed and flushed[0] > 0
    stored = json.loads((tmp_path / "svitgrid" / "started.json").read_text())
    assert stored["records"][0]["id"] == "c1" and stored["records"][0]["settled"] is False


async def test_a_repeat_is_known_while_it_runs_after_it_and_after_it_settled(tmp_path):
    ledger = _ledger(tmp_path)
    assert await _begin(ledger, _ref()) is Begin.RUN
    assert await _begin(ledger, _ref(attempt=1)) is Begin.KNOWN  # still running
    ledger.end("c1", {"success": True}, NOW)
    assert await _begin(ledger, _ref(), direct=False) is Begin.KNOWN
    await ledger.settle("c1", NOW)
    assert await _begin(ledger, _ref()) is Begin.KNOWN


async def test_two_starts_at_once_give_one_run(tmp_path):
    ledger = _ledger(tmp_path)
    got = await asyncio.gather(*(_begin(ledger, _ref(), direct=d) for d in (True, False, True)))
    assert sorted(g.value for g in got) == ["known", "known", "run"]


async def test_a_higher_attempt_runs_once(tmp_path):
    ledger = _ledger(tmp_path)
    await _begin(ledger, _ref())
    ledger.end("c1", {"success": False}, NOW)
    assert await _begin(ledger, _ref(attempt=1)) is Begin.RUN
    ledger.end("c1", {"success": True}, NOW)
    assert await _begin(ledger, _ref(attempt=1)) is Begin.KNOWN
    assert await _begin(ledger, _ref()) is Begin.KNOWN
    assert await _begin(_ledger(tmp_path), _ref(attempt=1)) is Begin.KNOWN


async def test_a_restart_in_the_middle_leaves_a_record_without_an_answer(tmp_path):
    await _begin(_ledger(tmp_path), _ref())
    after = _ledger(tmp_path)
    (record,) = await after.interrupt()
    assert record.id == "c1" and record.answer is None and not record.running
    assert await _begin(after, _ref()) is Begin.KNOWN
    await after.settle("c1", NOW)
    assert await _ledger(tmp_path).interrupt() == []


async def test_a_reload_keeps_the_answer_that_the_server_may_not_have(tmp_path):
    ledger = _ledger(tmp_path)
    await _begin(ledger, _ref("ended"))
    ledger.end("ended", {"success": True}, NOW)
    await _begin(ledger, _ref("cut"))
    owed = {r.id: r.answer for r in await ledger.interrupt()}
    assert owed == {"ended": {"success": True}, "cut": None}
    # The old setup's late answer changes nothing.
    assert ledger.end("cut", {"success": True}, NOW) is None


async def test_a_command_left_alone_can_come_again(tmp_path):
    ledger = _ledger(tmp_path)
    await _begin(ledger, _ref())
    await ledger.not_run("c1")
    assert ledger.find("c1") is None
    assert await _ledger(tmp_path).interrupt() == []
    assert await _begin(ledger, _ref(), direct=False) is Begin.RUN


async def test_a_further_attempt_left_alone_keeps_the_first_one(tmp_path):
    ledger = _ledger(tmp_path)
    await _begin(ledger, _ref())
    ledger.end("c1", {"success": False}, NOW)
    await _begin(ledger, _ref(attempt=1))
    await ledger.not_run("c1")
    assert ledger.find("c1").answer == {"success": False}
    assert await _begin(ledger, _ref()) is Begin.KNOWN
    assert await _begin(ledger, _ref(attempt=1)) is Begin.RUN


async def test_an_older_order_for_the_same_socket_is_superseded(tmp_path):
    ledger = _ledger(tmp_path)
    assert await _begin(ledger, _tap("off", 7)) is Begin.RUN
    assert await _begin(ledger, _tap("on", 6), direct=False) is Begin.SUPERSEDED
    assert await _begin(ledger, _tap("other", 5, "s2")) is Begin.RUN
    assert await _begin(ledger, _tap("newer", 8)) is Begin.RUN
    assert ledger.superseded(_tap("off", 7))
    # And after a restart.
    assert await _begin(_ledger(tmp_path), _tap("late", 6)) is Begin.SUPERSEDED


async def test_a_disk_that_fails_stops_a_direct_command_only(tmp_path):
    (tmp_path / "svitgrid").write_text("a file where the folder should be")
    ledger = _ledger(tmp_path)
    ledger._loaded = True  # noqa: SLF001 - only the writes fail
    assert await _begin(ledger, _ref()) is Begin.NOT_SAVED
    assert ledger.find("c1") is None
    assert await _begin(ledger, _ref(), direct=False) is Begin.RUN_UNSAVED
    assert await _begin(ledger, _ref(), direct=False) is Begin.KNOWN


async def test_a_list_that_cannot_be_read_stops_a_direct_command_only(tmp_path):
    (tmp_path / "svitgrid" / "started.json").mkdir(parents=True)
    ledger = _ledger(tmp_path)
    assert await _begin(ledger, _ref()) is Begin.NOT_SAVED
    assert await _begin(ledger, _ref(), direct=False) is Begin.RUN_UNSAVED


async def test_damaged_records_are_left_out(tmp_path):
    path = tmp_path / "svitgrid" / "started.json"
    path.parent.mkdir()
    path.write_text('{"records":[5,{"id":""},{"id":"a","order":"x"},{"id":"b"}]}')
    assert [r.id for r in await _ledger(tmp_path).interrupt()] == ["b"]
    path.write_text("{")
    assert await _begin(_ledger(tmp_path), _ref()) is Begin.RUN


async def test_a_full_list_drops_only_what_no_longer_matters(tmp_path):
    ledger = _ledger(tmp_path)

    async def _fast(func, *args):
        return [] if func.__name__ == "load" else None

    ledger._execute = _fast  # noqa: SLF001
    await _begin(ledger, _tap("newest", 9))
    ledger.end("newest", {}, NOW)
    for i in range(RECORDS_MAX - 1):
        assert await _begin(ledger, _ref(f"n{i}")) is Begin.RUN
        ledger.end(f"n{i}", {}, NOW)
    assert await _begin(ledger, _ref("more")) is Begin.NOT_SAVED
    assert await _begin(ledger, _ref("more"), direct=False) is Begin.RUN_UNSAVED
    later = NOW + KEEP_MS + 1
    assert await _begin(ledger, _ref("more"), now=later) is Begin.RUN
    assert await _begin(ledger, _tap("older", 8), now=later) is Begin.SUPERSEDED


def test_an_older_write_never_replaces_a_newer_one(tmp_path):
    file = LedgerFile(str(tmp_path / "started.json"))
    file.save(2, [{"id": "new"}])
    file.save(1, [{"id": "old"}])
    assert file.load() == [{"id": "new"}]
    file.remove()
    file.remove()
    assert file.load() == []


@pytest.mark.parametrize("command_id", ["x" * 200, "ї"])
async def test_any_id_is_kept_whole(tmp_path, command_id):
    await _begin(_ledger(tmp_path), _ref(command_id), direct=False)
    assert await _begin(_ledger(tmp_path), _ref(command_id), direct=False) is Begin.KNOWN
