"""Rules on a true island (owner, 2026-10-15).

A rule is a custom calendar event with `schedule: {recurrence: "always"}`
(the app's «Постійно»), or a custom event with hours from the Rules tab.
These tests pin what the API's rules path does and the island now does too:
the run itself, the 15-minute stale-reading guard, the empty-rule skip, the
grid_voltage condition, the run timestamps the app shows as history, and
the precedence between a rule and a windowed event on one register.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.svitgrid.harvest.event_evaluator import evaluate_event, restore_decision

TZ = "Europe/Kyiv"
_NOW = datetime(2026, 6, 29, 12, 0, 0, tzinfo=UTC)  # 15:00 Kyiv
_ALWAYS = {"recurrence": "always"}
_ALL_DAY = {"recurrence": "daily", "startTime": "00:00", "endTime": "23:59"}
_EVENING = {"recurrence": "daily", "startTime": "20:00", "endTime": "22:00"}


def _ago(minutes: float) -> str:
    return (_NOW - timedelta(minutes=minutes)).isoformat()


def _rule(conditions, actions=None, sustain=0, **extra) -> dict:
    return {
        "id": extra.pop("id", "rule-1"),
        "inverterId": "inv-1",
        "mode": "custom",
        "enabled": True,
        "schedule": extra.pop("schedule", _ALWAYS),
        "config": {
            "customConditions": conditions,
            "customActions": [{"type": "grid_charge_toggle", "enabled": True}]
            if actions is None
            else actions,
            "sustainMinutes": sustain,
            **extra.pop("config", {}),
        },
        **extra,
    }


_LOW_SOC = [{"type": "battery_soc", "op": "lte", "threshold": 30, "releaseThreshold": 40}]


def _reading(**fields) -> dict:
    return {"timestamp": _ago(0.2), "batterySoc": 25, "pvPower": 0, "loadPower": 500, **fields}


# ── A rule runs ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stage", ["stage_1", "final"])
def test_grid_return_waits_for_the_battery_to_recover(stage):
    conditions = [
        {"type": "grid", "state": "down"},
        {"type": "battery_soc", "op": "lte", "threshold": 75, "releaseThreshold": 85},
    ]
    action = (
        {"type": "smart_device_except", "keepIds": ["fridge"]}
        if stage == "final"
        else {
            "type": "smart_device",
            "activeState": False,
            "restoreState": True,
            "deviceIds": ["plug"],
        }
    )
    event = _rule(conditions, [action], templateId="outage_essentials", memberKey=stage)

    def reading(soc):
        return _reading(ingestGridPresent=True, gridVoltage=230, batterySoc=soc)

    def tick(state, soc):
        return evaluate_event(event, reading(soc), state, _NOW, TZ, socket_control=True)

    assert tick({"status": "idle"}, 63).new_state["status"] == "idle"
    active = {"status": "active", "lastActivatedAt": _ago(10)}
    for value in (63, None, 84):
        held = tick(active, value)
        assert held.action == "hold"
        assert held.new_state.get("conditionLostSince") is None
    assert tick(active, 85).action == "deactivate"
    # A hand-built rule with the same two conditions still releases on grid return.
    event.pop("templateId")
    assert tick(active, 63).action == "deactivate"


def test_a_charge_window_uses_its_target_only_while_charging():
    condition = {"type": "battery_soc", "op": "lte", "threshold": 30}
    slot = {
        "type": "tou_slots",
        "startTime": "14:00",
        "endTime": "17:00",
        "slotIndex": 0,
        "socTarget": 90,
        "powerW": 3000,
        "gridChargeEnabled": True,
    }
    event = _rule([condition], [slot], schedule=_ALL_DAY)
    active = {"status": "active", "lastActivatedAt": _ago(10)}

    def tick(soc, state):
        return evaluate_event(event, _reading(batterySoc=soc), state, _NOW, TZ)

    assert tick(31, {"status": "idle"}).new_state["status"] == "idle"
    assert tick(31, {"status": "pending_condition"}).new_state["status"] == "idle"
    for value in (31, 89):
        held = tick(value, active)
        assert held.action == "hold"
        assert held.new_state.get("conditionLostSince") is None
    stale_loss = dict(active, conditionLostSince=_ago(3))
    assert tick(89, stale_loss).new_state.get("conditionLostSince") is None
    assert tick(90, active).action == "deactivate"
    assert tick(None, active).action == "deactivate"
    slot["gridChargeEnabled"] = False
    assert tick(31, active).action == "deactivate"
    slot["gridChargeEnabled"] = True
    condition["releaseThreshold"] = 60
    assert tick(60, active).action == "hold"
    assert tick(61, active).action == "deactivate"


def test_a_rule_arms_and_activates():
    rule = _rule(_LOW_SOC, sustain=0)
    armed = evaluate_event(rule, _reading(), {"status": "idle"}, _NOW, TZ)
    assert armed.action == "hold"
    assert armed.new_state["status"] == "pending_condition"
    fired = evaluate_event(rule, _reading(), armed.new_state, _NOW, TZ)
    assert fired.action == "activate"
    assert fired.commands == [("set_grid_charge_toggle", {"gridChargeEnabled": True})]


def test_a_rule_releases_and_rearms():
    rule = _rule(_LOW_SOC)
    active = {"status": "active", "lastActivatedAt": _ago(30), "previousTimerEnabled": False}
    released = evaluate_event(rule, _reading(batterySoc=45), active, _NOW, TZ)
    assert released.action == "deactivate"
    assert released.commands == [("set_grid_charge_toggle", {"gridChargeEnabled": False})]
    assert released.new_state["status"] == "idle"
    again = evaluate_event(rule, _reading(batterySoc=20), released.new_state, _NOW, TZ)
    assert again.new_state["status"] == "pending_condition"


# ── Stale reading guard (evaluator.ts evaluateCustom, 15 min) ─────────────────


def test_a_stale_reading_changes_nothing():
    rule = _rule(_LOW_SOC)
    stale = _reading(timestamp=_ago(16))
    decision = evaluate_event(rule, stale, {"status": "idle"}, _NOW, TZ)
    assert decision.action == "hold"
    assert decision.commands == []
    assert decision.new_state == {"status": "idle"}


def test_a_stale_reading_does_not_release_an_active_rule():
    rule = _rule(_LOW_SOC)
    active = {"status": "active", "previousTimerEnabled": False}
    decision = evaluate_event(rule, _reading(timestamp=_ago(20), batterySoc=90), active, _NOW, TZ)
    assert decision.action == "hold"
    assert decision.new_state["status"] == "active"


def test_grid_rules_wait_for_a_fresh_measurement_before_start_or_release():
    rule = _rule([{"type": "grid", "state": "up"}])
    for ts in (None, "bad", _ago(16), _ago(-6)):
        for status in ("idle", "pending_condition", "active"):
            state = {"status": status}
            reading = _reading(timestamp=ts, gridRelayClosed=status != "active")
            decision = evaluate_event(rule, reading, state, _NOW, TZ)
            assert decision.commands == []
            assert decision.new_state == state
    for ts in (_ago(15), _ago(-5)):
        reading = _reading(timestamp=ts, gridRelayClosed=True)
        decision = evaluate_event(rule, reading, {"status": "idle"}, _NOW, TZ)
        assert decision.new_state["status"] == "pending_condition"


# ── A rule with nothing to do ─────────────────────────────────────────────────


def test_a_rule_with_no_setting_and_no_notification_does_nothing():
    rule = _rule(_LOW_SOC, actions=[])
    decision = evaluate_event(rule, _reading(), {"status": "idle"}, _NOW, TZ)
    assert decision.action == "hold"
    assert decision.new_state == {"status": "idle"}


# ── grid_voltage (custom-event-decision.ts) ───────────────────────────────────

_SAG = [{"type": "grid_voltage", "op": "lte", "thresholdV": 200, "releaseThresholdV": 210}]


def test_a_voltage_sag_arms_on_the_lowest_phase():
    rule = _rule(_SAG)
    decision = evaluate_event(
        rule, _reading(phaseVoltages=[231, 198, 229]), {"status": "idle"}, _NOW, TZ
    )
    assert decision.new_state["status"] == "pending_condition"


def test_a_voltage_sag_releases_above_the_release_threshold():
    rule = _rule(_SAG)
    active = {"status": "active", "previousTimerEnabled": False}
    held = evaluate_event(rule, _reading(phaseVoltages=[205, 209, 230]), active, _NOW, TZ)
    assert held.action == "hold"
    released = evaluate_event(rule, _reading(phaseVoltages=[215, 220, 230]), active, _NOW, TZ)
    assert released.action == "deactivate"


def test_a_high_voltage_rule_reads_the_highest_phase():
    rule = _rule([{"type": "grid_voltage", "op": "gte", "thresholdV": 250}])
    decision = evaluate_event(rule, _reading(gridVoltage=253), {"status": "idle"}, _NOW, TZ)
    assert decision.new_state["status"] == "pending_condition"


def test_no_voltage_holds_the_latch():
    """Silence is not a sag, and it never clears a latch."""
    rule = _rule(_SAG)
    idle = evaluate_event(rule, _reading(phaseVoltages=[0, None]), {"status": "idle"}, _NOW, TZ)
    assert idle.new_state["status"] == "idle"
    active = {"status": "active", "previousTimerEnabled": False}
    still = evaluate_event(rule, _reading(), active, _NOW, TZ)
    assert still.action == "hold"
    assert still.new_state["status"] == "active"


# ── Run timestamps: what the app shows as a rule's history ────────────────────


def test_activation_and_release_are_stamped():
    rule = _rule(_LOW_SOC)
    fired = evaluate_event(rule, _reading(), {"status": "pending_condition"}, _NOW, TZ)
    assert fired.new_state["lastActivatedAt"] == _NOW.isoformat()
    later = _NOW + timedelta(minutes=45)
    state = {**fired.new_state, "previousTimerEnabled": False}
    released = evaluate_event(
        rule, {**_reading(batterySoc=60), "timestamp": later.isoformat()}, state, later, TZ
    )
    assert released.action == "deactivate"
    assert released.new_state["lastActivatedAt"] == _NOW.isoformat()
    assert released.new_state["lastDeactivatedAt"] == later.isoformat()


def test_a_window_end_keeps_the_activation_time():
    event = {
        "id": "ev",
        "mode": "use_battery",
        "schedule": _EVENING,
        "config": {},
    }
    state = {
        "status": "active",
        "lastActivatedAt": _ago(90),
        "previousWorkMode": 1,
        "previousTimerEnabled": True,
    }
    ended = evaluate_event(event, _reading(), state, _NOW, TZ)
    assert ended.action == "deactivate"
    assert ended.new_state["lastActivatedAt"] == _ago(90)
    assert ended.new_state["lastDeactivatedAt"] == _NOW.isoformat()


def test_a_cancel_stamps_the_release():
    rule = _rule(_LOW_SOC)
    state = {"status": "active", "lastActivatedAt": _ago(5), "previousTimerEnabled": False}
    _commands, done = restore_decision(rule, state, _NOW)
    assert done["lastDeactivatedAt"] == _NOW.isoformat()
    assert done["lastActivatedAt"] == _ago(5)


# ── A windowed event pauses a rule on its register (rule-pause.ts) ────────────


def _charge_window(**extra) -> dict:
    """A windowed custom event on the TOU master bit, in window now."""
    return {
        "id": extra.pop("id", "event-1"),
        "inverterId": "inv-1",
        "mode": "custom",
        "enabled": True,
        "schedule": _ALL_DAY,
        "config": {
            "customConditions": [],
            "customActions": [{"type": "grid_charge_toggle", "enabled": False}],
            "sustainMinutes": 0,
        },
        "executionState": extra.pop("executionState", {"status": "idle"}),
        **extra,
    }


def test_an_in_window_event_pauses_an_active_rule_and_takes_its_restore():
    rule = _rule(_LOW_SOC)
    active = {"status": "active", "lastActivatedAt": _ago(30), "previousTimerEnabled": True}
    decision = evaluate_event(rule, _reading(), active, _NOW, TZ, others=[_charge_window()])
    assert decision.action == "deactivate"
    assert decision.commands == [("set_grid_charge_toggle", {"gridChargeEnabled": True})]
    assert decision.new_state["status"] == "idle"
    assert decision.new_state["pausedBy"] == "event-1"


def test_a_paused_rule_stays_idle_while_the_event_holds():
    rule = _rule(_LOW_SOC)
    paused = {"status": "idle", "pausedBy": "event-1"}
    event = _charge_window(executionState={"status": "active", "previousTimerEnabled": True})
    decision = evaluate_event(rule, _reading(), paused, _NOW, TZ, others=[event])
    assert decision.action == "hold"
    assert decision.new_state["status"] == "idle"
    assert decision.new_state["pausedBy"] == "event-1"


def test_a_paused_rule_rearms_when_the_window_ends():
    rule = _rule(_LOW_SOC)
    paused = {"status": "idle", "pausedBy": "event-1"}
    event = _charge_window(schedule=_EVENING)
    decision = evaluate_event(rule, _reading(), paused, _NOW, TZ, others=[event])
    assert "pausedBy" not in decision.new_state
    assert decision.new_state["status"] == "pending_condition"


def test_an_event_on_another_register_pauses_nothing():
    rule = _rule(_LOW_SOC)
    event = _charge_window()
    event["config"]["customActions"] = [{"type": "work_mode", "value": 2}]
    decision = evaluate_event(rule, _reading(), {"status": "idle"}, _NOW, TZ, others=[event])
    assert decision.new_state["status"] == "pending_condition"


def test_a_disabled_or_cloud_event_pauses_nothing():
    rule = _rule(_LOW_SOC)
    disabled = _charge_window(enabled=False)
    cloud = _charge_window(id="event-2")
    cloud["config"]["customConditions"] = [
        {"type": "forecast_today", "op": "gte", "thresholdKwh": 10}
    ]
    decision = evaluate_event(
        rule, _reading(), {"status": "idle"}, _NOW, TZ, others=[disabled, cloud]
    )
    assert decision.new_state["status"] == "pending_condition"


def test_a_rule_the_owner_placed_above_the_event_is_not_paused():
    rule = _rule(_LOW_SOC, sortOrder=0)
    event = _charge_window(sortOrder=1)
    decision = evaluate_event(rule, _reading(), {"status": "idle"}, _NOW, TZ, others=[event])
    assert decision.new_state["status"] == "pending_condition"


def test_the_event_waits_while_the_rule_it_pauses_still_holds_the_register():
    """The rule restores first, then the event reads the owner's value."""
    event = _charge_window()
    rule = _rule(_LOW_SOC)
    rule["executionState"] = {"status": "active", "previousTimerEnabled": True}
    decision = evaluate_event(event, _reading(), {"status": "idle"}, _NOW, TZ, others=[rule])
    assert decision.action == "hold"
    assert decision.commands == []
    assert decision.new_state.get("status", "idle") == "idle"


