"""The household's outage schedule on a Home Assistant island (svitgrid D-2153).

A signed-in island fetches its household's outage schedule from
`GET /api/v1/island-outage-schedule` with its cloud API key, at most once
every 5 minutes (svitgrid D-3012; it was an hour), and keeps the last answer across restarts. A failed fetch keeps the
last answer. A guest (local-only) entry has no key and fetches nothing, and a
cloud station never starts the loop. The call carries no readings.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid.api_client import (
    DeviceEvicted,
    SvitgridApiClient,
    SvitgridApiError,
)
from custom_components.svitgrid.outage_schedule import (
    FETCH_INTERVAL_S,
    OutageSchedule,
    fetch_once,
    run_outage_schedule_loop,
    seconds_until_due,
)

NOW = 1_763_460_000.0

ANSWER = {
    "region": "kyiv",
    "group": "3.1",
    "factual": [{"date": "2026-11-18", "groups": [{"group": "3.1", "hourly": {"9": "off"}}]}],
}


class _MemStore:
    def __init__(self, state=None) -> None:
        self.state = state

    async def get_outage_schedule_state(self):
        return self.state

    async def set_outage_schedule_state(self, state):
        self.state = state


def test_due_at_once_without_a_saved_fetch_and_one_interval_after():
    assert seconds_until_due(None, NOW) == 0
    assert seconds_until_due({"fetchedAt": NOW - 60}, NOW) == FETCH_INTERVAL_S - 60
    assert seconds_until_due({"fetchedAt": NOW - 2 * FETCH_INTERVAL_S}, NOW) == 0
    # A clock set back cannot push the next fetch past one interval.
    assert seconds_until_due({"fetchedAt": NOW + 99_999}, NOW) == FETCH_INTERVAL_S


async def test_fetch_keeps_the_answer_and_its_time():
    store = _MemStore()
    holder = OutageSchedule(store)
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(return_value=ANSWER)
    await fetch_once(holder, client, "key", now_s=NOW)
    client.get_island_outage_schedule.assert_awaited_once_with("key")
    assert holder.current() == {**ANSWER, "fetchedAt": NOW}
    assert store.state == {**ANSWER, "fetchedAt": NOW}


async def test_a_failed_fetch_keeps_the_last_answer_and_retries_after_one_interval():
    store = _MemStore({**ANSWER, "fetchedAt": NOW - 7200})
    holder = OutageSchedule(store)
    await holder.load()
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(side_effect=RuntimeError("offline"))
    await fetch_once(holder, client, "key", now_s=NOW)
    assert holder.current()["factual"] == ANSWER["factual"]
    assert holder.attempted_at == NOW
    assert seconds_until_due({"fetchedAt": holder.attempted_at}, NOW) == FETCH_INTERVAL_S


async def test_a_malformed_answer_is_not_kept():
    holder = OutageSchedule(_MemStore())
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(return_value={"region": 5})
    await fetch_once(holder, client, "key", now_s=NOW)
    assert holder.current() is None


async def test_no_region_set_is_kept_as_an_empty_schedule():
    holder = OutageSchedule(_MemStore())
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(
        return_value={"region": None, "group": None, "factual": []}
    )
    await fetch_once(holder, client, "key", now_s=NOW)
    assert holder.current() == {"region": None, "group": None, "factual": [], "fetchedAt": NOW}


async def test_the_loop_waits_out_a_saved_fetch_after_a_restart():
    store = _MemStore({**ANSWER, "fetchedAt": NOW - 60})
    holder = OutageSchedule(store)
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(return_value=ANSWER)
    sleeps: list[float] = []

    async def sleep(s):
        sleeps.append(s)
        if len(sleeps) > 1:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        await run_outage_schedule_loop(
            holder=holder, api_client=client, api_key="key", now=lambda: NOW, sleep=sleep
        )
    assert sleeps[0] == FETCH_INTERVAL_S - 60
    assert holder.current()["fetchedAt"] == NOW


async def test_client_reads_the_route_with_the_key_and_no_body():
    resp = MagicMock()
    resp.status = 200
    resp.json = AsyncMock(return_value=ANSWER)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=cm)
    client = SvitgridApiClient(session, "https://api.example")
    assert await client.get_island_outage_schedule("k") == ANSWER
    args, kwargs = session.get.call_args
    assert args[0] == "https://api.example/api/v1/island-outage-schedule"
    assert kwargs == {"headers": {"x-api-key": "k"}}


async def test_client_raises_on_a_refusal():
    resp = MagicMock()
    resp.status = 404
    resp.text = AsyncMock(return_value="not found")
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=cm)
    client = SvitgridApiClient(session, "https://api.example")
    with pytest.raises(SvitgridApiError):
        await client.get_island_outage_schedule("k")


def test_store_round_trips_the_state(tmp_path):
    from custom_components.svitgrid.reading_store import ReadingStore

    store = ReadingStore(None, str(tmp_path / "r.db"))
    assert store._get_outage_schedule_state_sync() is None
    store._set_outage_schedule_state_sync({**ANSWER, "fetchedAt": NOW})
    assert store._get_outage_schedule_state_sync() == {**ANSWER, "fetchedAt": NOW}


async def test_an_outage_published_half_an_hour_ahead_reaches_the_island_before_it_starts():
    """svitgrid D-3012: an oblenergo can publish an outage under an hour before it
    starts (Lviv, 24.11.2026). The island must hold it well before the start, so
    the Telegram warning is not late. The scraper refreshes every 5 minutes."""
    empty = {"region": "lviv", "group": "4.2", "factual": []}
    published_at = NOW + 60
    starts_at = published_at + 30 * 60
    clock = [NOW]

    async def answer(_key):
        return ANSWER if clock[0] >= published_at else empty

    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(side_effect=answer)
    holder = OutageSchedule(_MemStore())
    seen_at: list[float] = []

    async def sleep(s):
        if holder.current() and holder.current()["factual"]:
            seen_at.append(clock[0])
            raise RuntimeError("stop")
        if clock[0] > starts_at:
            raise RuntimeError("stop")
        clock[0] += s

    with pytest.raises(RuntimeError):
        await run_outage_schedule_loop(
            holder=holder, api_client=client, api_key="key", now=lambda: clock[0], sleep=sleep
        )
    assert seen_at and seen_at[0] < starts_at, "the outage reached the island after it began"
    assert seen_at[0] - published_at <= 5 * 60


@pytest.mark.parametrize(("status", "error"), [(410, DeviceEvicted), (401, SvitgridApiError)])
async def test_client_tells_a_revoked_key_from_another_refusal(status, error):
    resp = AsyncMock()
    resp.status = status
    resp.text = AsyncMock(return_value="no")
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=resp)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    client = SvitgridApiClient(session, "https://api.example.test")
    with pytest.raises(SvitgridApiError) as raised:
        await client.get_island_outage_schedule("k")
    assert type(raised.value) is error


async def test_a_revoked_key_ends_the_loop_after_its_callback():
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(side_effect=DeviceEvicted("gone"))
    revoked = AsyncMock()
    await run_outage_schedule_loop(
        holder=OutageSchedule(_MemStore()), api_client=client, api_key="k",
        now=lambda: NOW, sleep=AsyncMock(), on_revoked=revoked,
    )  # fmt: skip
    revoked.assert_awaited_once()


async def test_a_failed_callback_is_logged_and_tried_again(caplog):
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(side_effect=DeviceEvicted("gone"))
    revoked = AsyncMock(side_effect=[OSError("no space left on device"), None])
    sleep = AsyncMock()
    await run_outage_schedule_loop(
        holder=OutageSchedule(_MemStore()), api_client=client, api_key="k",
        now=lambda: NOW, sleep=sleep, on_revoked=revoked,
    )  # fmt: skip
    assert revoked.await_count == 2 and "no space left on device" in caplog.text
    assert [c.args[0] for c in sleep.await_args_list] == [0, FETCH_INTERVAL_S]


async def test_every_good_answer_is_handed_on_and_a_failure_there_ends_nothing(caplog):
    good = ANSWER | {"inverterIds": ["a"]}
    client = MagicMock()
    client.get_island_outage_schedule = AsyncMock(
        side_effect=[good, OSError("offline"), {"inverterIds": ["a"]}, good, DeviceEvicted("gone")]
    )
    on_answer = AsyncMock(side_effect=[OSError("no space left on device"), None])
    holder = OutageSchedule(_MemStore())
    await run_outage_schedule_loop(
        holder=holder, api_client=client, api_key="k", now=lambda: NOW, sleep=AsyncMock(),
        on_revoked=AsyncMock(), on_answer=on_answer,
    )  # fmt: skip
    assert [c.args for c in on_answer.await_args_list] == [(good, NOW), (good, NOW)]
    assert "no space left on device" in caplog.text
    assert "inverterIds" not in holder.current()
