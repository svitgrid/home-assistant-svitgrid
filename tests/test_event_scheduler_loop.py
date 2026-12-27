"""Tests for the island event scheduler loop (Task 5).

TDD: tests written before implementation.

Covers:
  1. Tick 1 — conditions met, status=idle → executor.dispatch called + state persisted (active).
  2. Tick 2 — state persisted (active), conditions still met → NOT dispatched again (guard).
  3. Tick 3 — event goes out-of-window → deactivate/restore command dispatched, state reset.
  4. async_setup_entry with cloud_ingest_enabled=True → scheduler NOT spawned.
  5. async_setup_entry with cloud_ingest_enabled=False → scheduler IS spawned + event_store
     populated in hass.data[DOMAIN]["event_store"].
  6. No reading for an event's inverter → event skipped, no dispatch.
  7. Per-event error isolation: one bad event does not kill the tick for others.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.reading_store import ReadingStore

# ─────────────────────────────── Helpers ────────────────────────────────────


class FakeEventStore:
    """In-memory event store that persists state between async_set_execution_state calls."""

    def __init__(self, events: list[dict]):
        # Keyed by event id; each entry is a mutable dict (incl. executionState).
        self._events: dict[str, dict] = {e["id"]: dict(e) for e in events}
        self.state_calls: list[tuple[str, dict]] = []

    async def async_list_events(self) -> list[dict]:
        return [dict(e) for e in self._events.values()]

    async def async_set_execution_state(self, event_id: str, state: dict) -> None:
        self.state_calls.append((event_id, dict(state)))
        if event_id in self._events:
            self._events[event_id]["executionState"] = dict(state)

    async def async_get_event(self, event_id: str) -> dict | None:
        event = self._events.get(event_id)
        return dict(event) if event is not None else None

    async def async_delete_event(self, event_id: str) -> bool:
        return self._events.pop(event_id, None) is not None


class FakeStore:
    """Minimal ReadingStore stand-in that returns a fixed live snapshot."""

    def __init__(self, snapshots: list[dict]):
        self._snapshots = snapshots

    async def live_snapshot(self) -> list[dict]:
        return list(self._snapshots)


def _make_use_battery_event(
    event_id: str = "evt-1",
    inverter_id: str = "inv-1",
    start_time: str = "10:00",
    end_time: str = "11:00",
    exec_state: dict | None = None,
) -> dict:
    """Return a use_battery calendar event dict suitable for the evaluator."""
    return {
        "id": event_id,
        "inverterId": inverter_id,
        "enabled": True,
        "mode": "use_battery",
        "config": {},
        "schedule": {
            "startTime": start_time,
            "endTime": end_time,
            "recurrence": "daily",
        },
        "executionState": exec_state or {},
    }


def _reading_at(inverter_id: str = "inv-1") -> dict:
    """Minimal live-snapshot row for inverter_id."""
    return {
        "inverterId": inverter_id,
        "ts": "2026-06-29T10:00:00Z",
        "payload": {
            "batterySoc": 50,
            "batteryPower": 0,
            "batteryVoltage": 52.0,
            "gridPower": 200,
            "loadPower": 200,
            "pvPower": 0,
        },
        "intervalS": 10,
    }


# in-window time for the 10:00–11:00 schedule
_NOW_IN_WINDOW = datetime(2026, 6, 29, 10, 30, 0, tzinfo=UTC)
# out-of-window time for the 10:00–11:00 schedule
_NOW_OUT_WINDOW = datetime(2026, 6, 29, 11, 30, 0, tzinfo=UTC)


# ──────────────────────── Scheduler loop unit tests ──────────────────────────


def _quick(mode="use_battery"):
    event = _make_use_battery_event(event_id="now")
    event.update(source="quick_override", mode=mode)
    event["schedule"].update(recurrence="none", startDate="2026-06-29")
    if mode == "battery_charge":
        event["config"] = {"chargeSource": "grid", "targetSoc": 85}
    return event


@pytest.mark.asyncio
async def test_saving_an_override_wakes_one_scheduler_without_rerunning_other_events(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from custom_components.svitgrid.harvest import event_scheduler_loop as scheduler
    from custom_components.svitgrid.island_event_store import IslandEventStore

    store = IslandEventStore(str(tmp_path / "events.db"))
    hass = SimpleNamespace(is_stopping=False)
    ready = asyncio.Event()
    dispatched = asyncio.Event()
    reading = _reading_at()
    reading["ts"] = _NOW_IN_WINDOW.isoformat()
    executor = AsyncMock()
    executor.dispatch.return_value = {"written": [], "verified": True}
    original = scheduler._tick

    async def observe(*args, **kwargs):
        await original(*args, **kwargs)
        if ready.is_set():
            dispatched.set()
        else:
            ready.set()

    with (
        patch.object(scheduler, "_tick", side_effect=observe),
        patch.object(scheduler, "datetime") as clock,
    ):
        clock.now.return_value = _NOW_IN_WINDOW
        task = asyncio.create_task(
            scheduler.run_event_scheduler_loop(
                hass, FakeStore([reading]), store, lambda _: executor, "UTC", interval_s=300
            )
        )
        try:
            await asyncio.wait_for(ready.wait(), timeout=3)
            await store.async_upsert_event(_make_use_battery_event())
            await store.async_upsert_event(_quick())
            await asyncio.wait_for(dispatched.wait(), timeout=3)
            assert (await store.async_get_event("evt-1"))["executionState"] == {}
            assert (await store.async_get_event("now"))["executionState"]["status"] == "active"
            assert executor.dispatch.await_count > 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "timestamp", "soc"),
    [
        ("use_battery", "2026-06-29T10:14:59Z", 60),
        ("use_battery", None, 60),
        ("battery_charge", "2026-06-29T10:30:00Z", None),
        ("battery_charge", "2026-06-29T10:30:00Z", 101),
        ("battery_charge", "2026-06-29T10:30:00Z", False),
    ],
)
async def test_a_quick_override_waits_for_a_fresh_reading_and_charge_needs_soc(
    mode, timestamp, soc
):
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_quick(mode)])
    reading = _reading_at()
    reading["ts"] = timestamp
    reading["payload"]["batterySoc"] = soc
    executor = AsyncMock()
    executor.dispatch.return_value = {"written": [], "verified": True}
    await _tick(FakeStore([reading]), event_store, lambda _: executor, "UTC", _NOW_IN_WINDOW)
    executor.dispatch.assert_not_awaited()
    reading["ts"] = _NOW_IN_WINDOW.isoformat()
    reading["payload"]["batterySoc"] = 50
    await _tick(FakeStore([reading]), event_store, lambda _: executor, "UTC", _NOW_IN_WINDOW)
    assert (await event_store.async_get_event("now"))["executionState"]["status"] == "active"


@pytest.mark.asyncio
async def test_tick1_activate_dispatches_and_persists_state():
    """First tick with status=idle, in-window reading → activate → executor.dispatch called,
    execution state persisted as active."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = _make_use_battery_event()
    event_store = FakeEventStore([event])
    store = FakeStore([_reading_at()])

    mock_executor = AsyncMock()
    mock_executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})

    def executor_for(inv_id):
        return mock_executor if inv_id == "inv-1" else None

    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)

    # Dispatcher must have been called (use_battery activates via two commands)
    assert mock_executor.dispatch.call_count >= 1, "executor.dispatch must be called on activate"

    # State must be persisted
    assert len(event_store.state_calls) == 1
    _evt_id, persisted = event_store.state_calls[0]
    assert _evt_id == "evt-1"
    assert persisted.get("status") == "active", "execution state must be persisted as active"


@pytest.mark.asyncio
async def test_tick2_guard_not_dispatched_when_already_active():
    """Second tick: state=active persisted from tick 1, conditions still met →
    no dispatch (hold). Guard survives because state is read from the store."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    # Start with status=active (as if tick 1 already ran and persisted it)
    event = _make_use_battery_event(
        exec_state={
            "status": "active",
            "lastActivatedAt": "2026-06-29T10:00:00+00:00",
            # What the activation's ACKs reported (prevWorkMode, prevGridChargeEnabled).
            "previousWorkMode": 1,
            "previousTimerEnabled": True,
        }
    )
    event_store = FakeEventStore([event])
    store = FakeStore([_reading_at()])

    mock_executor = AsyncMock()
    mock_executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})

    def executor_for(inv_id):
        return mock_executor if inv_id == "inv-1" else None

    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)

    # Guard: already active → evaluator returns hold → no dispatch
    assert mock_executor.dispatch.call_count == 0, (
        "executor.dispatch must NOT be called when already active (guard)"
    )

    # State must still be persisted every tick (guard-survival — hysteresis bookkeeping)
    assert len(event_store.state_calls) == 1, "async_set_execution_state must be called every tick"
    _evt_id, persisted = event_store.state_calls[0]
    assert persisted.get("status") == "active"


@pytest.mark.asyncio
async def test_guard_survives_across_two_ticks_via_persisted_state():
    """End-to-end guard test: two consecutive _tick calls with a persistent
    FakeEventStore — state from tick 1 must flow into tick 2 so the guard fires."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = _make_use_battery_event()  # status=idle at start
    event_store = FakeEventStore([event])
    store = FakeStore([_reading_at()])

    mock_executor = AsyncMock()
    mock_executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})

    def executor_for(inv_id):
        return mock_executor if inv_id == "inv-1" else None

    # Tick 1: activates, persists active state
    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)
    dispatched_tick1 = mock_executor.dispatch.call_count
    assert dispatched_tick1 >= 1, "tick 1 must dispatch (activate)"

    # Tick 2: FakeEventStore returns the persisted state (active) → evaluator
    # sees status=active → returns hold → no further dispatch
    mock_executor.dispatch.reset_mock()
    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)
    assert mock_executor.dispatch.call_count == 0, (
        "tick 2 must NOT dispatch — guard fired because persisted state (active) was read back"
    )


@pytest.mark.asyncio
async def test_tick3_deactivate_when_out_of_window():
    """After activation, going out of window → evaluator returns deactivate →
    restore commands dispatched, state reset to idle."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    # Already active (tick 1 + 2 happened before this tick)
    event = _make_use_battery_event(
        exec_state={
            "status": "active",
            "lastActivatedAt": "2026-06-29T10:00:00+00:00",
            # What the activation's ACKs reported (prevWorkMode, prevGridChargeEnabled).
            "previousWorkMode": 1,
            "previousTimerEnabled": True,
        }
    )
    event_store = FakeEventStore([event])
    store = FakeStore([_reading_at()])

    mock_executor = AsyncMock()
    mock_executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})

    def executor_for(inv_id):
        return mock_executor if inv_id == "inv-1" else None

    # now_utc is OUTSIDE the 10:00–11:00 window
    await _tick(store, event_store, executor_for, "UTC", _NOW_OUT_WINDOW)

    # Out-of-window + active → deactivate (restore commands for use_battery mode)
    assert mock_executor.dispatch.call_count >= 1, (
        "restore commands must be dispatched on deactivate"
    )

    # State must be persisted — status reset to idle
    assert len(event_store.state_calls) == 1
    _evt_id, persisted = event_store.state_calls[0]
    assert persisted.get("status") == "idle", (
        "execution state must be reset to idle after deactivate"
    )


@pytest.mark.asyncio
async def test_tick_skips_event_when_no_reading_for_inverter():
    """If no live reading exists for an event's inverter, the event is skipped
    without dispatching or persisting (no crash)."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = _make_use_battery_event(inverter_id="inv-missing")
    event_store = FakeEventStore([event])
    # Snapshot for a DIFFERENT inverter — inv-missing has no reading
    store = FakeStore([_reading_at("inv-other")])

    mock_executor = AsyncMock()

    def executor_for(_inv_id):
        return mock_executor

    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)

    assert mock_executor.dispatch.call_count == 0, "no dispatch when inverter has no reading"
    # No state calls — event was skipped entirely
    assert len(event_store.state_calls) == 0, "no state persist when event is skipped (no reading)"