def test_the_event_stands_down_for_a_rule_placed_above_it():
    event = _charge_window(sortOrder=1)
    rule = _rule(_LOW_SOC, sortOrder=0)
    rule["executionState"] = {"status": "active", "previousTimerEnabled": True}
    decision = evaluate_event(event, _reading(), {"status": "idle"}, _NOW, TZ, others=[rule])
    assert decision.action == "hold"
    assert decision.new_state["skipReason"] == "paused_by_event:rule-1"


def test_the_event_runs_once_the_rule_has_restored():
    event = _charge_window()
    rule = _rule(_LOW_SOC)
    rule["executionState"] = {"status": "idle", "pausedBy": "event-1"}
    decision = evaluate_event(event, _reading(), {"status": "idle"}, _NOW, TZ, others=[rule])
    assert decision.new_state["status"] == "pending_condition"
    assert "skipReason" not in decision.new_state


# ── Through the scheduler ─────────────────────────────────────────────────────

from unittest.mock import AsyncMock

from custom_components.svitgrid.harvest.event_scheduler_loop import _tick
from tests.test_event_scheduler_loop import FakeEventStore, FakeStore


@pytest.mark.asyncio
async def test_the_scheduler_runs_a_rule():
    """Before the 'always' window it logged a KeyError every tick instead."""
    rule = _rule(_LOW_SOC)
    event_store = FakeEventStore([rule])
    executor = AsyncMock()
    executor.dispatch.return_value = {"prevGridChargeEnabled": False}
    snapshot = [{"inverterId": "inv-1", "ts": _NOW.isoformat(), "payload": _reading()}]

    await _tick(FakeStore(snapshot), event_store, lambda _i: executor, TZ, _NOW)
    await _tick(FakeStore(snapshot), event_store, lambda _i: executor, TZ, _NOW)

    executor.dispatch.assert_awaited_with("set_grid_charge_toggle", {"gridChargeEnabled": True})
    [stored] = await event_store.async_list_events()
    assert stored["executionState"]["status"] == "active"
    assert stored["executionState"]["lastActivatedAt"] == _NOW.isoformat()


