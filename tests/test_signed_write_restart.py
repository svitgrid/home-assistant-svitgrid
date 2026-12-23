"""A signed LAN write stays spent after Home Assistant restarts (svitgrid D-4234)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE

from custom_components.svitgrid import async_setup, signed_requests
from custom_components.svitgrid.http_views import SvitgridCommandsView, SvitgridEventsView
from custom_components.svitgrid.island_lan import SvitgridIslandLeaveView
from custom_components.svitgrid.tuya_lan import TuyaDeviceCommandView
from tests import test_commands_endpoint as endpoint
from tests import test_island_lan as island
from tests import test_signed_write_replay as replay
from tests import test_tuya_lan as tuya
from tests.test_anern_settings import Executor

NOW_MS = replay.NOW_MS
MINUTE_MS = 60_000


def forget() -> None:
    """What a restart forgets."""
    signed_requests._MEMORY.clear()


@pytest.fixture
def clock():
    with patch("custom_components.svitgrid.island_lan._now_ms", return_value=NOW_MS) as now:
        yield now


@pytest.fixture
def commands(hass, clock):
    """Posts to the commands view of the running Home Assistant."""

    class Rig:
        def __init__(self):
            self.key, self.executor = replay._commands_setup(hass)
            self.view = SvitgridCommandsView()

        def use(self, executor):
            self.executor = executor
            endpoint._install_executor(hass, endpoint.INVERTER_ID, executor)

        def restart(self):
            forget()
            self.view = SvitgridCommandsView()

        def body(self, **kwargs):
            return replay._command_body(self.key, **kwargs)

        async def post(self, body):
            resp = await replay._post_command(hass, self.view, body)
            return resp.status, json.loads(resp.body)

    return Rig()


async def test_the_same_bytes_are_refused_after_a_restart(commands):
    body = commands.body()
    assert (await commands.post(body))[0] == 200
    commands.restart()
    assert await commands.post(body) == (403, {"error": "replayed"})
    # The id is not signed, so a new one changes nothing.
    assert await commands.post(body | {"commandId": "new"}) == (403, {"error": "replayed"})
    assert commands.executor.dispatch.await_count == 1


async def test_a_command_sent_anew_after_a_restart_runs(commands):
    await commands.post(commands.body(nonce="a", command_id="c-a"))
    commands.restart()
    # The phone's clock is two minutes behind this one.
    late = commands.body(nonce="b", command_id="c-b", ts=NOW_MS - 2 * MINUTE_MS)
    assert (await commands.post(late))[0] == 200
    assert commands.executor.dispatch.await_count == 2


async def test_a_repeated_id_is_answered_after_a_restart(commands):
    body = commands.body(command_id="c-1")
    await commands.post(body)
    commands.restart()
    assert await commands.post(body) == (200, {"ok": True, "deduped": True})
    assert commands.executor.dispatch.await_count == 1


async def test_an_answer_that_is_repeated_is_repeated_after_a_restart(commands):
    commands.use(Executor({"ok": False, "error": "pi30_write_unconfirmed"}))
    body = commands.body(command_id="c-1")
    first = await commands.post(body)
    commands.restart()
    assert await commands.post(body) == (first[0], first[1] | {"deduped": True})
    assert len(commands.executor.calls) == 1


async def test_a_crash_during_the_write_leaves_the_command_spent(commands):
    executor = Executor()
    executor.may_end.clear()
    commands.use(executor)
    body = commands.body(command_id="c-1")
    lost = asyncio.ensure_future(commands.post(body))
    async with asyncio.timeout(5):
        await executor.began.wait()
    commands.restart()
    assert await commands.post(body) == (403, {"error": "replayed"})
    assert len(executor.calls) == 1
    executor.may_end.set()
    await lost


async def test_two_copies_at_once_run_one_write_and_get_one_answer(commands):
    commands.use(Executor())
    body = commands.body(command_id="c-1")
    one, two = await asyncio.gather(commands.post(body), commands.post(body))
    assert (one[0], two[0]) == (200, 200)
    assert one[1] | two[1] == one[1] | {"deduped": True}
    assert len(commands.executor.calls) == 1


async def test_a_nonce_is_kept_for_as_long_as_its_time_stamp_is_good(commands, clock):
    """A phone clock that is ahead: the stamp is good for almost ten minutes."""
    ahead = commands.body(ts=NOW_MS + 4 * MINUTE_MS)
    assert (await commands.post(ahead))[0] == 200
    clock.return_value = NOW_MS + 8 * MINUTE_MS
    commands.restart()
    assert (await commands.post(commands.body(nonce="other", ts=clock.return_value)))[0] == 200
    assert await commands.post(ahead) == (403, {"error": "replayed"})


@pytest.fixture
def broken_file():
    """The disk is full, or read-only. `mend()` ends that."""
    error = sqlite3.OperationalError("database or disk is full")
    patcher = patch.object(signed_requests, "_connect", side_effect=error)
    with patch.object(signed_requests, "RETRY_S", 0):
        yield SimpleNamespace(connect=patcher.start(), mend=patcher.stop)
    patcher.stop()


async def test_commands_run_from_memory_while_the_file_cannot_be_used(
    commands, broken_file, caplog
):
    body = commands.body(command_id="c-1")
    assert (await commands.post(body))[0] == 200
    assert await commands.post(body) == (200, {"ok": True, "deduped": True})
    assert await commands.post(body | {"commandId": "c-2"}) == (403, {"error": "replayed"})
    assert (await commands.post(commands.body(nonce="n-2")))[0] == 200
    assert (await commands.post(commands.body(fresh=False, command_id="old-app")))[0] == 200
    assert commands.executor.dispatch.await_count == 3
    told = [r for r in caplog.records if "signed_requests.db" in r.getMessage()]
    assert [r.levelname for r in told] == ["WARNING"]


async def test_what_ran_before_the_file_broke_stays_refused(commands, request):
    body = commands.body()
    assert (await commands.post(body))[0] == 200
    request.getfixturevalue("broken_file")
    assert await commands.post(body) == (403, {"error": "replayed"})


async def test_the_memory_is_carried_into_the_file_when_it_works_again(commands, broken_file):
    first = commands.body(command_id="c-1")
    second = commands.body(nonce="n-2")
    assert (await commands.post(first))[0] == 200
    assert (await commands.post(second))[0] == 200
    broken_file.mend()
    assert (await commands.post(commands.body(nonce="n-3")))[0] == 200
    commands.restart()
    assert await commands.post(first) == (200, {"ok": True, "deduped": True})
    assert await commands.post(second) == (403, {"error": "replayed"})
    assert commands.executor.dispatch.await_count == 3


async def test_a_file_that_fails_is_not_tried_for_every_request(commands, broken_file):
    """A locked file holds each try for seconds."""
    with patch.object(signed_requests, "RETRY_S", 60):
        for i in range(3):
            assert (await commands.post(commands.body(nonce=f"n-{i}", command_id=f"c-{i}")))[
                0
            ] == 200
    assert broken_file.connect.call_count == 1


async def _damage(hass):
    path = Path(signed_requests.db_path(hass))
    await hass.async_add_executor_job(path.write_bytes, b"not a database" * 100)


async def test_a_damaged_file_is_replaced_and_loses_nothing_of_this_run(hass, commands):
    body = commands.body()
    assert (await commands.post(body))[0] == 200
    await _damage(hass)
    # The phone's clock is three minutes behind.
    late = commands.body(nonce="n-2", ts=NOW_MS - 3 * MINUTE_MS)
    assert (await commands.post(late))[0] == 200
    commands.restart()
    assert await commands.post(body) == (403, {"error": "replayed"})
    assert commands.executor.dispatch.await_count == 2


async def test_after_damage_a_stamp_from_before_this_run_is_refused(hass, commands, clock):
    body = commands.body()
    assert (await commands.post(body))[0] == 200
    commands.restart()
    await _damage(hass)
    clock.return_value = NOW_MS + 2000
    with patch.object(signed_requests, "_STARTED_MS", NOW_MS + 1000):
        assert await commands.post(body) == (403, {"error": "stale_request"})
        assert (await commands.post(commands.body(nonce="n-2", ts=NOW_MS + 2000)))[0] == 200


async def test_a_start_that_is_later_than_now_refuses_nothing(hass, commands):
    """This clock was a day ahead at the start, and was set right."""
    await _damage(hass)
    with patch.object(signed_requests, "_STARTED_MS", NOW_MS + 24 * 60 * MINUTE_MS):
        assert (await commands.post(commands.body()))[0] == 200
        assert (await commands.post(commands.body(nonce="n-2")))[0] == 200


async def test_an_answer_is_deleted_when_it_is_no_longer_given(hass, commands, clock):
    await commands.post(commands.body(command_id="c-1"))
    clock.return_value = NOW_MS + 6 * MINUTE_MS
    await commands.post(commands.body(nonce="n-2", ts=clock.return_value))

    def rows():
        with closing(sqlite3.connect(signed_requests.db_path(hass))) as conn:
            return conn.execute("SELECT id FROM answers").fetchall()

    assert await hass.async_add_executor_job(rows) == []


async def test_an_event_write_is_refused_after_a_restart(hass, clock):
    key, store = replay._events_setup(hass)
    body = replay._write_body(key)
    for status in (200, 403):
        resp = await SvitgridEventsView().post(replay._events_request(hass, body))
        assert resp.status == status
        forget()
    assert len(store.upsert_calls) == 1


async def test_a_management_request_is_refused_after_a_restart(hass, clock):
    admin = island._Admin()
    await island._keystore(hass, admin)
    island._entry(hass)
    body = admin.signed({"action": "leave_island", "nonce": "n-1", "ts": NOW_MS})
    with patch.object(hass.config_entries, "async_reload"):
        for status in (200, 403):
            resp = await SvitgridIslandLeaveView().post(island._Req(hass, body))
            assert resp.status == status
            forget()


async def test_a_socket_switch_is_refused_after_a_restart(hass, clock):
    """Its older form has no nonce: there the signature is what is spent."""
    clock.return_value = tuya.NOW_MS
    admin = tuya._Admin()
    _, link, _ = await tuya._setup(hass, admin=admin)
    body = admin.set_state("sd1", True, command_id="c-1")
    request = tuya._Req
    assert (await TuyaDeviceCommandView().post(request(hass, body), "sd1")).status == 200
    again = await TuyaDeviceCommandView().post(request(hass, body), "sd1")
    assert (again.status, json.loads(again.body)) == (200, {"on": True})
    copy = await TuyaDeviceCommandView().post(request(hass, body | {"commandId": "c-2"}), "sd1")
    assert (copy.status, json.loads(copy.body)) == (403, {"error": "replayed"})
    assert link.switches == [True]


async def test_an_id_that_is_no_text_is_a_malformed_request(commands, broken_file):
    """Kept in memory, a lone surrogate would fail each later write of it."""
    refused = await commands.post(commands.body(command_id="\ud800"))
    assert refused == (400, {"error": "bad_request"})
    # A nonce like that has no bytes to sign.
    body = commands.body()
    body["signedEventData"]["nonce"] = "\ud800"
    assert await commands.post(body) == (403, {"error": "signature_invalid"})
    broken_file.mend()
    assert (await commands.post(commands.body(nonce="n-2")))[0] == 200
    assert commands.executor.dispatch.await_count == 1


async def test_a_switch_id_that_is_no_text_is_a_malformed_request(hass, clock):
    clock.return_value = tuya.NOW_MS
    admin = tuya._Admin()
    _, link, _ = await tuya._setup(hass, admin=admin)
    body = admin.set_state("sd1", True, command_id="\ud800")
    resp = await TuyaDeviceCommandView().post(tuya._Req(hass, body), "sd1")
    assert (resp.status, json.loads(resp.body)) == (400, {"error": "bad_request"})
    assert link.switches == []


async def test_the_memory_is_written_when_home_assistant_stops(hass, commands, broken_file):
    """No later request came to try the file again."""
    assert await async_setup(hass, {})
    body = commands.body(command_id="c-1")
    with patch.object(signed_requests, "RETRY_S", 60):
        assert (await commands.post(body))[0] == 200
        broken_file.mend()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
    commands.restart()
    assert await commands.post(body) == (200, {"ok": True, "deduped": True})
    assert await commands.post(body | {"commandId": "c-2"}) == (403, {"error": "replayed"})


async def test_a_stop_with_a_broken_file_or_nothing_to_write_is_quiet(
    hass, commands, broken_file, caplog
):
    assert await async_setup(hass, {})
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    assert broken_file.connect.call_count == 0
    await commands.post(commands.body())
    await signed_requests.async_save_memory(hass)
    assert len([r for r in caplog.records if "signed_requests.db" in r.getMessage()]) == 1