@pytest.mark.asyncio
async def test_tick_disabled_event_is_skipped():
    """Disabled events (enabled=False) must not be evaluated or dispatched."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = _make_use_battery_event()
    event["enabled"] = False
    event_store = FakeEventStore([event])
    store = FakeStore([_reading_at()])

    mock_executor = AsyncMock()

    def executor_for(_inv_id):
        return mock_executor

    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)

    assert mock_executor.dispatch.call_count == 0, "disabled event must not dispatch"
    assert len(event_store.state_calls) == 0, "disabled event must not persist state"


@pytest.mark.asyncio
async def test_tick_per_event_error_isolation():
    """An exception in one event's evaluation must not prevent other events
    from being processed (per-event try/except)."""
    from custom_components.svitgrid.harvest.event_evaluator import EvaluatorDecision
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_bad = _make_use_battery_event("evt-bad", "inv-bad")
    event_good = _make_use_battery_event("evt-good", "inv-good")
    event_store = FakeEventStore([event_bad, event_good])
    store = FakeStore([_reading_at("inv-bad"), _reading_at("inv-good")])

    mock_executor = AsyncMock()
    mock_executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})

    def executor_for(_inv_id):
        return mock_executor

    good_decision = EvaluatorDecision(
        action="activate",
        commands=[("set_work_mode", {"workMode": 2})],
        new_state={"status": "active"},
    )

    call_count = 0

    def fake_evaluate(event, reading, exec_state, now_utc, tz, others=()):
        nonlocal call_count
        call_count += 1
        if event["id"] == "evt-bad":
            raise RuntimeError("simulated evaluation failure")
        return good_decision

    with patch(
        "custom_components.svitgrid.harvest.event_scheduler_loop.evaluate_event",
        side_effect=fake_evaluate,
    ):
        await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)

    # Good event must still be processed despite the bad one failing
    assert mock_executor.dispatch.call_count >= 1, (
        "good event must still dispatch after bad event error"
    )
    good_state_calls = [c for c in event_store.state_calls if c[0] == "evt-good"]
    assert len(good_state_calls) == 1, "good event state must be persisted"


# ─────────────────── async_setup_entry gate tests ─────────────────────────────

_ACTIVE_LIFECYCLE = {"state": "active", "reason": None, "since": None}

_HARVEST_INVERTER = {
    "inverter_id": "ha-island-inv",
    "entity_map": {},
    "command_recipes": [],
    "command_config": {},
    "brand": "Deye",
    "model": "SG04LP3",
    "phases": 3,
    "has_battery": True,
    "pv_strings": 2,
    "preset_id": None,
    "harvest_config": {
        "model_id": "deye_sg04lp3",
        "host": "10.0.0.5",
        "port": 8899,
        "slave_id": 1,
    },
}

_BASE_DATA = {
    "api_base": "https://api.example.com",
    "api_key": "test-key",
    "edge_device_id": "ed-1",
    "household_id": "h-island",
    "signing_key_id": "ha-home-01",
    "private_key_pem": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----\n",
    "public_key_hex": "04" + "a" * 128,
    "trusted_keys": [],
    "inverters": [_HARVEST_INVERTER],
}

_MINIMAL_SPEC = {
    "modelId": "deye_sg04lp3",
    "version": 1,
    "protocol": "solarman_v5",
    "port": 8899,
    "defaultSlaveId": 1,
    "reads": [],
    "derivations": [],
}


def _make_entry(cloud_ingest_enabled=None, entry_id="entry-island"):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    data = dict(_BASE_DATA)
    if cloud_ingest_enabled is not None:
        data["cloud_ingest_enabled"] = cloud_ingest_enabled
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="Svitgrid (island)",
        data=data,
        entry_id=entry_id,
    )


@pytest.fixture(autouse=True)
def _stub_store_side_effects():
    with (
        patch.object(ReadingStore, "get_lifecycle", AsyncMock(return_value=_ACTIVE_LIFECYCLE)),
        patch.object(ReadingStore, "prune_inverters_not_in", AsyncMock(return_value=0)),
    ):
        yield


@pytest.mark.asyncio
async def test_setup_entry_cloud_ingest_true_scheduler_not_spawned(
    hass, enable_custom_integrations
):
    """cloud_ingest_enabled=True → scheduler loop must NOT be spawned."""
    from custom_components.svitgrid import async_setup_entry

    entry = _make_entry(cloud_ingest_enabled=True, entry_id="entry-cloud-on")
    entry.add_to_hass(hass)

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_direct_harvest_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch(
            "custom_components.svitgrid.run_event_scheduler_loop", new_callable=AsyncMock
        ) as mock_scheduler,
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(return_value=dict(_MINIMAL_SPEC))
        client.get_preset = AsyncMock(return_value=None)

        ok = await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True
    assert mock_scheduler.call_count == 0, (
        "run_event_scheduler_loop must NOT be called when cloud_ingest_enabled=True"
    )


@pytest.mark.asyncio
async def test_setup_entry_cloud_ingest_false_scheduler_spawned_and_event_store_in_hass_data(
    hass, enable_custom_integrations
):
    """cloud_ingest_enabled=False → scheduler IS spawned + event_store in hass.data[DOMAIN]."""
    from custom_components.svitgrid import async_setup_entry
    from custom_components.svitgrid.island_event_store import IslandEventStore

    entry = _make_entry(cloud_ingest_enabled=False, entry_id="entry-island-off")
    entry.add_to_hass(hass)

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_direct_harvest_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock) as sender,
        patch(
            "custom_components.svitgrid.run_event_scheduler_loop", new_callable=AsyncMock
        ) as mock_scheduler,
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(return_value=dict(_MINIMAL_SPEC))
        client.get_preset = AsyncMock(return_value=None)

        ok = await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True

    # Sender must NOT have been spawned (island mode)
    assert sender.call_count == 0, "run_sender_loop must not be called in island mode"

    # Scheduler must have been spawned exactly once
    assert mock_scheduler.call_count == 1, (
        "run_event_scheduler_loop must be called exactly once when cloud_ingest_enabled=False"
    )

    # event_store must be populated in hass.data[DOMAIN]
    event_store = hass.data.get(DOMAIN, {}).get("event_store")
    assert event_store is not None, "hass.data[DOMAIN]['event_store'] must be set"
    assert isinstance(event_store, IslandEventStore), (
        "event_store must be an IslandEventStore instance"
    )

    # Scheduler receives the event_store as a keyword argument
    call_kwargs = mock_scheduler.call_args
    assert call_kwargs is not None
    # The scheduler is called with keyword args; accept either positional or keyword
    all_args = list(call_kwargs.args) + list(call_kwargs.kwargs.values())
    assert event_store in all_args, (
        "run_event_scheduler_loop must receive the event_store from hass.data"
    )
    # A rule's sockets are switched through the edge boxes (svitgrid D-2158).
    assert call_kwargs.kwargs.get("sockets") is not None


@pytest.mark.asyncio
async def test_unload_entry_removes_event_store_from_hass_data(hass, enable_custom_integrations):
    """async_unload_entry must remove 'event_store' from hass.data[DOMAIN] so the
    SQLite handle is released on a final unload. A subsequent async_setup_entry
    must be able to re-create it (reload path must not break)."""
    import asyncio as _asyncio

    from custom_components.svitgrid import async_setup_entry, async_unload_entry
    from custom_components.svitgrid.const import DOMAIN

    entry = _make_entry(cloud_ingest_enabled=False, entry_id="entry-unload-cleanup")
    entry.add_to_hass(hass)

    async def _never_return(**kwargs):
        await _asyncio.Event().wait()

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_direct_harvest_loop", side_effect=_never_return),
        patch("custom_components.svitgrid.run_command_loop", side_effect=_never_return),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", side_effect=_never_return),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_event_scheduler_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(return_value=dict(_MINIMAL_SPEC))
        client.get_preset = AsyncMock(return_value=None)

        ok = await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True
    # Verify event_store was populated during setup
    assert hass.data.get(DOMAIN, {}).get("event_store") is not None, (
        "event_store must be in hass.data[DOMAIN] after setup"
    )

    with (
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)),
    ):
        ok = await async_unload_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True
    # event_store must be removed from hass.data[DOMAIN] after unload
    assert hass.data.get(DOMAIN, {}).get("event_store") is None, (
        "event_store must be removed from hass.data[DOMAIN] after async_unload_entry"
    )


# ─────────────────── Dispatch failure handling ──────────────────────────────


def _failing_executor(exc: Exception) -> AsyncMock:
    executor = AsyncMock()
    executor.dispatch = AsyncMock(side_effect=exc)
    return executor


@pytest.mark.asyncio
async def test_failed_dispatch_does_not_mark_the_event_active():
    """A charge that never reached the inverter must not read as applied."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    executor = _failing_executor(KeyError("powerLimit"))

    await _tick(FakeStore([_reading_at()]), event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW)

    [(_id, state)] = event_store.state_calls
    assert state.get("status", "idle") != "active"
    # The shape the app already renders (CalendarEvent.lastCommandError).
    assert state["lastCommandError"] == {
        "command": "set_work_mode",
        "reason": "bad_payload",
        "at": _NOW_IN_WINDOW.isoformat(),
    }
    assert state["dispatchFailures"] == 1
    assert "dispatchRetryAt" in state


@pytest.mark.asyncio
async def test_failed_dispatch_retries_after_the_backoff_not_every_tick():
    from datetime import timedelta

    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    executor = _failing_executor(RuntimeError("verify_failed:142"))
    store = FakeStore([_reading_at()])

    def executor_for(_inv):
        return executor

    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW)
    calls_after_first = executor.dispatch.await_count

    # One tick later: still backing off — nothing dispatched.
    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW + timedelta(seconds=15))
    assert executor.dispatch.await_count == calls_after_first

    # After the backoff: retried, and the backoff grows.
    await _tick(store, event_store, executor_for, "UTC", _NOW_IN_WINDOW + timedelta(minutes=2))
    assert executor.dispatch.await_count > calls_after_first
    state = event_store._events["evt-1"]["executionState"]
    assert state["dispatchFailures"] == 2
    assert state["lastCommandError"]["reason"] == "readback_mismatch"


@pytest.mark.asyncio
async def test_retry_that_succeeds_activates_and_clears_the_backoff():
    from datetime import timedelta

    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    store = FakeStore([_reading_at()])
    executor = _failing_executor(RuntimeError("write timeout"))

    await _tick(store, event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW)
    executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})
    await _tick(
        store, event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW + timedelta(minutes=2)
    )

    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "active"
    assert "dispatchFailures" not in state
    assert "dispatchRetryAt" not in state
    # Kept, as the cloud keeps it: its timestamp tells an old failure apart.
    assert state["lastCommandError"]["reason"] == "write_failed"