def test_reading_metrics_match_cloud_units_and_signs():
    from custom_components.svitgrid.harvest.reading_metrics import reading_metrics

    values = reading_metrics(
        dict(
            gridPower=-310,
            batteryPower=80,
            batteryVoltage=51.5,
            batteryTemperature=27,
            gridFrequency=49.9,
            generatorPower=-100,
            dailyPvEnergy=12.5,
            dailyExportEnergy=4,
            dailyImportEnergy=1.2,
        )
    )
    assert values == dict(
        grid_export_w=310,
        grid_import_w=0,
        battery_charge_w=80,
        battery_discharge_w=0,
        battery_temperature_c=27,
        battery_voltage_v=51.5,
        grid_frequency_hz=49.9,
        generator_power_w=0,
        pv_energy_today_kwh=12.5,
        export_energy_today_kwh=4,
        import_energy_today_kwh=1.2,
    )
    assert reading_metrics(dict(gridPower=210, batteryPower=-100, batterySoc=0)) == dict(
        grid_export_w=0, grid_import_w=210, battery_charge_w=0, battery_discharge_w=100
    )
    assert (
        reading_metrics(
            dict(
                gridPower=True,
                batteryPower=0,
                batteryVoltage=0,
                batteryTemperature=-100,
                gridFrequency=0,
                generatorPower="500",
                dailyPvEnergy=-1,
                dailyExportEnergy=float("nan"),
                dailyImportEnergy=2001,
            )
        )
        == {}
    )


