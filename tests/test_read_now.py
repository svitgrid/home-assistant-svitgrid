"""#7: on-demand read for direct-harvest inverters.

poll_now (the app's refresh), the "Read now" button entity and the panel's
read-now endpoint each request exactly one immediate poll of the inverter's
harvest loop. Entity-relay inverters have no trigger, so poll_now stays an ACK.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid import command_poller
from custom_components.svitgrid.activity import ActivityTracker
from custom_components.svitgrid.button import SvitgridReadNowButton
from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.harvest.read_now import ReadNowTrigger, find_triggers
from custom_components.svitgrid.http_views import (
    SvitgridReadNowView,
    SvitgridSyncStatusView,
    register_views,
)
from custom_components.svitgrid.signing import generate_keypair


def _hass_with(triggers=None, activity=None):
    entry_state = {"read_now": dict(triggers or {})}
    if activity is not None:
        entry_state["activity"] = activity
    return SimpleNamespace(data={DOMAIN: {"entry-1": entry_state}})


class _Req:
    def __init__(self, hass, body=None, authenticated=True):
        self.app = {"hass": hass}
        self.query = {}
        self.headers = {}
        self._data = {"ha_authenticated": authenticated}
        self._body = body

    def get(self, key, default=None):
        return self._data.get(key, default)

    def __getitem__(self, key):
        return self._data[key]

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


# ── trigger lookup ─────────────────────────────────────────────────────


def test_find_triggers_by_inverter_and_all():
    a, b = ReadNowTrigger(), ReadNowTrigger()
    hass = _hass_with({"inv-a": a, "inv-b": b})
    assert find_triggers(hass, "inv-a") == {"inv-a": a}
    assert find_triggers(hass, None) == {"inv-a": a, "inv-b": b}
    assert find_triggers(hass, "inv-x") == {}
    assert find_triggers(None, "inv-a") == {}


# ── poll_now ────────────────────────────────────────────────────────────


async def _send_poll_now(hass, payload, entry=None):
    api_client = MagicMock()
    api_client.ack_command = AsyncMock()
    await _process_poll_now(hass, api_client, payload, entry)
    # A refresh that waits for its read to start is answered beside the loop.
    await asyncio.gather(*command_poller._BESIDE_THE_LOOP)
    return api_client


async def _process_poll_now(hass, api_client, payload, entry=None):
    priv, _ = generate_keypair()
    await process_command(
        command={"commandId": "c-poll", "command": "poll_now", "payload": payload},
        api_client=api_client,
        api_key="k",
        trusted_public_keys_hex={},
        our_private_key=priv,
        our_signing_key_id="ours",
        executor_version="0.3.0",
        keystore=None,
        hass=hass,
        entry=entry,
    )


@pytest.mark.asyncio
async def test_poll_now_requests_one_read_of_every_inverter_read_here():
    """The cloud sends one refresh per add-on, whatever inverter it names."""
    target, other = ReadNowTrigger(), ReadNowTrigger()
    hass = _hass_with({"inv-a": target, "inv-b": other})

    api_client = await _send_poll_now(hass, {"inverterId": "inv-a"})

    assert target.requested is True
    assert len(target.begin_tick()) == 1  # exactly one pending request
    assert len(other.begin_tick()) == 1
    assert api_client.ack_command.await_args.kwargs["body"]["success"] is True


def _take(trigger):
    """How many requests the loop of this inverter finds."""
    taken = len(trigger.begin_tick())
    trigger.end_tick([], {"outcome": "stored"})
    return taken


@pytest.mark.asyncio
async def test_one_refresh_per_inverter_is_one_full_round(monkeypatch):
    """The cloud sends one command per inverter, and an older one per add-on."""
    now = [1000.0]
    monkeypatch.setattr(command_poller.time, "monotonic", lambda: now[0])
    triggers = {f"inv-{n}": ReadNowTrigger() for n in "abc"}
    hass = _hass_with(triggers)

    async def refresh(payload):
        await _send_poll_now(hass, payload)
        return [_take(t) for t in triggers.values()]

    assert await refresh({"inverterId": "inv-a"}) == [1, 1, 1]
    now[0] += 5
    assert await refresh({"inverterId": "inv-b"}) == [0, 1, 0]
    now[0] += 5
    assert await refresh({"inverterId": "inv-c"}) == [0, 0, 1]
    # Without a name it is for all of them, as before.
    assert await refresh({}) == [1, 1, 1]
    now[0] += 20
    assert await refresh({"inverterId": "inv-b"}) == [0, 1, 0]
    # A named one does not put the next round off. An older API sends the next
    # command after 30 s, and it may arrive a little sooner than that.
    now[0] += 9
    assert await refresh({"inverterId": "inv-b"}) == [1, 1, 1]


@pytest.mark.asyncio
async def test_a_refresh_of_an_inverter_not_read_here_joins_the_round():
    direct = ReadNowTrigger()
    hass = _hass_with({"inv-a": direct})
    await _send_poll_now(hass, {"inverterId": "inv-a"})
    assert _take(direct) == 1
    body = (await _send_poll_now(hass, {"inverterId": "ha-relay"})).ack_command.await_args
    assert body.kwargs["body"]["success"] is True
    assert _take(direct) == 0


@pytest.mark.asyncio
async def test_poll_now_twice_before_the_loop_wakes_is_still_one_poll():
    trigger = ReadNowTrigger()
    hass = _hass_with({"inv-a": trigger})
    await _send_poll_now(hass, {"inverterId": "inv-a"})
    await _send_poll_now(hass, {"inverterId": "inv-a"})
    # One wake-up of the loop serves both: begin_tick clears the flag once.
    trigger.begin_tick()
    assert trigger.requested is False


@pytest.mark.asyncio
async def test_poll_now_for_an_entity_relay_inverter_is_still_acked():
    api_client = await _send_poll_now(_hass_with({}), {"inverterId": "ha-relay"})
    assert api_client.ack_command.await_args.kwargs["body"]["success"] is True


@pytest.mark.asyncio
async def test_poll_now_for_an_entity_relay_inverter_reads_the_others():
    direct = ReadNowTrigger()
    api_client = await _send_poll_now(_hass_with({"inv-a": direct}), {"inverterId": "ha-relay"})
    assert direct.requested is True
    assert api_client.ack_command.await_args.kwargs["body"]["success"] is True


@pytest.mark.asyncio
async def test_poll_now_leaves_another_station_alone():
    mine, theirs = ReadNowTrigger(), ReadNowTrigger()
    hass = _hass_with({"inv-a": mine})
    hass.data[DOMAIN]["entry-2"] = {"read_now": {"inv-z": theirs}}
    await _send_poll_now(hass, {"inverterId": "inv-a"}, SimpleNamespace(entry_id="entry-1"))
    assert mine.requested is True
    assert theirs.requested is False


@pytest.mark.asyncio
async def test_the_result_of_another_inverter_goes_to_the_log(caplog):
    caplog.set_level("INFO")
    target, other = ReadNowTrigger(), ReadNowTrigger()
    hass = _hass_with({"inv-a": target, "inv-b": other})
    body = (await _send_poll_now(hass, {"inverterId": "inv-a"})).ack_command.await_args.kwargs
    assert body["body"]["success"] is True
    other.end_tick(other.begin_tick(), {"outcome": "unreachable", "detail": "no answer"})
    await asyncio.sleep(0)
    assert "poll_now: inv-b, read with inv-a: unreachable no answer" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("triggers", [{}, {"inv-a": ReadNowTrigger()}])
async def test_poll_now_logs_that_the_named_inverter_is_not_read_here(caplog, triggers):
    caplog.set_level("INFO")
    api_client = await _send_poll_now(_hass_with(triggers), {"inverterId": "inv-x"})
    assert api_client.ack_command.await_args.kwargs["body"]["success"] is True
    assert "poll_now: inv-x is not read here. cmd_id=c-poll" in caplog.text


# ── button ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_read_now_button_requests_one_poll():
    trigger = ReadNowTrigger()
    button = SvitgridReadNowButton(trigger, "entry-1", "inv-a", "Deye SG04LP3")
    assert button.unique_id == "entry-1_inv-a_read_now"
    await button.async_press()
    assert trigger.requested is True
    assert len(trigger.begin_tick()) == 1


# ── read-now endpoint ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_read_now_view_returns_the_poll_outcome():
    trigger = ReadNowTrigger()
    view = SvitgridReadNowView(store=None)
    task = asyncio.ensure_future(view.post(_Req(_hass_with({"inv-a": trigger}), body={})))
    await asyncio.sleep(0)
    assert trigger.requested is True
    trigger.end_tick(
        trigger.begin_tick(),
        {"outcome": "incomplete", "missingFields": ["loadPower"], "detail": ""},
    )
    resp = await task
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["results"] == [
        {
            "inverterId": "inv-a",
            "outcome": "incomplete",
            "missingFields": ["loadPower"],
            "detail": "",
        }
    ]


@pytest.mark.asyncio
async def test_read_now_view_reports_busy_while_a_poll_is_in_flight():
    trigger = ReadNowTrigger()
    trigger.begin_tick()
    view = SvitgridReadNowView(store=None)
    resp = await view.post(_Req(_hass_with({"inv-a": trigger}), body={"inverter_id": "inv-a"}))
    body = json.loads(resp.body)
    assert body["results"][0]["outcome"] == "busy"


@pytest.mark.asyncio
async def test_read_now_view_without_direct_harvest_inverters():
    view = SvitgridReadNowView(store=None)
    resp = await view.post(_Req(_hass_with({})))
    body = json.loads(resp.body)
    assert body["results"] == []
    assert body["reason"] == "no_direct_harvest"


@pytest.mark.asyncio
async def test_read_now_view_requires_auth():
    trigger = ReadNowTrigger()
    view = SvitgridReadNowView(store=None)
    resp = await view.post(_Req(_hass_with({"inv-a": trigger}), authenticated=False))
    assert resp.status == 401
    assert trigger.requested is False


def test_read_now_view_is_registered():
    registered = []
    hass = SimpleNamespace(http=SimpleNamespace(register_view=registered.append))
    register_views(hass, store=None)
    assert any(isinstance(v, SvitgridReadNowView) for v in registered)


# ── sync-status: the last poll attempt ─────────────────────────────────


class _EmptyStore:
    async def sync_status(self):
        return {"counts": {}, "last_sent_ts": None, "cloud_ingest_enabled": True}


@pytest.mark.asyncio
async def test_sync_status_carries_the_last_gated_attempt():
    activity = ActivityTracker()
    activity.record_ingest_skipped(missing_fields=["loadPower"], entities={})
    view = SvitgridSyncStatusView(_EmptyStore())
    resp = await view.get(_Req(_hass_with(activity=activity)))
    body = json.loads(resp.body)
    assert body["last_sent_ts"] is None
    assert body["last_attempt"]["status"] == "skipped"
    assert body["last_attempt"]["missing_fields"] == ["loadPower"]
    assert body["last_attempt"]["at"]


@pytest.mark.asyncio
async def test_sync_status_carries_the_last_failed_attempt():
    activity = ActivityTracker()
    activity.record_ingest_failure(reason="logger unreachable")
    view = SvitgridSyncStatusView(_EmptyStore())
    body = json.loads((await view.get(_Req(_hass_with(activity=activity)))).body)
    assert body["last_attempt"]["status"] == "error"
    assert body["last_attempt"]["reason"] == "logger unreachable"


@pytest.mark.asyncio
async def test_sync_status_last_attempt_is_null_before_any_poll():
    view = SvitgridSyncStatusView(_EmptyStore())
    body = json.loads((await view.get(_Req(_hass_with(activity=ActivityTracker())))).body)
    assert body["last_attempt"] is None