@pytest.mark.asyncio
async def test_a_key_the_edge_box_does_not_know_is_recorded_as_unknown_key():
    """svitgrid D-2323: on an edge island the box refused the rule's write
    because it does not know the key of the phone that saved the rule. The
    app names that, so the reason stays `unknown_key`, not `write_failed`."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    store = FakeStore([_reading_at()])
    executor = _failing_executor(RuntimeError("unknown_key"))

    await _tick(store, event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW)

    state = event_store._events["evt-1"]["executionState"]
    assert state["dispatchFailures"] == 1
    assert state["lastCommandError"]["reason"] == "unknown_key"


@pytest.mark.asyncio
async def test_failed_dispatch_logs_once_per_event(caplog):
    from datetime import timedelta

    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    store = FakeStore([_reading_at()])
    executor = _failing_executor(KeyError("powerLimit"))

    with caplog.at_level("ERROR"):
        # Every tick inside the 10:00-11:00 window, several past the backoff.
        for minutes in (0, 0.25, 2, 5, 10, 20):
            now = _NOW_IN_WINDOW + timedelta(minutes=minutes)
            await _tick(store, event_store, lambda _i: executor, "UTC", now)

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "evt-1" in errors[0].getMessage()


@pytest.mark.asyncio
async def test_failed_restore_keeps_the_event_active_so_it_is_retried():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore(
        [_make_use_battery_event(exec_state={"status": "active", "previousWorkMode": 1})]
    )
    executor = _failing_executor(RuntimeError("write timeout"))

    await _tick(
        FakeStore([_reading_at()]), event_store, lambda _i: executor, "UTC", _NOW_OUT_WINDOW
    )

    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "active"
    assert state["lastCommandError"]["command"] == "set_work_mode"


@pytest.mark.asyncio
async def test_no_executor_is_a_dispatch_failure():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])

    await _tick(FakeStore([_reading_at()]), event_store, lambda _i: None, "UTC", _NOW_IN_WINDOW)

    state = event_store._events["evt-1"]["executionState"]
    assert state.get("status", "idle") != "active"
    assert state["lastCommandError"]["reason"] == "inverter_not_found"


# ─────────────────── Prior slot table: capture and restore ────────────────────

_TABLE = [
    {"start": 0, "end": 400, "power": 5000, "voltage": 5300, "soc": 20, "enable": 1},
    *[
        {
            "start": h * 400,
            "end": (h + 1) * 400 % 2400,
            "power": 5000,
            "voltage": 5300,
            "soc": 30,
            "enable": 0,
        }
        for h in range(1, 6)
    ],
]


def _charge_event(exec_state: dict | None = None) -> dict:
    event = _make_use_battery_event(exec_state=exec_state)
    event["mode"] = "battery_charge"
    event["config"] = {"chargeSource": "grid", "targetSoc": 100}
    return event


def _acking_executor(table: list) -> AsyncMock:
    """A WriteExecutor stand-in whose set_battery_charge ACK reports *table*."""
    executor = AsyncMock()

    async def _dispatch(name, payload):
        if name == "set_battery_charge":
            return {"written": [], "verified": True, "prevSlots": table}
        return {"written": [], "verified": True}

    executor.dispatch = AsyncMock(side_effect=_dispatch)
    return executor


def _sale_schedule(commands=None):
    event = _make_use_battery_event(start_time="00:00", end_time="01:55")
    event["mode"] = "sell_to_grid"
    event["signing"] = {
        "signature": "owner",
        "signingKeyId": "phone",
        "signedEventData": {
            "authorizedCommands": ["set_work_mode", "restore_work_mode", *(commands or [])]
        },
    }
    return event


_SALE_PAIR = ["set_battery_charge", "restore_battery_charge"]
_SALE_START = _NOW_IN_WINDOW.replace(hour=0, minute=0)
_SALE_END = _NOW_IN_WINDOW.replace(hour=1, minute=55)


def _sale_snapshot():
    # The measured SG04LP3 table starts at register 148. Bit 1 is generator
    # charge. Neither it nor the opaque bits or Gen target belong to the sale.
    words = [5, 600, 900, 1200, 1800, 2355]
    words += [24000] * 6 + [5300] * 6 + [(32 << 8) + 100] * 6 + [71, 7, 6, 6, 6, 6]
    return {
        "model_id": "deye_sg04lp3",
        "inverter_id": "inv-1",
        "start_register": 146,
        "registers": [255, 0, *words],
        "read_at": _SALE_START.isoformat(),
    }


async def _sale_tick(event_store, executor, now, snapshot, edge=False):
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    source = (
        {
            "inverter_for": lambda _: {"modelId": "deye_sg04lp3"},
            "settings_for": AsyncMock(return_value=snapshot),
        }
        if edge
        else {
            "model_for": lambda _: "deye_sg04lp3",
            "native_settings_for": lambda _: snapshot,
        }
    )
    await _tick(FakeStore([_reading_at()]), event_store, lambda _: executor, "UTC", now, **source)
    return event_store._events["evt-1"]["executionState"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edge", [False, True])
async def test_sale_pauses_only_overlapping_grid_charge_and_restores_the_owner(edge):
    sale = _sale_schedule(_SALE_PAIR)
    events = FakeEventStore([sale])
    executor = _acking_executor([])
    snapshot = _sale_snapshot()
    first = await _sale_tick(events, executor, _SALE_START, snapshot, edge)
    calls = [call.args for call in executor.dispatch.await_args_list]
    assert [c for c, _ in calls] == ["set_work_mode", "set_battery_charge"]
    paused = calls[1][1]["prevSlots"]
    assert [s["enable"] for s in paused] == [70, 7, 6, 6, 6, 6]
    assert paused[0] == {
        "start": 5,
        "end": 600,
        "soc": 100,
        "genSoc": 32,
        "power": 24000,
        "voltage": 5300,
        "enable": 70,
    }
    assert first["sellGridCharge"] == {
        "state": "paused",
        "windows": [{"start": "00:05", "end": "06:00"}],
    }
    executor.dispatch.reset_mock()
    await _sale_tick(events, executor, _SALE_START.replace(minute=9), snapshot, edge)
    executor.dispatch.assert_not_awaited()
    last = await _sale_tick(events, executor, _SALE_END, snapshot, edge)
    restored = dict(call.args for call in executor.dispatch.await_args_list)
    assert restored["restore_battery_charge"]["prevSlots"] == [
        {**paused[0], "enable": 71},
        *paused[1:],
    ]
    assert "sellGridCharge" not in last


@pytest.mark.asyncio
@pytest.mark.parametrize("commands", [[], _SALE_PAIR[:1], _SALE_PAIR[1:]])
async def test_sale_with_old_signature_warns_and_does_not_touch_charge(commands):
    executor = _acking_executor([])
    events = FakeEventStore([_sale_schedule(commands)])
    state = await _sale_tick(events, executor, _SALE_START, _sale_snapshot())
    executor.dispatch.assert_awaited_once_with("set_work_mode", {"workMode": 0})
    assert state["sellGridCharge"] == {"state": "needs_save"}
    assert "prevSlots" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["old", "partial", "other", "off", "invalid", "adjacent"])
async def test_sale_skips_an_unconfirmed_table_or_no_conflict(case):
    executor = _acking_executor([])
    snapshot = _sale_snapshot()
    sale = _sale_schedule(_SALE_PAIR)
    if case == "old":
        snapshot["read_at"] = "2020-01-01T00:00:00Z"
    if case == "partial":
        snapshot["registers"].pop()
    if case == "other":
        snapshot["inverter_id"] = "different"
    if case == "off":
        snapshot["registers"][0] = 254
    if case == "invalid":
        snapshot["registers"][2] = 2261
    if case == "adjacent":
        sale["schedule"]["endTime"] = "00:05"
    events = FakeEventStore([sale])
    state = await _sale_tick(events, executor, _SALE_START, snapshot)
    executor.dispatch.assert_awaited_once_with("set_work_mode", {"workMode": 0})
    assert "sellGridCharge" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [{"ok": False}, {"verified": False}, TimeoutError()])
async def test_sale_retries_an_unconfirmed_pause_once_without_losing_the_owner(failure):
    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    executor = AsyncMock()
    work = {"verified": True, "prevWorkMode": 2}
    executor.dispatch.side_effect = [work, failure, work, {"verified": True}]
    snapshot = _sale_snapshot()
    first = await _sale_tick(events, executor, _SALE_START, snapshot)
    assert first.get("status") != "active"
    assert "sellGridCharge" not in first
    assert first["prevSlots"][0]["enable"] == 71
    executor.dispatch.reset_mock()
    active = await _sale_tick(events, executor, _SALE_START.replace(minute=1), snapshot)
    assert active["sellGridCharge"]["state"] == "paused"
    assert [c.args[0] for c in executor.dispatch.await_args_list] == [
        "set_work_mode",
        "set_battery_charge",
    ]
    assert active["prevSlots"][0]["enable"] == 71


@pytest.mark.asyncio
async def test_sale_does_not_suspend_charge_when_selling_first_fails():
    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    executor = AsyncMock()
    executor.dispatch.side_effect = [TimeoutError(), {"verified": True}]
    first = await _sale_tick(events, executor, _SALE_START, _sale_snapshot())
    assert "salePausedSlots" not in first
    executor.dispatch.assert_awaited_once_with("set_work_mode", {"workMode": 0})


@pytest.mark.asyncio
async def test_sale_ends_after_a_lost_pause_ack_and_a_failed_restore():
    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    executor = AsyncMock()
    work = {"verified": True, "prevWorkMode": 2}
    executor.dispatch.side_effect = [
        work,
        TimeoutError(),
        work,
        {"verified": False},
        work,
        {"verified": True},
    ]
    snapshot = _sale_snapshot()
    first = await _sale_tick(events, executor, _SALE_START, snapshot)
    assert "sellGridCharge" not in first
    snapshot["registers"][-6] = 70
    pending = await _sale_tick(events, executor, _SALE_END, snapshot)
    assert pending["sellGridCharge"] == {"state": "restoring"}
    assert pending["prevSlots"][0]["enable"] == 71
    done = await _sale_tick(events, executor, _SALE_END.replace(minute=58), snapshot)
    assert "sellGridCharge" not in done
    restores = [
        c.args[1]["prevSlots"]
        for c in executor.dispatch.await_args_list
        if c.args[0] == "restore_battery_charge"
    ]
    assert [r[0]["enable"] for r in restores] == [71, 71]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "expire"])
@pytest.mark.parametrize("own_slot", [True, False])
async def test_sale_keeps_confirmed_owner_changes_on_release(ending, own_slot):
    from custom_components.svitgrid.harvest.event_scheduler_loop import request_removal

    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    executor = _acking_executor([])
    snapshot = _sale_snapshot()
    await _sale_tick(events, executor, _SALE_START, snapshot)
    executor.dispatch.reset_mock()
    snapshot["registers"][-6] = 70
    snapshot["registers"][-12 if own_slot else -11] = (40 << 8) + 85
    snapshot["read_at"] = _SALE_START.replace(minute=42).isoformat()
    if ending == "cancel":
        assert await request_removal(events, "evt-1", "disable") == "pending"
    state = await _sale_tick(events, executor, _SALE_END, snapshot)
    assert "salePausedSlots" not in state
    assert "sellGridCharge" not in state
    writes = dict(c.args for c in executor.dispatch.await_args_list)
    if own_slot:
        assert "restore_battery_charge" not in writes
    else:
        table = writes["restore_battery_charge"]["prevSlots"]
        assert table[0]["enable"] == 71
        assert table[1]["soc"] == 85
        assert table[1]["genSoc"] == 40


@pytest.mark.asyncio
async def test_sale_returns_grid_bit_with_the_owners_updated_generator_byte_and_adjacent_boundary():
    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    executor = _acking_executor([])
    snapshot = _sale_snapshot()
    await _sale_tick(events, executor, _SALE_START, snapshot)
    executor.dispatch.reset_mock()
    snapshot["registers"][-6] = 70
    snapshot["registers"][-12] = (41 << 8) + 100
    snapshot["registers"][3] = 530
    snapshot["read_at"] = _SALE_START.replace(minute=42).isoformat()
    await _sale_tick(events, executor, _SALE_END, snapshot)
    restores = dict(c.args for c in executor.dispatch.await_args_list)
    first = restores["restore_battery_charge"]["prevSlots"][0]
    assert first["genSoc"] == 41
    assert first["end"] == 530
    assert first["enable"] == 71


@pytest.mark.asyncio
async def test_sale_reconciles_a_lost_ack_with_a_new_table_without_replaying_the_pause():
    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    executor = AsyncMock()
    work = {"verified": True, "prevWorkMode": 2}
    executor.dispatch.side_effect = [work, TimeoutError(), work, work, {"verified": True}]
    snapshot = _sale_snapshot()
    await _sale_tick(events, executor, _SALE_START, snapshot)
    snapshot["registers"][-6] = 70
    snapshot["read_at"] = _SALE_START.replace(minute=1).isoformat()
    executor.dispatch.reset_mock()
    state = await _sale_tick(events, executor, _SALE_START.replace(minute=2), snapshot)
    executor.dispatch.assert_awaited_once_with("set_work_mode", {"workMode": 0})
    assert state["sellGridCharge"]["state"] == "paused"
    assert state["prevSlots"][0]["enable"] == 71
    await _sale_tick(events, executor, _SALE_END, snapshot)
    assert executor.dispatch.await_args.args[1]["prevSlots"][0]["enable"] == 71


@pytest.mark.asyncio
async def test_sale_does_not_replay_the_pause_after_the_owner_changes_the_slot_during_backoff():
    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    executor = AsyncMock()
    work = {"verified": True, "prevWorkMode": 2}
    executor.dispatch.side_effect = [work, TimeoutError(), work, work]
    snapshot = _sale_snapshot()
    await _sale_tick(events, executor, _SALE_START, snapshot)
    snapshot["registers"][-6] = 70
    snapshot["registers"][-12] = (32 << 8) + 88
    snapshot["read_at"] = _SALE_START.replace(minute=1).isoformat()
    executor.dispatch.reset_mock()
    state = await _sale_tick(events, executor, _SALE_START.replace(minute=2), snapshot)
    assert "sellGridCharge" not in state
    await _sale_tick(events, executor, _SALE_END, snapshot)
    assert all(c.args[0] not in _SALE_PAIR for c in executor.dispatch.await_args_list)


@pytest.mark.asyncio
async def test_sale_sg04lp3_real_writer_changes_only_the_requested_words_and_reads_them_back():
    from types import SimpleNamespace

    from custom_components.svitgrid.harvest.register_spec import RegisterSpec
    from custom_components.svitgrid.harvest.spec_source import load_bundled_spec
    from custom_components.svitgrid.harvest.write_executor import WriteExecutor
    from tests.harvest.test_write_program import _CFG, _Inverter, _patches

    spec = RegisterSpec.from_dict(load_bundled_spec("deye_sg04lp3"))
    settings = _sale_snapshot()
    initial = {142: 2, **dict(enumerate(settings["registers"], 146))}
    inverter = _Inverter(initial)
    executor = WriteExecutor(object(), SimpleNamespace(spec=spec), _CFG)
    events = FakeEventStore([_sale_schedule(_SALE_PAIR)])
    reads, blocks, writes = _patches(inverter)
    with reads, blocks, writes:
        state = await _sale_tick(events, executor, _SALE_START, settings)
        assert state["sellGridCharge"]["state"] == "paused"
        assert inverter.registers == {**initial, 142: 0, 172: 70}
        settings["registers"][-6] = 70
        settings["read_at"] = _SALE_START.replace(minute=1).isoformat()
        await _sale_tick(events, executor, _SALE_END, settings)
        assert inverter.registers == initial


@pytest.mark.asyncio
@pytest.mark.parametrize("start,end", [("22:00", "06:01"), ("00:00", "24:00")])
async def test_sale_spanning_both_charging_slots_returns_both(start, end):
    event = _sale_schedule(_SALE_PAIR)
    event["schedule"].update(startTime=start, endTime=end)
    events = FakeEventStore([event])
    executor = _acking_executor([])
    settings = _sale_snapshot()
    state = await _sale_tick(events, executor, _SALE_START, settings, True)
    assert [r["enable"] for r in state["salePausedSlots"]] == [70, 6, 6, 6, 6, 6]
    assert [r["enable"] for r in state["prevSlots"]] == [71, 7, 6, 6, 6, 6]


@pytest.mark.asyncio
async def test_sale_edge_keeps_the_phone_signature_on_both_table_commands():
    sale = _sale_schedule(_SALE_PAIR)
    events = FakeEventStore([sale])
    executor = AsyncMock()
    executor.relays_signature = True
    executor.dispatch.return_value = {"commandId": "confirmed", "prevWorkMode": 2}
    settings = _sale_snapshot()
    await _sale_tick(events, executor, _SALE_START, settings, True)
    settings["registers"][-6] = 70
    await _sale_tick(events, executor, _SALE_END, settings, True)
    relayed = [c for c in executor.dispatch.await_args_list if c.args[0] in _SALE_PAIR]
    assert [c.args[0] for c in relayed] == _SALE_PAIR
    assert all(c.kwargs["signing"] == sale["signing"] for c in relayed)


@pytest.mark.asyncio
async def test_activation_keeps_the_prior_table_the_ack_reports():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_charge_event()])
    executor = _acking_executor(_TABLE)

    await _tick(FakeStore([_reading_at()]), event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW)

    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "active"
    assert state["prevSlots"] == _TABLE


@pytest.mark.asyncio
async def test_window_end_writes_the_captured_table_back():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_charge_event()])
    executor = _acking_executor(_TABLE)
    store = FakeStore([_reading_at()])

    await _tick(store, event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW)
    await _tick(store, event_store, lambda _i: executor, "UTC", _NOW_OUT_WINDOW)

    assert executor.dispatch.await_args_list[-1].args == (
        "restore_battery_charge",
        {"prevSlots": _TABLE},
    )
    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "idle"
    assert "prevSlots" not in state


@pytest.mark.asyncio
async def test_a_restore_with_no_table_and_no_executor_still_ends_the_event():
    """Nothing to write is not a dispatch failure, even with no executor."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_charge_event(exec_state={"status": "active"})])

    await _tick(FakeStore([_reading_at()]), event_store, lambda _i: None, "UTC", _NOW_OUT_WINDOW)

    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "idle"
    assert state["lastCommandError"]["reason"] == "prev_read_failed"
    assert "dispatchRetryAt" not in state