def test_reading_value_hysteresis_and_freshness_on_rule_and_scheduled_event():
    for schedule in (_ALWAYS, _ALL_DAY):
        rule = _rule(
            [
                dict(
                    type="reading_value",
                    metric="battery_voltage_v",
                    op="lte",
                    threshold=48,
                    releaseThreshold=50,
                )
            ],
            schedule=schedule,
        )
        idle = {"status": "idle"}
        active = {"status": "active", "previousTimerEnabled": False}
        for ts in (None, _ago(16), _ago(-6), "bad"):
            for state in (idle, active):
                d = evaluate_event(rule, _reading(timestamp=ts, batteryVoltage=47), state, _NOW, TZ)
                assert d.new_state == state and not d.commands
        armed = evaluate_event(rule, _reading(batteryVoltage=48), idle, _NOW, TZ)
        fired = evaluate_event(rule, _reading(batteryVoltage=48), armed.new_state, _NOW, TZ)
        assert fired.action == "activate"
        assert evaluate_event(rule, _reading(batteryVoltage=49), active, _NOW, TZ).action == "hold"
        for row in (_reading(batteryVoltage=51), _reading()):
            assert evaluate_event(rule, row, active, _NOW, TZ).action == "deactivate"


# D-4090. Both rules ask the same PI30 to charge from the grid.
_PI30 = {"modelId": "edecoa_em_624a", "transport": "pi30_serial", "protocolId": "pi30"}
_PRIOR = {"protocol": "pi30", "outputPriority": 2, "chargerPriority": 1}


