"""A signed LAN write stays spent after Home Assistant restarts (svitgrid D-4234)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from custom_components.svitgrid import signed_requests
from custom_components.svitgrid.const import DOMAIN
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


def forget(hass) -> None:
    """What a restart forgets: the nonces were kept in `hass.data` once."""
    hass.data[DOMAIN].pop("_island_lan_nonces", None)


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
            forget(hass)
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


async def test_nothing_is_written_when_the_nonce_cannot_be_stored(commands):
    with patch.object(signed_requests, "_connect", side_effect=sqlite3.OperationalError("full")):
        status, body = await commands.post(commands.body())
    assert (status, body["error"]) == (503, "replay_store_unavailable")
    commands.executor.dispatch.assert_not_awaited()
    assert (await commands.post(commands.body()))[0] == 200


async def test_a_damaged_file_is_replaced_and_older_stamps_are_refused(hass, commands, clock):
    body = commands.body()
    assert (await commands.post(body))[0] == 200
    commands.restart()
    path = Path(signed_requests.db_path(hass))
    await hass.async_add_executor_job(path.write_bytes, b"not a database" * 100)
    clock.return_value = NOW_MS + 1000
    # The request that finds the damage is refused, and so is every older one.
    assert (await commands.post(body))[0] == 503
    assert await commands.post(body) == (403, {"error": "stale_request"})
    assert commands.executor.dispatch.await_count == 1
    clock.return_value = NOW_MS + 2000
    assert (await commands.post(commands.body(nonce="n-2", ts=NOW_MS + 2000)))[0] == 200


async def test_an_event_write_is_refused_after_a_restart(hass, clock):
    key, store = replay._events_setup(hass)
    body = replay._write_body(key)
    for status in (200, 403):
        resp = await SvitgridEventsView().post(replay._events_request(hass, body))
        assert resp.status == status
        forget(hass)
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
            forget(hass)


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