# ─────────────────── Cancel from the app: restore, then remove ────────────────


@pytest.mark.asyncio
async def test_deleting_an_active_charge_restores_the_table_then_deletes():
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        request_removal,
        settle_removal,
    )

    event_store = FakeEventStore([_charge_event({"status": "active", "prevSlots": _TABLE})])
    executor = _acking_executor(_TABLE)

    assert await request_removal(event_store, "evt-1", "delete") == "pending"
    # Still held until the restore lands, and marked so the app's list hides it.
    assert event_store._events["evt-1"]["executionState"]["pendingRemoval"] == "delete"

    await settle_removal(event_store, lambda _i: executor, "evt-1", _NOW_IN_WINDOW)

    executor.dispatch.assert_awaited_once_with("restore_battery_charge", {"prevSlots": _TABLE})
    assert "evt-1" not in event_store._events


@pytest.mark.asyncio
async def test_deleting_an_idle_event_writes_nothing():
    from custom_components.svitgrid.harvest.event_scheduler_loop import request_removal

    event_store = FakeEventStore([_charge_event({"status": "idle"})])

    assert await request_removal(event_store, "evt-1", "delete") == "done"
    assert "evt-1" not in event_store._events


@pytest.mark.asyncio
async def test_a_failed_cancel_restore_is_kept_and_retried_by_the_tick():
    from datetime import timedelta

    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        _tick,
        request_removal,
        settle_removal,
    )

    event_store = FakeEventStore([_charge_event({"status": "active", "prevSlots": _TABLE})])
    broken = _failing_executor(RuntimeError("write timeout"))

    await request_removal(event_store, "evt-1", "delete")
    await settle_removal(event_store, lambda _i: broken, "evt-1", _NOW_IN_WINDOW)

    state = event_store._events["evt-1"]["executionState"]
    assert state["pendingRemoval"] == "delete"
    assert state["status"] == "active"
    assert state["lastCommandError"]["command"] == "restore_battery_charge"
    assert state["lastCommandError"]["reason"] == "write_failed"

    # The tick retries after the backoff, with no live reading needed, and the
    # cancelled event is never evaluated (it would re-activate in its window).
    executor = _acking_executor(_TABLE)
    await _tick(
        FakeStore([]),
        event_store,
        lambda _i: executor,
        "UTC",
        _NOW_IN_WINDOW + timedelta(minutes=2),
    )
    executor.dispatch.assert_awaited_once_with("restore_battery_charge", {"prevSlots": _TABLE})
    assert "evt-1" not in event_store._events


@pytest.mark.asyncio
async def test_disabling_an_active_charge_restores_and_keeps_it_idle():
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        request_removal,
        settle_removal,
    )

    event_store = FakeEventStore([_charge_event({"status": "active", "prevSlots": _TABLE})])
    executor = _acking_executor(_TABLE)

    assert await request_removal(event_store, "evt-1", "disable") == "pending"
    await settle_removal(event_store, lambda _i: executor, "evt-1", _NOW_IN_WINDOW)

    executor.dispatch.assert_awaited_once_with("restore_battery_charge", {"prevSlots": _TABLE})
    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "idle"
    assert "pendingRemoval" not in state
    assert "prevSlots" not in state


# ───────── The phone's signature reaches the box (edge island, svitgrid#1232) ─────────

_SIGNING = {
    "signedEventData": {"id": "evt-1", "mode": "use_battery"},
    "signature": "MEUCIQ",
    "signingKeyId": "phone-1",
}


class _RecordingExecutor:
    """Records each dispatch and the signing keyword it got."""

    def __init__(self, relays_signature: bool) -> None:
        self.relays_signature = relays_signature
        self.calls: list[tuple[str, dict, dict]] = []

    async def dispatch(self, command_name, payload, **kwargs):
        self.calls.append((command_name, payload, kwargs))
        return {"written": [], "verified": True}


class _RecordingQueue:
    """An edge command queue that records enqueues and never acks."""

    def __init__(self) -> None:
        self.enqueued: list = []

    async def async_enqueue(self, *args, **kwargs):
        self.enqueued.append((args, kwargs))
        return 1

    async def async_wait(self, command_id, timeout_s):
        return None


@pytest.mark.asyncio
async def test_tick_passes_event_signing_to_dispatch():
    """An executor that relays to the box gets the event's stored signature,
    untouched, on every command of the activation."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = {**_make_use_battery_event(), "signing": _SIGNING}
    executor = _RecordingExecutor(relays_signature=True)

    await _tick(
        FakeStore([_reading_at()]),
        FakeEventStore([event]),
        lambda inv_id: executor if inv_id == "inv-1" else None,
        "UTC",
        _NOW_IN_WINDOW,
    )

    assert executor.calls, "the activation must dispatch"
    assert all(kwargs == {"signing": _SIGNING} for _, _, kwargs in executor.calls)


@pytest.mark.asyncio
async def test_tick_calls_a_local_executor_as_before():
    """An executor that writes locally is called without the keyword."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = {**_make_use_battery_event(), "signing": _SIGNING}
    executor = _RecordingExecutor(relays_signature=False)

    await _tick(
        FakeStore([_reading_at()]),
        FakeEventStore([event]),
        lambda inv_id: executor,
        "UTC",
        _NOW_IN_WINDOW,
    )

    assert executor.calls
    assert all(kwargs == {} for _, _, kwargs in executor.calls)