def _charging_rules():
    profile = [{"type": "priority_profile", "profile": "grid_charge"}]
    load = _rule(
        [
            {"type": "load_power", "op": "gte", "thresholdW": 2000},
            {"type": "battery_soc", "op": "lte", "threshold": 55},
        ],
        actions=profile,
        sustain=1,
        id="load",
        schedule={"recurrence": "daily", "startTime": "07:00", "endTime": "23:00"},
        executionState={"status": "idle"},
    )
    battery = _rule(
        [{"type": "battery_soc", "op": "lte", "threshold": 70, "releaseThreshold": 80}],
        actions=profile,
        sustain=1,
        id="battery",
        executionState={"status": "idle", "pausedBy": "load", "skipReason": "paused_by_event:load"},
    )
    return load, battery


@pytest.mark.parametrize("first", ["load", "battery", "owner-first", "waiting"])
def test_priority_window_takes_over_only_after_its_conditions_hold(first):
    load, battery = _charging_rules()
    if first == "owner-first":
        battery["sortOrder"] = 0
    if first == "waiting":
        load["config"]["sustainMinutes"] = 5
    order = [battery, load] if first == "battery" else [load, battery]
    high_from = 0 if first == "waiting" else 4
    sent = []
    for minute in range(22):
        now = _NOW + timedelta(minutes=minute)
        reading = _reading(
            timestamp=now.isoformat(),
            batterySoc=81 if minute >= 19 else 42,
            loadPower=2100 if high_from <= minute < 9 else 266,
        )
        for event, other in (order, order[::-1]):
            decision = evaluate_event(
                event, reading, event["executionState"], now, TZ, others=[other], inverter=_PI30
            )
            event["executionState"] = decision.new_state
            for command, payload in decision.commands:
                sent.append((event["id"], command))
                if command == "apply_priority_profile":
                    decision.new_state.update(
                        priorityProfilePrev=_PRIOR, priorityApplyCmdId=event["id"] + "-apply"
                    )
                else:
                    assert payload == {"prev": _PRIOR, "cmdId": event["id"] + "-apply"}
        if minute == 4:
            assert sent == [("battery", "apply_priority_profile")]
            assert "pausedBy" not in battery["executionState"]
    run = [("battery", "apply_priority_profile"), ("battery", "restore_priority_profile")]
    window = [("load", "apply_priority_profile"), ("load", "restore_priority_profile")]
    assert sent == (run if first == "owner-first" else run + window + run)