@pytest.mark.asyncio
async def test_cancel_restore_passes_event_signing_to_dispatch():
    """The restore of an event the app cancelled carries the event's signature too."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        REMOVAL_DELETE,
        REMOVAL_KEY,
        _tick,
    )

    event = {
        **_make_use_battery_event(
            exec_state={
                "status": "active",
                "lastActivatedAt": "2026-06-29T10:00:00+00:00",
                "previousWorkMode": 1,
                "previousTimerEnabled": True,
                REMOVAL_KEY: REMOVAL_DELETE,
            }
        ),
        "signing": _SIGNING,
    }
    executor = _RecordingExecutor(relays_signature=True)

    await _tick(
        FakeStore([_reading_at()]),
        FakeEventStore([event]),
        lambda inv_id: executor,
        "UTC",
        _NOW_IN_WINDOW,
    )

    assert executor.calls, "the cancel must restore"
    assert all(kwargs == {"signing": _SIGNING} for _, _, kwargs in executor.calls)


@pytest.mark.asyncio
async def test_legacy_event_without_signing_records_unsigned_write_once(caplog):
    """An event stored before 0.26.0 has no signature. On an edge box its
    writes are refused before they are queued, the event records
    `unsigned_write` once, and the backoff keeps the next tick from retrying."""
    import logging

    from custom_components.svitgrid.executors.edge_box import EdgeBoxExecutor
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = _make_use_battery_event()  # no "signing": written by 0.25.0
    event_store = FakeEventStore([event])
    queue = _RecordingQueue()
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    with caplog.at_level(logging.ERROR):
        await _tick(
            FakeStore([_reading_at()]), event_store, lambda _: executor, "UTC", _NOW_IN_WINDOW
        )
        await _tick(
            FakeStore([_reading_at()]),
            event_store,
            lambda _: executor,
            "UTC",
            _NOW_IN_WINDOW.replace(second=15),
        )

    assert queue.enqueued == [], "a write the box would refuse is never queued"
    state = event_store._events["evt-1"]["executionState"]
    assert state["lastCommandError"]["reason"] == "unsigned_write"
    assert state["dispatchFailures"] == 1
    assert state.get("status") != "active"
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1


_PI30_EDGE = {"modelId": "edecoa_em_624a", "transport": "pi30_serial", "protocolId": "pi30"}
_PI30_PREV = {"protocol": "pi30", "outputPriority": 2, "chargerPriority": 3}


def _pi30_for(inv_id):
    return _PI30_EDGE if inv_id == "inv-1" else None


@pytest.mark.asyncio
@pytest.mark.parametrize("number", [1, 2, 3, 4, 5, 6, 7, 11, "11", True, None])
async def test_smg_map_limits_saved_priority_events(number):
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    inv = {"modelId": "anenji_anj_4200", "protocolId": "eybond_at"}
    snapshot = {
        "kind": "smg",
        "model_id": inv["modelId"],
        "inverter_id": "inv-1",
        "body": {"protocolNumber": number},
    }
    events = FakeEventStore([_make_use_battery_event()])
    executor = AsyncMock()
    executor.dispatch.return_value = {"prev": {"protocol": "smg2"}, "commandId": "c1"}
    await _tick(
        FakeStore([_reading_at()]),
        events,
        lambda _: executor,
        "UTC",
        _NOW_IN_WINDOW,
        lambda _: inv,
        settings_for=AsyncMock(return_value=snapshot),
    )
    if number == 11:
        executor.dispatch.assert_awaited_once()
        assert executor.dispatch.call_args.args[0] == "apply_priority_profile"
    else:
        executor.dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_edge_priority_brand_event_applies_the_profile():
    """A use_battery event on an adopted PI30 box applies battery_first until
    the window end plus the margin, once per occurrence (svitgrid#1254)."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    store = FakeStore([_reading_at()])
    mock_executor = AsyncMock()
    mock_executor.dispatch.return_value = {"prev": _PI30_PREV, "commandId": "cmd-apply-1"}

    await _tick(store, event_store, lambda _i: mock_executor, "UTC", _NOW_IN_WINDOW, _pi30_for)
    later = datetime(2026, 6, 29, 10, 31, 0, tzinfo=UTC)
    await _tick(store, event_store, lambda _i: mock_executor, "UTC", later, _pi30_for)

    window_end_s = int(datetime(2026, 6, 29, 11, 0, 0, tzinfo=UTC).timestamp())
    mock_executor.dispatch.assert_awaited_once()
    assert mock_executor.dispatch.call_args.args == (
        "apply_priority_profile",
        {"profile": "battery_first", "revertAt": window_end_s + 600},
    )
    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "active"
    assert state["priorityRevertAt"] == window_end_s + 600


@pytest.mark.asyncio
async def test_restore_carries_prev_and_cmd_id_from_the_apply_ack():
    """The apply's ack stores the owner's values and the queued command's id,
    and the window end sends both back to the box (svitgrid#1254)."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    store = FakeStore([_reading_at()])
    mock_executor = AsyncMock()
    mock_executor.dispatch.return_value = {"prev": _PI30_PREV, "commandId": "cmd-apply-1"}

    await _tick(store, event_store, lambda _i: mock_executor, "UTC", _NOW_IN_WINDOW, _pi30_for)
    state = event_store._events["evt-1"]["executionState"]
    assert state["priorityProfilePrev"] == _PI30_PREV
    assert state["priorityApplyCmdId"] == "cmd-apply-1"

    mock_executor.dispatch.reset_mock()
    mock_executor.dispatch.return_value = {"commandId": "cmd-restore-1"}
    await _tick(store, event_store, lambda _i: mock_executor, "UTC", _NOW_OUT_WINDOW, _pi30_for)

    mock_executor.dispatch.assert_awaited_once()
    assert mock_executor.dispatch.call_args.args == (
        "restore_priority_profile",
        {"prev": _PI30_PREV, "cmdId": "cmd-apply-1"},
    )
    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "idle"
    assert "priorityProfilePrev" not in state
    assert "priorityApplyCmdId" not in state


@pytest.mark.asyncio
async def test_no_stored_prev_sends_no_restore():
    """An apply whose ack carried no prev leaves nothing true to restore: the
    window end sends nothing and records why (svitgrid#1254)."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_make_use_battery_event()])
    store = FakeStore([_reading_at()])
    mock_executor = AsyncMock()
    mock_executor.dispatch.return_value = {"commandId": "cmd-apply-1"}

    await _tick(store, event_store, lambda _i: mock_executor, "UTC", _NOW_IN_WINDOW, _pi30_for)
    assert "priorityProfilePrev" not in event_store._events["evt-1"]["executionState"]

    mock_executor.dispatch.reset_mock()
    await _tick(store, event_store, lambda _i: mock_executor, "UTC", _NOW_OUT_WINDOW, _pi30_for)

    mock_executor.dispatch.assert_not_awaited()
    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "idle"
    assert state["lastCommandError"] == {
        "command": "restore_priority_profile",
        "reason": "prev_read_failed",
        "at": _NOW_OUT_WINDOW.isoformat(),
    }


@pytest.mark.asyncio
async def test_cancelling_a_priority_event_restores_prev():
    """Deleting an active priority-profile event hands the owner's values back
    with restore_priority_profile, never a Deye restore (svitgrid#1254)."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        request_removal,
        settle_removal,
    )

    state = {
        "status": "active",
        "priorityProfileControlled": True,
        "priorityProfilePrev": _PI30_PREV,
        "priorityApplyCmdId": "cmd-apply-1",
    }
    event_store = FakeEventStore([_make_use_battery_event(exec_state=state)])
    mock_executor = AsyncMock()

    assert await request_removal(event_store, "evt-1", "delete") == "pending"
    await settle_removal(event_store, lambda _i: mock_executor, "evt-1", _NOW_IN_WINDOW)

    mock_executor.dispatch.assert_awaited_once()
    assert mock_executor.dispatch.call_args.args == (
        "restore_priority_profile",
        {"prev": _PI30_PREV, "cmdId": "cmd-apply-1"},
    )
    assert "evt-1" not in event_store._events


_QPIRI = (
    "230.0 30.4 230.0 50.0 30.4 7000 6200 48.0 48.0 46.0 53.5 52.5 2 30 050 0 2 2 6 01 0 0 51.0 0 1"
)


@pytest.mark.asyncio
async def test_edge_threshold_event_reads_the_owners_voltages_from_the_box_settings():
    """A pi30_thresholds rule on an adopted PI30 box takes the owner's voltages
    from the settings the box posted, and puts them back at the window end
    (svitgrid#1255)."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event = {
        "id": "evt-1",
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "custom",
        "schedule": {"startTime": "10:00", "endTime": "11:00", "recurrence": "daily"},
        "config": {
            "customActions": [
                {"type": "pi30_thresholds", "backToGridVoltage": 46, "backToBatteryVoltage": 54}
            ],
            "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 60}],
            "sustainMinutes": 0,
        },
        "executionState": {"status": "pending_condition"},
    }
    event_store = FakeEventStore([event])
    store = FakeStore([_reading_at()])
    mock_executor = AsyncMock()
    mock_executor.dispatch.return_value = {"commandId": "cmd-1"}
    asked = []

    async def settings_for(inverter_id):
        asked.append(inverter_id)
        body = {"protocol": "pi30", "qpiri": _QPIRI}
        return {"inverter_id": inverter_id, "kind": "pi30", "body": body}

    await _tick(
        store,
        event_store,
        lambda _i: mock_executor,
        "UTC",
        _NOW_IN_WINDOW,
        _pi30_for,
        settings_for,
    )
    assert asked == ["inv-1"]
    assert mock_executor.dispatch.call_args.args == (
        "set_pi30_thresholds",
        {"backToGridVoltage": 46, "backToBatteryVoltage": 54},
    )
    state = event_store._events["evt-1"]["executionState"]
    assert state["status"] == "active"
    prior = {"backToGridVoltage": 48.0, "backToBatteryVoltage": 51.0}
    assert state["customSnapshot"] == {"previousPi30Thresholds": prior}

    mock_executor.dispatch.reset_mock()
    await _tick(
        store,
        event_store,
        lambda _i: mock_executor,
        "UTC",
        _NOW_OUT_WINDOW,
        _pi30_for,
        settings_for,
    )
    mock_executor.dispatch.assert_awaited_once()
    assert mock_executor.dispatch.call_args.args == ("restore_pi30_thresholds", prior)
    assert "customSnapshot" not in event_store._events["evt-1"]["executionState"]


# ───────────── Start and stop notices (svitgrid D-2151) ─────────────


def _ok_executor():
    executor = AsyncMock()
    executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})
    return executor


@pytest.mark.asyncio
async def test_notify_on_start_stop_reports_each_applied_transition():
    """The notice follows a transition that reached the inverter, as the
    cloud's notifyEventStarted and notifyEventEnded do."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    notices = []

    async def on_notice(event, phase):
        notices.append((event["id"], phase))

    event = _make_use_battery_event()
    event["config"] = {"notifyOnStartStop": True}
    event_store = FakeEventStore([event])
    store = FakeStore([_reading_at()])
    executor = _ok_executor()

    await _tick(store, event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW, on_notice=on_notice)
    await _tick(store, event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW, on_notice=on_notice)
    await _tick(
        store, event_store, lambda _i: executor, "UTC", _NOW_OUT_WINDOW, on_notice=on_notice
    )
    assert notices == [("evt-1", "started"), ("evt-1", "ended")]


@pytest.mark.asyncio
async def test_no_notice_without_the_setting_or_on_a_failed_dispatch():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    notices = []

    async def on_notice(event, phase):
        notices.append((event["id"], phase))

    quiet = _make_use_battery_event()
    await _tick(
        FakeStore([_reading_at()]),
        FakeEventStore([quiet]),
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        on_notice=on_notice,
    )
    loud = _make_use_battery_event()
    loud["config"] = {"notifyOnStartStop": True}
    await _tick(
        FakeStore([_reading_at()]),
        FakeEventStore([loud]),
        lambda _i: _failing_executor(KeyError("powerLimit")),
        "UTC",
        _NOW_IN_WINDOW,
        on_notice=on_notice,
    )
    assert notices == []


@pytest.mark.asyncio
async def test_a_failing_notice_never_stops_the_tick():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    async def on_notice(event, phase):
        raise RuntimeError("telegram down")

    event = _make_use_battery_event()
    event["config"] = {"notifyOnStartStop": True}
    event_store = FakeEventStore([event])
    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        on_notice=on_notice,
    )
    assert event_store.state_calls[-1][1]["status"] == "active"


# ───────── A rule switches Zigbee sockets on an edge island (svitgrid D-2158) ─────────


class _FakeSockets:
    """The scheduler's socket switcher: a roster, and the switches it queued."""

    def __init__(self, roster, *, available=True, skip=()):
        self._roster = roster
        self._available = available
        self._skip = list(skip)
        self.switched: list = []

    async def async_available(self):
        return self._available

    async def async_roster(self, *, owner_since_ms=None):
        return list(self._roster)

    async def async_switch(self, event, sends):
        self.switched.append((event.get("id"), [(d["id"], on) for d, on in sends]))
        return list(self._skip)


class _FakeJournal:
    def __init__(self):
        self.rows: list[dict] = []

    async def async_record(self, **fields):
        self.rows.append(fields)


def _socket_row(device_id, on=True, adopted=True):
    return {
        "id": device_id,
        "deviceId": "EC-1",
        "addr": "0x0001",
        "endpoint": 1,
        "on": on,
        "reachable": True,
        "caps": None,
        "sensor": False,
        "pendingOn": False,
        "boxAdopted": adopted,
    }


def _socket_rule(actions, exec_state=None):
    # Its condition (none) has held since 10:00, so the rule activates.
    pending = {"status": "pending_condition", "conditionMetSince": "2026-06-29T10:00:00+00:00"}
    event = _make_use_battery_event(exec_state=exec_state or pending)
    event.update(mode="custom", config={"customActions": actions}, signing=_SIGNING)
    return event


_BOILER_OFF = {
    "type": "smart_device",
    "deviceIds": ["boiler"],
    "activeState": False,
    "restoreState": True,
}


@pytest.mark.asyncio
async def test_a_rule_switches_its_socket_and_records_the_baseline():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler", on=True)])
    event_store = FakeEventStore([_socket_rule([_BOILER_OFF])])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched == [("evt-1", [("boiler", False)])]
    state = event_store.state_calls[-1][1]
    assert state["status"] == "active"
    assert state["socketBaselines"] == {"boiler": True}


@pytest.mark.asyncio
async def test_a_rule_hands_its_socket_back_when_its_window_ends():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler", on=False)])
    active = {
        "status": "active",
        "lastActivatedAt": "2026-06-29T10:00:00+00:00",
        "socketBaselines": {"boiler": True},
    }
    event_store = FakeEventStore([_socket_rule([_BOILER_OFF], exec_state=active)])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_OUT_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched == [("evt-1", [("boiler", True)])]
    state = event_store.state_calls[-1][1]
    assert state["status"] == "idle"
    assert "socketBaselines" not in state


@pytest.mark.asyncio
async def test_a_socket_on_no_adopted_board_is_skipped_into_the_rules_history():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler", adopted=False)])
    journal = _FakeJournal()
    action = {**_BOILER_OFF, "deviceIds": ["boiler", "gone"]}

    await _tick(
        FakeStore([_reading_at()]),
        FakeEventStore([_socket_rule([action])]),
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        journal=journal,
        sockets=sockets,
    )

    assert sockets.switched == [("evt-1", [])]
    skips = [r for r in journal.rows if r["command"] == "set_state"]
    assert [(r["status"], r["payload"], r["result"]) for r in skips] == [
        (
            "skipped",
            {"smartDeviceId": "boiler", "on": False},
            {"rulePhase": "start", "reason": "edge_device_missing"},
        ),
        (
            "skipped",
            {"smartDeviceId": "gone", "on": False},
            {"rulePhase": "start", "reason": "socket_not_found"},
        ),
    ]


@pytest.mark.asyncio
async def test_no_socket_is_switched_while_the_inverter_write_failed():
    """The transition is retried, so its sockets go with the retry that lands."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler")])
    rule = _socket_rule([{"type": "work_mode", "value": 1}, _BOILER_OFF])

    await _tick(
        FakeStore([_reading_at()]),
        FakeEventStore([rule]),
        lambda _i: _failing_executor(RuntimeError("bus busy")),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched == []


@pytest.mark.asyncio
async def test_cancelling_an_active_socket_rule_hands_its_sockets_back():
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        REMOVAL_DELETE,
        REMOVAL_KEY,
        _tick,
    )

    sockets = _FakeSockets([_socket_row("boiler", on=False)])
    rule = _socket_rule(
        [{"type": "smart_device_except", "keepIds": []}],
        exec_state={"status": "active", "switchedOffIds": ["boiler"], REMOVAL_KEY: REMOVAL_DELETE},
    )
    event_store = FakeEventStore([rule])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched == [("evt-1", [("boiler", True)])]
    assert await event_store.async_get_event("evt-1") is None


@pytest.mark.asyncio
async def test_without_a_switcher_a_socket_rule_runs_as_before():
    """An HA-only island has no Zigbee hub: nothing is switched."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_socket_rule([_BOILER_OFF])])
    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
    )
    assert event_store.state_calls[-1][1]["status"] == "active"
    assert "socketBaselines" not in event_store.state_calls[-1][1]


# ───────── The two socket modes run on an edge island (svitgrid D-2159) ─────────


def _lower_consumption_event(exec_state=None) -> dict:
    event = _make_use_battery_event(exec_state=exec_state)
    event.update(
        mode="lower_consumption",
        config={"socThreshold": 60, "smartDeviceIds": ["boiler"]},
        signing=_SIGNING,
    )
    return event


@pytest.mark.asyncio
async def test_lower_consumption_switches_its_sockets_off_on_an_edge_island():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler")])
    event_store = FakeEventStore([_lower_consumption_event()])

    await _tick(
        FakeStore([_reading_at()]),  # SOC 50 < 60
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched == [("evt-1", [("boiler", False)])]
    assert event_store.state_calls[-1][1]["status"] == "active"


@pytest.mark.asyncio
async def test_lower_consumption_switches_its_sockets_back_on_at_window_end():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler", on=False)])
    active = {"status": "active", "lastActivatedAt": "2026-06-29T10:05:00+00:00"}
    event_store = FakeEventStore([_lower_consumption_event(exec_state=active)])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_OUT_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched == [("evt-1", [("boiler", True)])]
    assert event_store.state_calls[-1][1]["status"] == "idle"


@pytest.mark.asyncio
async def test_without_an_adopted_box_lower_consumption_stays_inert():
    """An HA-only island has no Zigbee hub: the mode is skipped as before."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([], available=False)
    event_store = FakeEventStore([_lower_consumption_event()])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched == []
    assert event_store.state_calls[-1][1].get("status", "idle") == "idle"


# ───────── «Критичні пристрої» on an edge island (svitgrid D-2160) ─────────


def _essentials(event_id, scope, exec_state=None, start="10:00"):
    event = _make_use_battery_event(event_id=event_id, exec_state=exec_state)
    event.update(
        mode="custom",
        templateId="outage_essentials",
        memberKey="final",
        signing=_SIGNING,
        config={
            "customConditions": [],
            "customActions": [{"type": "smart_device_except", "keepIds": ["fridge"]}],
        },
        schedule=(
            {"recurrence": "always"}
            if scope == "always"
            else {
                "recurrence": "none",
                "startDate": "2026-06-29",
                "startTime": start,
                "endTime": "23:59",
            }
        ),
    )
    return event


@pytest.mark.asyncio
async def test_a_today_setting_stands_the_standing_one_down_and_hands_its_sockets_back():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("fridge"), _socket_row("boiler", on=False)])
    always = _essentials(
        "ess-always", "always", exec_state={"status": "active", "switchedOffIds": ["boiler"]}
    )
    today = _essentials("ess-today", "today")
    event_store = FakeEventStore([always, today])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    assert sockets.switched[0] == ("ess-always", [("boiler", True)])
    state = dict(event_store.state_calls)["ess-always"]
    assert state["status"] == "idle"
    assert state["skipReason"] == "paused_by_event:ess-today"
    assert len(sockets.switched) == 1


@pytest.mark.asyncio
async def test_a_today_setting_waits_while_the_standing_one_still_holds():
    """The other half of the hand-over: the today member does not activate on
    a tick the standing member is still active. Evaluated first, it waits,
    and the standing member stands down after it."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler")])
    pending = {"status": "pending_condition", "conditionMetSince": "2026-06-29T10:00:00+00:00"}
    always = _essentials("ess-always", "always", exec_state={"status": "active"})
    today = _essentials("ess-today", "today", exec_state=pending)
    event_store = FakeEventStore([today, always])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    state = dict(event_store.state_calls)["ess-today"]
    assert state["status"] == "pending_condition"
    assert state["skipReason"] == "awaiting_rule_restore"
    assert all(event_id != "ess-today" for event_id, _ in sockets.switched)


@pytest.mark.asyncio
async def test_a_member_that_waited_drops_the_wait_once_it_runs():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    sockets = _FakeSockets([_socket_row("boiler")])
    waited = {
        "status": "pending_condition",
        "conditionMetSince": "2026-06-29T10:00:00+00:00",
        "skipReason": "awaiting_rule_restore",
    }
    event_store = FakeEventStore([_essentials("ess-today", "today", exec_state=waited)])

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: _ok_executor(),
        "UTC",
        _NOW_IN_WINDOW,
        sockets=sockets,
    )

    state = event_store.state_calls[-1][1]
    assert state["status"] == "active"
    assert "skipReason" not in state
    assert sockets.switched == [("ess-today", [("boiler", False)])]


# ─── battery_maintenance_charge: settings in, runs recorded (svitgrid D-2163) ─


def _maintenance_event(exec_state: dict | None = None) -> dict:
    return {
        "id": "maint-1",
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "battery_maintenance_charge",
        "config": {"gridFallbackHour": 23},
        "schedule": {"startTime": "10:00", "endTime": "11:00", "recurrence": "daily"},
        "executionState": exec_state or {},
    }


_MAINTENANCE = {
    "enabled": True,
    "intervalDays": 21,
    "lastRunAt": None,
    "lastRunOutcome": None,
    "gridFallbackOffsetMinutes": 120,
    "fillStartTime": None,
}


class _Recorder:
    def __init__(self) -> None:
        self.runs: list[tuple[str, datetime, str]] = []

    async def __call__(self, inverter_id: str, at: datetime, outcome: str) -> None:
        self.runs.append((inverter_id, at, outcome))


def _snapshot(soc: int) -> FakeStore:
    reading = _reading_at()
    return FakeStore([{**reading, "payload": {**reading["payload"], "batterySoc": soc}}])


@pytest.mark.asyncio
async def test_a_maintenance_event_without_settings_writes_nothing():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_maintenance_event()])
    executor = AsyncMock()

    await _tick(
        _snapshot(50),
        event_store,
        lambda _i: executor,
        "UTC",
        _NOW_IN_WINDOW,
        model_for=lambda _i: "deye_sg04lp3",
    )

    executor.dispatch.assert_not_awaited()
    state = event_store._events["maint-1"]["executionState"]
    assert state["skippedReason"] == "maintenance_settings_missing"


@pytest.mark.asyncio
async def test_a_maintenance_run_reads_the_settings_and_records_its_completion():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    event_store = FakeEventStore([_maintenance_event()])
    executor = AsyncMock()
    executor.dispatch = AsyncMock(return_value={"written": [], "verified": True})
    recorder = _Recorder()
    kw = {
        "model_for": lambda _i: "deye_sg04lp3",
        "maintenance_for": lambda inverter_id: _MAINTENANCE if inverter_id == "inv-1" else None,
        "record_maintenance_run": recorder,
    }

    await _tick(_snapshot(60), event_store, lambda _i: executor, "UTC", _NOW_IN_WINDOW, **kw)
    assert executor.dispatch.call_args.args == ("set_solar_sell", {"solarSell": 0})
    assert recorder.runs == []

    later = datetime(2026, 6, 29, 10, 40, 0, tzinfo=UTC)
    await _tick(_snapshot(99), event_store, lambda _i: executor, "UTC", later, **kw)
    assert recorder.runs == [("inv-1", later, "completed")]

    # Once only: the next reading at 100 % records nothing more.
    await _tick(_snapshot(100), event_store, lambda _i: executor, "UTC", later, **kw)
    assert len(recorder.runs) == 1


@pytest.mark.asyncio
async def test_a_maintenance_window_end_that_fails_records_nothing_yet():
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    state = {"status": "active", "maintenancePriorSolarSell": True}
    event_store = FakeEventStore([_maintenance_event(state)])
    recorder = _Recorder()
    kw = {
        "model_for": lambda _i: "deye_sg04lp3",
        "maintenance_for": lambda _i: _MAINTENANCE,
        "record_maintenance_run": recorder,
    }

    failing = _failing_executor(OSError("bus busy"))
    await _tick(_snapshot(80), event_store, lambda _i: failing, "UTC", _NOW_OUT_WINDOW, **kw)
    assert recorder.runs == []

    ok = AsyncMock()
    ok.dispatch = AsyncMock(return_value={"written": [], "verified": True})
    later = datetime(2026, 6, 29, 11, 45, 0, tzinfo=UTC)
    await _tick(_snapshot(80), event_store, lambda _i: ok, "UTC", later, **kw)
    assert recorder.runs == [("inv-1", later, "incomplete")]


# ───── An outage rule holds through a reading without the relay bit (D-2792) ─────


def _islanding(ts: str, relay: bool | None) -> dict:
    """A Deye islanding on battery: it synthesizes 228 V and 50 Hz, so only
    its grid relay bit says the grid is down."""
    payload = {
        "timestamp": ts,
        "batterySoc": 50,
        "gridPower": 0,
        "loadPower": 900,
        "pvPower": 0,
        "phaseVoltages": [228.0],
        "gridFrequency": 50.0,
    }
    if relay is not None:
        payload["gridRelayClosed"] = relay
    return {"inverterId": "inv-1", "ts": ts, "payload": payload, "intervalS": 60}


def _outage_rule() -> dict:
    """«Критичні пристрої»: grid down AND SOC at most 75 % switches the boiler off."""
    event = _socket_rule([_BOILER_OFF])
    event["config"]["customConditions"] = [
        {"type": "grid", "state": "down"},
        {"type": "battery_soc", "op": "lte", "threshold": 75},
    ]
    return event