@pytest.mark.parametrize("mixed", ["load", "battery"])
def test_profile_mixed_with_a_socket_keeps_its_existing_window_priority(mixed):
    load, battery = _charging_rules()
    config = (load if mixed == "load" else battery)["config"]
    config["customActions"] = [
        *config["customActions"],
        {"type": "smart_device", "activeState": False, "restoreState": True, "deviceIds": ["plug"]},
    ]
    decision = evaluate_event(
        battery,
        _reading(batterySoc=42, loadPower=266),
        {"status": "idle"},
        _NOW,
        TZ,
        others=[load],
        inverter=_PI30,
        socket_control=True,
    )
    assert decision.new_state["pausedBy"] == "load"
    assert not decision.commands


def test_conditional_priority_window_waits_for_a_failed_restore_and_checks_the_load_again():
    load, battery = _charging_rules()
    battery["executionState"] = {
        "status": "active",
        "priorityProfilePrev": _PRIOR,
        "priorityApplyCmdId": "battery-apply",
        "priorityRevertAt": int(_NOW.timestamp()) + 3600,
    }
    load["executionState"] = {"status": "pending_condition", "conditionMetSince": _ago(2)}

    def evaluate(event, other, reading):
        return evaluate_event(
            event, reading, event["executionState"], _NOW, TZ, others=[other], inverter=_PI30
        )

    high = _reading(batterySoc=42, loadPower=2100)
    assert evaluate(battery, load, high).action == "deactivate"
    # The scheduler keeps the old state when the box refuses the restore.
    assert evaluate(load, battery, high).commands == []
    for row in (_reading(batterySoc=42, loadPower=266), {**high, "timestamp": _ago(16)}):
        assert evaluate(battery, load, row).commands == []
        assert evaluate(load, battery, row).commands == []
    assert (
        evaluate(load, battery, _reading(batterySoc=42, loadPower=266)).new_state["status"]
        == "idle"
    )