@pytest.mark.asyncio
async def test_delayed_relay_does_not_seed_the_next_grid_verdict():
    from custom_components.svitgrid.harvest.event_scheduler_loop import GridPresenceTracker, _tick

    grid = GridPresenceTracker()
    sockets = _FakeSockets([_socket_row("boiler", on=True)])
    events = FakeEventStore([_outage_rule()])
    for row in (
        _islanding("2026-06-29T09:30:00Z", False),
        _islanding("2026-06-29T10:30:00Z", None),
    ):
        await _tick(
            FakeStore([row]),
            events,
            lambda _i: _ok_executor(),
            "UTC",
            _NOW_IN_WINDOW,
            sockets=sockets,
            grid=grid,
        )
    assert sockets.switched == []


@pytest.mark.asyncio
async def test_an_outage_rule_holds_through_a_reading_without_the_relay_bit():
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        GridPresenceTracker,
        _tick,
    )

    sockets = _FakeSockets([_socket_row("boiler", on=True)])
    event_store = FakeEventStore([_outage_rule()])
    grid = GridPresenceTracker()

    async def tick(row):
        await _tick(
            FakeStore([row]),
            event_store,
            lambda _i: _ok_executor(),
            "UTC",
            _NOW_IN_WINDOW,
            sockets=sockets,
            grid=grid,
        )

    # Two relay-open readings confirm the outage, and the rule switches off.
    await tick(_islanding("2026-06-29T10:28:00Z", relay=False))
    await tick(_islanding("2026-06-29T10:29:00Z", relay=False))
    assert sockets.switched == [("evt-1", [("boiler", False)])]
    assert event_store.state_calls[-1][1]["status"] == "active"

    # A reading that lacks the bit is judged by the last relay read: still down.
    await tick(_islanding("2026-06-29T10:30:00Z", relay=None))
    assert sockets.switched == [("evt-1", [("boiler", False)])]
    assert event_store.state_calls[-1][1]["status"] == "active"


@pytest.mark.asyncio
async def test_the_grid_returning_releases_the_outage_rule():
    """The carried relay never hides a real restore: a closed relay reads up."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        GridPresenceTracker,
        _tick,
    )

    sockets = _FakeSockets([_socket_row("boiler", on=False)])
    event_store = FakeEventStore([_outage_rule()])
    grid = GridPresenceTracker()

    async def tick(row):
        await _tick(
            FakeStore([row]),
            event_store,
            lambda _i: _ok_executor(),
            "UTC",
            _NOW_IN_WINDOW,
            sockets=sockets,
            grid=grid,
        )

    await tick(_islanding("2026-06-29T10:28:00Z", relay=False))
    await tick(_islanding("2026-06-29T10:29:00Z", relay=False))
    assert event_store.state_calls[-1][1]["status"] == "active"
    await tick(_islanding("2026-06-29T10:30:00Z", relay=True))
    assert event_store.state_calls[-1][1]["status"] != "active"


@pytest.mark.parametrize(
    "model", ["anenji_anj_4200", "anenji_anj_5kw", "anenji_anj_6200", "anenji_anj_11kw"]
)
async def test_smg_relay_restores_once_on_the_supported_map_after_restart(model):
    """Reload the saved event and check the map again before sending its restore."""
    import json

    from custom_components.svitgrid.executors.edge_box import EdgeBoxExecutor
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    inv = {"modelId": model, "protocolId": "eybond_at"}
    prev = {"protocol": "smg2", "outputPriority": 1, "chargerPriority": 2}
    queue = AsyncMock()
    queue.async_enqueue.side_effect = ["apply-id", "restore-id"]
    queue.async_wait.side_effect = [
        {"state": "success", "result": {"prev": prev}},
        {"state": "success", "result": {}},
    ]
    events = FakeEventStore([{**_make_use_battery_event(), "signing": _SIGNING}])

    async def tick(now, number):
        snapshot = {
            "kind": "smg",
            "model_id": model,
            "inverter_id": "inv-1",
            "body": {"protocolNumber": number},
        }
        await _tick(
            FakeStore([_reading_at()]),
            events,
            lambda key: EdgeBoxExecutor(queue, "edge-a", key),
            "UTC",
            now,
            lambda _: inv,
            settings_for=AsyncMock(return_value=snapshot),
        )

    await tick(_NOW_IN_WINDOW, 11)
    apply = queue.async_enqueue.await_args
    assert apply.args[:2] == ("edge-a", "apply_priority_profile")
    assert apply.args[2]["profile"] == "battery_first"
    assert apply.kwargs["signing"] == _SIGNING

    events = FakeEventStore(json.loads(json.dumps(await events.async_list_events())))
    await tick(_NOW_IN_WINDOW, 11)
    await tick(_NOW_OUT_WINDOW, 4)
    queue.async_enqueue.assert_awaited_once()
    held = events._events["evt-1"]["executionState"]
    assert held["priorityProfilePrev"] == prev
    assert held["priorityApplyCmdId"] == "apply-id"

    await tick(_NOW_OUT_WINDOW, 11)
    await tick(_NOW_OUT_WINDOW, 11)
    assert queue.async_enqueue.await_count == 2
    restore = queue.async_enqueue.await_args
    assert restore.args == (
        "edge-a",
        "restore_priority_profile",
        {"prev": prev, "cmdId": "apply-id", "inverterId": "inv-1"},
    )
    assert restore.kwargs["signing"] == _SIGNING
    done = events._events["evt-1"]["executionState"]
    assert done["status"] == "idle"
    assert "priorityProfilePrev" not in done
    assert "priorityApplyCmdId" not in done


async def test_smg_cancel_rechecks_the_map_before_relaying_the_restore():
    from custom_components.svitgrid.executors.edge_box import EdgeBoxExecutor
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        request_removal,
        settle_removal,
    )

    prev = {"protocol": "smg2", "outputPriority": 1, "chargerPriority": 2}
    state = {
        "status": "active",
        "priorityProfileControlled": True,
        "priorityProfilePrev": prev,
        "priorityApplyCmdId": "apply-id",
    }
    event = {**_make_use_battery_event(exec_state=state), "signing": _SIGNING}
    events = FakeEventStore([event])
    queue = AsyncMock()
    queue.async_enqueue.return_value = "restore-id"
    queue.async_wait.return_value = {"state": "success", "result": {}}
    snapshot = {"kind": "smg", "model_id": "anenji_anj_4200", "body": {"protocolNumber": 4}}
    settings = AsyncMock(return_value=snapshot)
    executor = EdgeBoxExecutor(
        queue,
        "edge-a",
        "inv-1",
        inverter={"modelId": "anenji_anj_4200", "protocolId": "eybond_at"},
        settings_for=settings,
    )
    assert await request_removal(events, "evt-1", "delete") == "pending"
    await settle_removal(events, lambda _: executor, "evt-1", _NOW_IN_WINDOW)
    queue.async_enqueue.assert_not_awaited()
    held = events._events["evt-1"]["executionState"]
    assert held["priorityProfilePrev"] == prev
    assert held["lastCommandError"]["command"] == "restore_priority_profile"

    snapshot["body"]["protocolNumber"] = 11
    await settle_removal(events, lambda _: executor, "evt-1", _NOW_OUT_WINDOW)
    queue.async_enqueue.assert_awaited_once()
    assert queue.async_enqueue.await_args.args[2] == {
        "prev": prev,
        "cmdId": "apply-id",
        "inverterId": "inv-1",
    }
    assert "evt-1" not in events._events


@pytest.mark.parametrize("number", [4, 11])
async def test_reading_value_uses_current_target_and_keeps_profile_gate(number):
    from datetime import timedelta

    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    inverter = {"modelId": "anenji_anj_4200", "protocolId": "eybond_at"}
    settings = {
        "kind": "smg",
        "model_id": inverter["modelId"],
        "inverter_id": "inv-1",
        "body": {"protocolNumber": number},
    }
    event = _make_use_battery_event()
    event.update(
        mode="custom",
        schedule={"recurrence": "always"},
        config={
            "customActions": [{"type": "priority_profile", "profile": "grid_charge"}],
            "customConditions": [
                {
                    "type": "reading_value",
                    "metric": "battery_voltage_v",
                    "op": "lte",
                    "threshold": 48,
                }
            ],
        },
    )
    events = FakeEventStore([event])
    executor = AsyncMock()
    executor.dispatch.return_value = {"prev": {"protocol": "smg2"}, "commandId": "c1"}

    async def tick(voltage, age):
        target = _reading_at()
        other = _reading_at("inv-2")
        target["payload"].update(
            timestamp=(_NOW_IN_WINDOW - timedelta(minutes=age)).isoformat(), batteryVoltage=voltage
        )
        other["payload"].update(timestamp=_NOW_IN_WINDOW.isoformat(), batteryVoltage=45)
        await _tick(
            FakeStore([other, target]),
            events,
            lambda _: executor,
            "UTC",
            _NOW_IN_WINDOW,
            lambda _: inverter,
            settings_for=AsyncMock(return_value=settings),
        )

    for _ in range(2):
        await tick(51, 0)
        await tick(45, 16)
    executor.dispatch.assert_not_awaited()
    await tick(45, 0)
    await tick(45, 0)
    if number == 11:
        executor.dispatch.assert_awaited_once()
        assert executor.dispatch.call_args.args[0] == "apply_priority_profile"
    else:
        executor.dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting",
    [
        "op2OutputA11",
        "op2OnHourA11",
        "op2OffHourA11",
        "op2OverloadWarningA11",
        "acInputRangeA11",
        "overloadRestartA11",
        "overTempRestartA11",
        "overloadBypassA11",
        "dryContactModeA11",
        "autoMainsOutputA11",
        "outputVoltageP1",
        "bulkTimeP1",
        "outputVoltageP2",
        "outputFrequencyP2",
        "outputFrequencyP1",
        "acInputRangeP1",
        "buzzerModeP1",
        "autoMainsOutputP1",
        "acInputRangeP2",
        "buzzerModeP2",
        "powerSavingP2",
        "overloadRestartP2",
        "overTempRestartP2",
        "overloadBypassP2",
        "secondaryOutputStartP2",
        "secondaryChargeModeP2",
        "secondaryChargeModeA11",
        "secondaryOutputStartA11",
        "overloadRestartP1",
        "overTempRestartP1",
        "overloadBypassP1",
        "outputVoltageA11",
        "outputFrequencyA11",
        "bulkTimeA11",
        "maxDischargeCurrentA11",
        "equalizationMinutesA11",
        "lithiumAutoActivationA11",
        # The Anenji GES settings (D-3840): only the signed LAN route writes them.
        "gesOutputPriority",
        "gesChargerPriority",
        "gesMaxOnGridPower",
    ],
)
@pytest.mark.parametrize("relay", [False, True])
async def test_legacy_action_cannot_dispatch_manual_op2(setting, relay):
    from custom_components.svitgrid.harvest.event_scheduler_loop import _dispatch_all

    executor = AsyncMock()
    executor.relays_signature = relay
    payload = {
        "inverterId": "inv",
        "setting": setting,
        "value": 1,
        "protocolNumber": 4,
        "deviceType": 0x8401,
    }
    failure, results = await _dispatch_all(
        executor, [("set_inverter_setting", payload)], signing={"signedEventData": payload}
    )
    executor.dispatch.assert_not_awaited()
    assert failure.reason == "unsupported_field"
    assert results == []


# ───────────── The SRNE schedule action on a true island (svitgrid D-4094) ─────


class _SrneExecutor:
    """The add-on's SRNE writer over a fake logger, as WriteExecutor runs it."""

    def __init__(self, inv):
        self.inv = inv
        self.calls: list[tuple[str, dict]] = []

    async def dispatch(self, command, payload):
        from custom_components.svitgrid.harvest import srne_settings as srne

        self.calls.append((command, payload))

        async def no_sleep(_s):
            return None

        return await srne.apply_srne_schedule(
            command=command,
            payload=payload,
            read_ranges=self.inv.read_ranges,
            write_word=self.inv.write_word,
            sleep=no_sleep,
        )


def _srne_rule_event(exec_state=None) -> dict:
    return {
        "id": "evt-srne",
        "name": "Нічний заряд",
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "custom",
        "schedule": {"startTime": "10:00", "endTime": "11:00", "recurrence": "daily"},
        "config": {
            "customActions": [
                {
                    "type": "srne_schedule",
                    "values": {
                        "chargeSlot1Start": "23:00",
                        "chargeSlot1End": "05:00",
                        "timedDischargeEnable": 1,
                    },
                }
            ],
            "customConditions": [],
        },
        "executionState": exec_state or {},
    }


def _srne_read(inv) -> dict:
    """The add-on's last settings read of *inv*, as settings_sync caches it."""
    from custom_components.svitgrid.harvest import srne_settings as srne

    return {"kind": "srne", "model_id": "srne_anenji_12k", "body": srne.snapshot_body(inv.words)}


async def _srne_tick(event_store, executor, inv, now):
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick

    await _tick(
        FakeStore([_reading_at()]),
        event_store,
        lambda _i: executor,
        "UTC",
        now,
        model_for=lambda _i: "srne_anenji_12k",
        native_settings_for=lambda _i: _srne_read(inv),
    )


@pytest.mark.asyncio
async def test_an_srne_schedule_sets_keeps_its_record_across_a_restart_and_restores(tmp_path):
    from custom_components.svitgrid.island_event_store import IslandEventStore
    from tests.harvest.test_srne_settings import IDENTITY, FakeSrne

    db = str(tmp_path / "island_events.db")
    store = IslandEventStore(db)
    await store.async_upsert_event(_srne_rule_event())
    inv = FakeSrne()
    executor = _SrneExecutor(inv)

    # The first in-window tick starts the condition timer; the next one sets.
    await _srne_tick(store, executor, inv, _NOW_IN_WINDOW)
    await _srne_tick(store, executor, inv, _NOW_IN_WINDOW)
    assert executor.calls[0][0] == "set_srne_schedule"
    assert executor.calls[0][1]["identity"] == IDENTITY
    # 11:00 UTC plus the board's margin.
    assert (
        executor.calls[0][1]["deadline"]
        == int(datetime(2026, 6, 29, 11, 0, tzinfo=UTC).timestamp()) + 600
    )
    assert inv.words[57383] == 5 * 256 and inv.words[57395] == 1

    # A restart: a new store over the same file still holds the record.
    store = IslandEventStore(db)
    state = (await store.async_get_event("evt-srne"))["executionState"]
    assert state["status"] == "active"
    assert state["srneSchedule"] == {
        "identity": IDENTITY,
        "prev": {"chargeSlot1Start": "22:00", "chargeSlot1End": "06:00", "timedDischargeEnable": 0},
        "applied": {
            "chargeSlot1Start": "23:00",
            "chargeSlot1End": "05:00",
            "timedDischargeEnable": 1,
        },
    }

    # The owner moves the discharge switch back by hand during the event.
    inv.words[57395] = 0
    await _srne_tick(store, executor, inv, _NOW_OUT_WINDOW)
    assert executor.calls[1] == (
        "restore_srne_schedule",
        {
            "identity": IDENTITY,
            "values": {
                "chargeSlot1Start": "22:00",
                "chargeSlot1End": "06:00",
                "timedDischargeEnable": 0,
            },
            "expected": {
                "chargeSlot1Start": "23:00",
                "chargeSlot1End": "05:00",
                "timedDischargeEnable": 1,
            },
        },
    )
    # Both charge words go back; the switch the owner moved is kept.
    assert inv.words[57382] == 22 * 256 and inv.words[57383] == 6 * 256
    assert inv.words[57395] == 0
    state = (await store.async_get_event("evt-srne"))["executionState"]
    assert "srneSchedule" not in state and state["status"] == "idle"

    # Restored once: later ticks send nothing.
    await _srne_tick(store, executor, inv, _NOW_OUT_WINDOW)
    assert len(executor.calls) == 2


@pytest.mark.asyncio
async def test_a_failed_srne_set_is_retried_and_keeps_what_it_read():
    from tests.harvest.test_srne_settings import FakeSrne

    inv = FakeSrne(keep_old=True)
    event_store = FakeEventStore([_srne_rule_event()])
    executor = _SrneExecutor(inv)
    await _srne_tick(event_store, executor, inv, _NOW_IN_WINDOW)
    await _srne_tick(event_store, executor, inv, _NOW_IN_WINDOW)
    state = event_store._events["evt-srne"]["executionState"]
    assert state.get("status") != "active"
    assert state["lastCommandError"]["reason"] == "readback_mismatch"
    assert "dispatchRetryAt" in state
    # The owner's values it read stay, so a retry or the window end can restore.
    # Every named word is read before the first write, so all three are kept.
    assert state["srneSchedule"]["prev"] == {
        "chargeSlot1Start": "22:00",
        "chargeSlot1End": "06:00",
        "timedDischargeEnable": 0,
    }


@pytest.mark.asyncio
async def test_a_failed_srne_restore_keeps_the_record_and_is_retried():
    from tests.harvest.test_srne_settings import IDENTITY, FakeSrne

    held = {
        "status": "active",
        "srneSchedule": {
            "identity": IDENTITY,
            "prev": {"chargeSlot1End": "06:00"},
            "applied": {"chargeSlot1End": "05:00"},
        },
    }
    inv = FakeSrne(words={57383: 5 * 256}, keep_old=True)
    event_store = FakeEventStore([_srne_rule_event(held)])
    await _srne_tick(event_store, _SrneExecutor(inv), inv, _NOW_OUT_WINDOW)
    state = event_store._events["evt-srne"]["executionState"]
    assert state["status"] == "active"
    assert state["srneSchedule"] == held["srneSchedule"]
    assert state["lastCommandError"]["command"] == "restore_srne_schedule"


# ───── Cancel an Anenji catalogue rule from the app (svitgrid D-4324) ─────
#
# A delete or a turn-off runs restore_decision, not the window end. It must
# put back the owner's value, or hand the setting to another live rule.

_ANENJI_OWNER = {
    "grid_charge_current": (
        {"type": "grid_charge_current", "currentA": 30},
        {"previousSmgGridChargeCurrentA": 10},
        ("restore_grid_charge_current", {"currentA": 10, "expectedCurrentA": 30}),
    ),
    "battery_charge_current": (
        {"type": "battery_charge_current", "currentA": 40},
        {"previousSmgBatteryChargeCurrentA": 60},
        (
            "restore_battery_charge_current",
            {"batteryChargeCurrentA": 60, "expectedBatteryChargeCurrentA": 40},
        ),
    ),
    "smg_soc_thresholds": (
        {"type": "smg_soc_thresholds", "backToGridSoc": 25, "backToBatterySoc": 40},
        {"previousSmgBackToGridSoc": 20, "previousSmgBackToBatterySoc": 90},
        (
            "restore_smg_soc_thresholds",
            {
                "backToGridSoc": 20,
                "backToBatterySoc": 90,
                "expectedBackToGridSoc": 25,
                "expectedBackToBatterySoc": 40,
            },
        ),
    ),
}


def _anenji_rule(event_id: str, action: dict, state: dict) -> dict:
    return {
        "id": event_id,
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "custom",
        "schedule": {"startTime": "10:00", "endTime": "11:00", "recurrence": "daily"},
        "config": {"customActions": [action], "customConditions": []},
        "executionState": state,
    }


def _anenji_active(started: str, **priors) -> dict:
    return {"status": "active", "lastActivatedAt": started, **priors}


async def _cancel(event_store, event_id: str, removal: str) -> AsyncMock:
    from custom_components.svitgrid.harvest.event_scheduler_loop import (
        request_removal,
        settle_removal,
    )

    executor = AsyncMock()
    executor.dispatch.return_value = {"written": [], "verified": True}
    assert await request_removal(event_store, event_id, removal) == "pending"
    await settle_removal(event_store, lambda _i: executor, event_id, _NOW_IN_WINDOW)
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_ANENJI_OWNER))
async def test_deleting_an_active_anenji_rule_gives_the_owner_value_back(kind):
    action, priors, restore = _ANENJI_OWNER[kind]
    state = _anenji_active("2026-06-29T10:00:00+00:00", **priors)
    event_store = FakeEventStore([_anenji_rule("evt-a", action, state)])

    executor = await _cancel(event_store, "evt-a", "delete")

    executor.dispatch.assert_awaited_once_with(*restore)
    assert "evt-a" not in event_store._events


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_ANENJI_OWNER))
async def test_turning_off_an_active_anenji_rule_gives_the_owner_value_back(kind):
    action, priors, restore = _ANENJI_OWNER[kind]
    state = _anenji_active("2026-06-29T10:00:00+00:00", **priors)
    event_store = FakeEventStore([_anenji_rule("evt-a", action, state)])

    executor = await _cancel(event_store, "evt-a", "disable")

    executor.dispatch.assert_awaited_once_with(*restore)
    state = event_store._events["evt-a"]["executionState"]
    assert state["status"] == "idle"
    assert "pendingRemoval" not in state
    assert not any(k.startswith("previousSmg") for k in state)


@pytest.mark.asyncio
async def test_an_anenji_rule_with_no_owner_value_tells_the_app_on_a_cancel():
    action, _priors, _restore = _ANENJI_OWNER["grid_charge_current"]
    state = _anenji_active("2026-06-29T10:00:00+00:00")
    event_store = FakeEventStore([_anenji_rule("evt-a", action, state)])

    executor = await _cancel(event_store, "evt-a", "disable")

    executor.dispatch.assert_not_awaited()
    error = event_store._events["evt-a"]["executionState"]["lastCommandError"]
    assert error["command"] == "restore_grid_charge_current"


@pytest.mark.asyncio
@pytest.mark.parametrize("removal", ["delete", "disable"])
async def test_cancelling_an_anenji_rule_under_a_live_one_hands_it_the_setting(removal):
    """The cancelled rule started last; the live rule's 20 A goes back, named
    against the cancelled rule's own 30 A, and the owner's 10 A waits for the
    live rule's end."""
    live = _anenji_rule(
        "evt-live",
        {"type": "grid_charge_current", "currentA": 20},
        _anenji_active("2026-06-29T10:00:00+00:00", previousSmgGridChargeCurrentA=10),
    )
    ending = _anenji_rule(
        "evt-a",
        {"type": "grid_charge_current", "currentA": 30},
        _anenji_active("2026-06-29T10:10:00+00:00", previousSmgGridChargeCurrentA=10),
    )
    event_store = FakeEventStore([live, ending])

    executor = await _cancel(event_store, "evt-a", removal)

    executor.dispatch.assert_awaited_once_with(
        "restore_grid_charge_current", {"currentA": 20, "expectedCurrentA": 30}
    )
    assert event_store._events["evt-live"]["executionState"]["status"] == "active"


@pytest.mark.asyncio
async def test_a_turned_off_anenji_rule_no_longer_holds_the_setting():
    """After one rule is turned off, the other one's cancel puts the owner's
    value back, not the value of the rule that was turned off."""
    first = _anenji_rule(
        "evt-a",
        {"type": "grid_charge_current", "currentA": 20},
        _anenji_active("2026-06-29T10:00:00+00:00", previousSmgGridChargeCurrentA=10),
    )
    second = _anenji_rule(
        "evt-b",
        {"type": "grid_charge_current", "currentA": 30},
        _anenji_active("2026-06-29T10:10:00+00:00", previousSmgGridChargeCurrentA=10),
    )
    event_store = FakeEventStore([first, second])

    await _cancel(event_store, "evt-b", "disable")
    executor = await _cancel(event_store, "evt-a", "delete")

    executor.dispatch.assert_awaited_once_with(
        "restore_grid_charge_current", {"currentA": 10, "expectedCurrentA": 20}
    )


@pytest.mark.asyncio
async def test_deleting_an_active_srne_schedule_gives_the_owner_windows_back():
    held = {
        "identity": {"versions": [1, 2, 3, 4], "serial": "SN1"},
        "prev": {"chargeSlot1Start": "22:00", "timedDischargeEnable": 0},
        "applied": {"chargeSlot1Start": "23:00", "timedDischargeEnable": 1},
    }
    event = _srne_rule_event({"status": "active", "srneSchedule": held})
    event_store = FakeEventStore([event])

    executor = await _cancel(event_store, "evt-srne", "delete")

    executor.dispatch.assert_awaited_once_with(
        "restore_srne_schedule",
        {"identity": held["identity"], "values": held["prev"], "expected": held["applied"]},
    )
    assert "evt-srne" not in event_store._events