# ── D-3874: an event over a priority_profile rule on an Anenji (SMG P11) ──────

_SMG = {"modelId": "anenji_anj_6200", "protocolId": "eybond_at"}
_SMG_SETTINGS = {"kind": "smg", "model_id": "anenji_anj_6200", "body": {"protocolNumber": 11}}
_SMG_PREV = {"protocol": "smg2", "outputPriority": 1, "chargerPriority": 2}


def _priority_rule(state: dict) -> dict:
    rule = _rule(
        [{"type": "battery_soc", "op": "lte", "threshold": 60}],
        actions=[{"type": "priority_profile", "profile": "battery_first"}],
    )
    rule["executionState"] = state
    return rule


def _use_battery_window(**extra) -> dict:
    return {
        "id": "event-1",
        "inverterId": "inv-1",
        "mode": "use_battery",
        "enabled": True,
        "schedule": _ALL_DAY,
        "config": {},
        "executionState": extra.pop("executionState", {"status": "idle"}),
        **extra,
    }


def _smg_reading() -> dict:
    return {**_reading(batterySoc=50), "timestamp": _NOW.isoformat()}


def test_an_smg_event_pauses_a_priority_rule_and_the_rule_restores_its_apply():
    held = {
        "status": "active",
        "priorityRevertAt": int(_NOW.timestamp()) + 3600,
        "priorityProfilePrev": _SMG_PREV,
        "priorityApplyCmdId": "rule-apply",
    }
    decision = evaluate_event(
        _priority_rule(held),
        _smg_reading(),
        held,
        _NOW,
        TZ,
        others=[_use_battery_window()],
        inverter=_SMG,
        settings=_SMG_SETTINGS,
    )
    assert decision.action == "deactivate"
    assert decision.commands == [
        ("restore_priority_profile", {"prev": _SMG_PREV, "cmdId": "rule-apply"})
    ]
    assert decision.new_state["pausedBy"] == "event-1"
    assert "priorityProfilePrev" not in decision.new_state


def test_an_smg_event_waits_until_the_priority_rule_has_restored():
    rule = _priority_rule({"status": "active", "priorityProfilePrev": _SMG_PREV})
    decision = evaluate_event(
        _use_battery_window(),
        _smg_reading(),
        {"status": "idle"},
        _NOW,
        TZ,
        others=[rule],
        inverter=_SMG,
        settings=_SMG_SETTINGS,
    )
    assert decision.action == "hold"
    assert decision.commands == []


def test_an_smg_event_applies_once_the_rule_is_paused():
    rule = _priority_rule({"status": "idle", "pausedBy": "event-1"})
    decision = evaluate_event(
        _use_battery_window(),
        _smg_reading(),
        {"status": "idle"},
        _NOW,
        TZ,
        others=[rule],
        inverter=_SMG,
        settings=_SMG_SETTINGS,
    )
    assert decision.action == "activate"
    assert [c[0] for c in decision.commands] == ["apply_priority_profile"]
    assert decision.commands[0][1]["profile"] == "battery_first"


def test_a_paused_priority_rule_resumes_after_the_window_with_a_fresh_apply():
    rule = _priority_rule({"status": "idle", "pausedBy": "event-1"})
    ended = _use_battery_window(schedule=_EVENING)
    decision = evaluate_event(
        rule,
        _smg_reading(),
        rule["executionState"],
        _NOW,
        TZ,
        others=[ended],
        inverter=_SMG,
        settings=_SMG_SETTINGS,
    )
    assert "pausedBy" not in decision.new_state
    assert decision.commands == []
    # The next apply's ack records the owner's values; no prev carries over.
    assert "priorityProfilePrev" not in decision.new_state
    assert "priorityApplyCmdId" not in decision.new_state
    assert decision.new_state["status"] == "pending_condition"
