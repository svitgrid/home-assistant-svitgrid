"""TDD tests for harvest/event_evaluator.evaluate_event (Task 4).

Per-mode local condition evaluator with activation guards.
One+ test per mode; covers:
  - condition met in-window → activate + correct (command, payload)
  - already-active + still-met → hold (no re-dispatch)
  - condition drops / out-of-window while active → deactivate + restore
  - gen_force requireScheduledOutage → skip:requires_scheduled_outage
  - custom with forecast_today condition → skip:cloud_only_condition
  - day_planning → skip:cloud_only_mode
  - smart-mode / sustain hysteresis prevents flapping
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.svitgrid.harvest.event_evaluator import (
    evaluate_event,
)

# ──────────────────────────── Helpers ─────────────────────────────────────────

TZ = "Europe/Kyiv"
_NOW = datetime(2026, 6, 29, 12, 0, 0, tzinfo=UTC)  # 15:00 Kyiv (UTC+3)


def _ago(minutes: float) -> str:
    return (_NOW - timedelta(minutes=minutes)).isoformat()


def _in_window_schedule() -> dict:
    """Daily all-day window — always in-window."""
    return {
        "recurrence": "daily",
        "startTime": "00:00",
        "endTime": "23:59",
        "startDate": "2026-01-01",
    }


def _out_window_schedule() -> dict:
    """20:00–22:00 Kyiv (UTC+3) — 12:00 UTC is outside."""
    return {"recurrence": "daily", "startTime": "20:00", "endTime": "22:00"}


def _idle() -> dict:
    return {"status": "idle"}


def _active(since_minutes: float = 60.0, **extra) -> dict:
    return {"status": "active", "lastActivatedAt": _ago(since_minutes), **extra}


# ══════════════════════════════════════════════════════════════════════════════
# cloud-only skip guards
# ══════════════════════════════════════════════════════════════════════════════


def test_day_planning_skips():
    event = {"mode": "day_planning", "schedule": _in_window_schedule(), "config": {}}
    result = evaluate_event(event, {}, _idle(), _NOW, TZ)
    assert result.action == "skip"
    assert result.skip_reason == "cloud_only_mode"


def test_gen_force_require_scheduled_outage_skips():
    event = {
        "mode": "gen_force",
        "schedule": _in_window_schedule(),
        "config": {"requireScheduledOutage": True},
    }
    result = evaluate_event(event, {"batterySoc": 20}, _idle(), _NOW, TZ)
    assert result.action == "skip"
    assert result.skip_reason == "requires_scheduled_outage"


def test_custom_forecast_today_condition_skips():
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "forecast_today", "op": "gte", "thresholdKwh": 10}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
        },
    }
    result = evaluate_event(event, {"batterySoc": 80}, _idle(), _NOW, TZ)
    assert result.action == "skip"
    assert result.skip_reason == "cloud_only_condition"


def test_custom_dam_price_condition_skips():
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "dam_price", "op": "lte", "thresholdUahKwh": 3.0}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
        },
    }
    result = evaluate_event(event, {"batterySoc": 80}, _idle(), _NOW, TZ)
    assert result.action == "skip"
    assert result.skip_reason == "cloud_only_condition"


def test_custom_scheduled_outage_condition_skips():
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "scheduled_outage", "inWindow": True}],
            "customActions": [{"command": "set_gen_force", "payload": {"on": True}}],
        },
    }
    result = evaluate_event(event, {"batterySoc": 80}, _idle(), _NOW, TZ)
    assert result.action == "skip"
    assert result.skip_reason == "cloud_only_condition"


# ══════════════════════════════════════════════════════════════════════════════
# out-of-window handling
# ══════════════════════════════════════════════════════════════════════════════


def test_out_of_window_idle_returns_hold():
    event = {"mode": "sell_to_grid", "schedule": _out_window_schedule(), "config": {}}
    result = evaluate_event(event, {}, _idle(), _NOW, TZ)
    assert result.action == "hold"
    assert result.commands == []


def test_out_of_window_active_returns_deactivate():
    event = {
        "mode": "sell_to_grid",
        "schedule": _out_window_schedule(),
        "config": {},
    }
    state = _active(previousWorkMode=2)
    result = evaluate_event(event, {}, state, _NOW, TZ)
    assert result.action == "deactivate"
    assert result.new_state["status"] == "idle"


# ══════════════════════════════════════════════════════════════════════════════
# battery_charge
# ══════════════════════════════════════════════════════════════════════════════


def test_battery_charge_activate_in_window():
    event = {
        "mode": "battery_charge",
        "schedule": _in_window_schedule(),
        "config": {"chargeSource": "grid", "targetSoc": 90},
    }
    result = evaluate_event(event, {"batterySoc": 50}, _idle(), _NOW, TZ)
    assert result.action == "activate"
    assert result.new_state["status"] == "active"
    cmds = dict(result.commands)
    assert "set_battery_charge" in cmds
    p = cmds["set_battery_charge"]
    assert p["gridChargeEnabled"] is True
    assert p["gridChargeSoc"] == 90
    assert p["slotIndex"] == 0
    assert p["disableOtherSlots"] is True


def test_battery_charge_hold_when_active():
    event = {
        "mode": "battery_charge",
        "schedule": _in_window_schedule(),
        "config": {"chargeSource": "grid", "targetSoc": 90},
    }
    result = evaluate_event(event, {"batterySoc": 50}, _active(), _NOW, TZ)
    assert result.action == "hold"
    assert result.commands == []


# The owner's six-slot table as the set_battery_charge ACK reports it
# (``prevSlots``, the firmware's entry shape): slot 1 00:00-04:00 to SOC 20.
_PRIOR_TABLE = [
    {"start": 0, "end": 400, "power": 5000, "voltage": 5300, "soc": 20, "enable": 1},
    {"start": 400, "end": 800, "power": 5000, "voltage": 5300, "soc": 30, "enable": 0},
    {"start": 800, "end": 1200, "power": 5000, "voltage": 5300, "soc": 40, "enable": 0},
    {"start": 1200, "end": 1600, "power": 5000, "voltage": 5300, "soc": 50, "enable": 0},
    {"start": 1600, "end": 2000, "power": 5000, "voltage": 5300, "soc": 60, "enable": 0},
    {"start": 2000, "end": 0, "power": 5000, "voltage": 5300, "soc": 70, "enable": 0},
]


def test_battery_charge_deactivate_restores_the_captured_table():
    """The restore puts back the table the activation's pre-read captured,
    as the cloud's restore_battery_charge does: never SOC 0 over the event's
    own window (observed 2026-10-14: slot 1 00:00-04:00 SOC 20 ended as
    23:51-00:51 SOC 0)."""
    event = {
        "mode": "battery_charge",
        "schedule": _out_window_schedule(),
        "config": {"chargeSource": "grid", "targetSoc": 90},
    }
    result = evaluate_event(event, {"batterySoc": 50}, _active(prevSlots=_PRIOR_TABLE), _NOW, TZ)
    assert result.action == "deactivate"
    assert result.new_state["status"] == "idle"
    assert result.commands == [("restore_battery_charge", {"prevSlots": _PRIOR_TABLE})]
    # Restored: the next activation captures a fresh table.
    assert "prevSlots" not in result.new_state
    assert "lastCommandError" not in result.new_state


def test_battery_charge_deactivate_without_a_captured_table_writes_nothing():
    """No table, no guess: the event ends, nothing is written, and the app is
    told the prior settings were never read."""
    event = {
        "mode": "battery_charge",
        "schedule": _out_window_schedule(),
        "config": {"chargeSource": "grid", "targetSoc": 90},
    }
    result = evaluate_event(event, {"batterySoc": 50}, _active(), _NOW, TZ)
    assert result.action == "deactivate"
    assert result.new_state["status"] == "idle"
    assert result.commands == []
    assert result.new_state["lastCommandError"] == {
        "command": "restore_battery_charge",
        "reason": "prev_read_failed",
        "at": _NOW.isoformat(),
    }


def test_battery_charge_solar_source_no_grid_charge():
    event = {
        "mode": "battery_charge",
        "schedule": _in_window_schedule(),
        "config": {"chargeSource": "solar", "targetSoc": 80},
    }
    result = evaluate_event(event, {}, _idle(), _NOW, TZ)
    assert result.action == "activate"
    p = dict(result.commands)["set_battery_charge"]
    assert p["gridChargeEnabled"] is False


# ══════════════════════════════════════════════════════════════════════════════
# sell_to_grid
# ══════════════════════════════════════════════════════════════════════════════


def test_sell_to_grid_simple_activate():
    event = {
        "mode": "sell_to_grid",
        "schedule": _in_window_schedule(),
        "config": {"sellMode": "simple"},
    }
    result = evaluate_event(event, {"pvPower": 2000}, _idle(), _NOW, TZ)
    assert result.action == "activate"
    assert result.new_state["status"] == "active"
    cmds = dict(result.commands)
    assert "set_work_mode" in cmds
    assert cmds["set_work_mode"]["workMode"] == 0


def test_sell_to_grid_simple_hold_when_active():
    event = {
        "mode": "sell_to_grid",
        "schedule": _in_window_schedule(),
        "config": {"sellMode": "simple"},
    }
    result = evaluate_event(event, {"pvPower": 2000}, _active(), _NOW, TZ)
    assert result.action == "hold"
    assert result.commands == []


def test_sell_to_grid_simple_deactivate_out_of_window():
    event = {
        "mode": "sell_to_grid",
        "schedule": _out_window_schedule(),
        "config": {"sellMode": "simple"},
    }
    state = _active(previousWorkMode=2)
    result = evaluate_event(event, {}, state, _NOW, TZ)
    assert result.action == "deactivate"
    cmds = dict(result.commands)
    assert "set_work_mode" in cmds
    assert cmds["set_work_mode"]["workMode"] == 2


def test_sell_to_grid_smart_activate_pv_above_threshold():
    event = {
        "mode": "sell_to_grid",
        "schedule": _in_window_schedule(),
        "config": {"sellMode": "smart", "pvThresholdW": 500},
    }
    result = evaluate_event(event, {"pvPower": 1200}, _idle(), _NOW, TZ)
    assert result.action == "activate"
    cmds = dict(result.commands)
    assert cmds["set_work_mode"]["workMode"] == 0


def test_sell_to_grid_smart_hold_pv_below_threshold():
    event = {
        "mode": "sell_to_grid",
        "schedule": _in_window_schedule(),
        "config": {"sellMode": "smart", "pvThresholdW": 500},
    }
    result = evaluate_event(event, {"pvPower": 100}, _idle(), _NOW, TZ)
    assert result.action == "hold"
    assert result.commands == []


def test_sell_to_grid_smart_hysteresis_prevents_immediate_deactivate():
    """A brief dip below pvThreshold does NOT immediately deactivate (2-min hysteresis)."""
    event = {
        "mode": "sell_to_grid",
        "schedule": _in_window_schedule(),
        "config": {"sellMode": "smart", "pvThresholdW": 500},
    }
    # Active — PV just dropped (conditionLostSince = 30 sec ago, within 2-min window)
    state = _active(conditionLostSince=_ago(0.5))
    result = evaluate_event(event, {"pvPower": 100}, state, _NOW, TZ)
    assert result.action == "hold", "should hold during 2-min hysteresis window"


def test_sell_to_grid_smart_deactivates_after_hysteresis():
    """After 2+ minutes below pvThreshold, deactivate."""
    event = {
        "mode": "sell_to_grid",
        "schedule": _in_window_schedule(),
        "config": {"sellMode": "smart", "pvThresholdW": 500},
    }
    # PV has been below threshold for 3 minutes
    state = _active(previousWorkMode=2, conditionLostSince=_ago(3))
    result = evaluate_event(event, {"pvPower": 100}, state, _NOW, TZ)
    assert result.action == "deactivate"
    cmds = dict(result.commands)
    assert cmds["set_work_mode"]["workMode"] == 2


# ══════════════════════════════════════════════════════════════════════════════
# lower_consumption
# ══════════════════════════════════════════════════════════════════════════════


def test_lower_consumption_skips_device_control_when_soc_low():
    """lower_consumption actions are smart-device-only; island WriteExecutor can't
    perform them → skip:device_control_unavailable instead of fake-activate."""
    event = {
        "mode": "lower_consumption",
        "schedule": _in_window_schedule(),
        "config": {"socThreshold": 30},
    }
    result = evaluate_event(event, {"batterySoc": 20}, _idle(), _NOW, TZ)
    assert result.action == "skip"
    assert result.skip_reason == "device_control_unavailable"
    # State stays idle — no spurious activate→deactivate lifecycle
    assert result.new_state.get("status", "idle") == "idle"


def test_lower_consumption_hold_when_active_and_soc_still_low():
    event = {
        "mode": "lower_consumption",
        "schedule": _in_window_schedule(),
        "config": {"socThreshold": 30},
    }
    result = evaluate_event(event, {"batterySoc": 20}, _active(), _NOW, TZ)
    assert result.action == "hold"


def test_lower_consumption_deactivate_when_soc_recovers():
    event = {
        "mode": "lower_consumption",
        "schedule": _in_window_schedule(),
        "config": {"socThreshold": 30},
    }
    result = evaluate_event(event, {"batterySoc": 60}, _active(), _NOW, TZ)
    assert result.action == "deactivate"
    assert result.new_state["status"] == "idle"


# On an edge island the scheduler switches the mode's sockets (svitgrid
# D-2159), so the mode runs the cloud's evaluateLowerConsumption.


def _lower(**config) -> dict:
    return {
        "mode": "lower_consumption",
        "schedule": _in_window_schedule(),
        "config": {"socThreshold": 30, "smartDeviceIds": ["boiler"], **config},
    }


def test_lower_consumption_activates_with_socket_control_when_soc_low():
    result = evaluate_event(_lower(), {"batterySoc": 20}, _idle(), _NOW, TZ, socket_control=True)
    assert result.action == "activate"
    assert result.commands == []
    assert result.new_state["status"] == "active"
    assert result.new_state["lastActivatedAt"] == _NOW.isoformat()


def test_lower_consumption_with_socket_control_reads_a_zero_soc_as_low():
    result = evaluate_event(_lower(), {"batterySoc": 0}, _idle(), _NOW, TZ, socket_control=True)
    assert result.action == "activate"


def test_lower_consumption_with_socket_control_holds_without_a_soc_or_a_socket():
    assert evaluate_event(_lower(), {}, _idle(), _NOW, TZ, socket_control=True).action == "hold"
    no_sockets = _lower(smartDeviceIds=[])
    result = evaluate_event(no_sockets, {"batterySoc": 20}, _idle(), _NOW, TZ, socket_control=True)
    assert result.action == "hold"


def test_lower_consumption_with_socket_control_releases_when_soc_recovers():
    result = evaluate_event(_lower(), {"batterySoc": 30}, _active(), _NOW, TZ, socket_control=True)
    assert result.action == "deactivate"
    assert result.new_state["status"] == "idle"


def test_lower_consumption_with_socket_control_holds_while_active_and_low():
    result = evaluate_event(_lower(), {"batterySoc": 20}, _active(), _NOW, TZ, socket_control=True)
    assert result.action == "hold"


# ══════════════════════════════════════════════════════════════════════════════
# consume_from_sun
# ══════════════════════════════════════════════════════════════════════════════


def test_consume_from_sun_starts_sustain_when_conditions_met():
    event = {
        "mode": "consume_from_sun",
        "schedule": _in_window_schedule(),
        "config": {"socOnThreshold": 85, "solarFloorW": 500, "minDurationMinutes": 5},
    }
    reading = {"batterySoc": 95, "pvPower": 1000, "batteryPower": 0}
    result = evaluate_event(event, reading, _idle(), _NOW, TZ)
    assert result.new_state["status"] == "pending_condition"
    assert "conditionMetSince" in result.new_state


def test_consume_from_sun_skips_device_control_when_sustain_elapsed():
    """consume_from_sun actions are smart-device-only; island WriteExecutor can't
    perform them → skip:device_control_unavailable instead of fake-activate."""
    event = {
        "mode": "consume_from_sun",
        "schedule": _in_window_schedule(),
        "config": {"socOnThreshold": 85, "solarFloorW": 500, "minDurationMinutes": 5},
    }
    # conditionMetSince 10 minutes ago → sustain elapsed
    state = {"status": "pending_condition", "conditionMetSince": _ago(10)}
    reading = {"batterySoc": 95, "pvPower": 1200, "batteryPower": 0}
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "skip"
    assert result.skip_reason == "device_control_unavailable"
    # State reset to idle — no spurious activate→deactivate lifecycle
    assert result.new_state.get("status", "idle") == "idle"


def test_consume_from_sun_holds_during_sustain():
    event = {
        "mode": "consume_from_sun",
        "schedule": _in_window_schedule(),
        "config": {"socOnThreshold": 85, "solarFloorW": 500, "minDurationMinutes": 5},
    }
    # conditionMetSince only 2 minutes ago — sustain not yet elapsed
    state = {"status": "pending_condition", "conditionMetSince": _ago(2)}
    reading = {"batterySoc": 95, "pvPower": 1200, "batteryPower": 0}
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "hold"


def test_consume_from_sun_deactivates_after_off_sustain():
    event = {
        "mode": "consume_from_sun",
        "schedule": _in_window_schedule(),
        "config": {
            "socOnThreshold": 85,
            "socOffThreshold": 70,
            "solarFloorW": 500,
            "minDurationMinutes": 5,
        },
    }
    # Active, SOC dropped below socOff, conditionLostSince 10 min ago
    state = _active(conditionLostSince=_ago(10))
    reading = {"batterySoc": 60, "pvPower": 100, "batteryPower": -200}
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "deactivate"
    assert result.new_state["status"] == "idle"


def test_consume_from_sun_hysteresis_prevents_flap():
    event = {
        "mode": "consume_from_sun",
        "schedule": _in_window_schedule(),
        "config": {
            "socOnThreshold": 85,
            "socOffThreshold": 70,
            "solarFloorW": 500,
            "minDurationMinutes": 5,
        },
    }
    # Active, off condition just triggered (30 sec ago — within hysteresis window)
    state = _active(conditionLostSince=_ago(0.5))
    reading = {"batterySoc": 60, "pvPower": 100, "batteryPower": -200}
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "hold", "should hold during off-hysteresis window"


# ══════════════════════════════════════════════════════════════════════════════
# battery_maintenance
# ══════════════════════════════════════════════════════════════════════════════


def test_battery_maintenance_dispatches_solar_sell_suppress():
    event = {
        "mode": "battery_maintenance",
        "schedule": _in_window_schedule(),
        "config": {"gridFallbackHour": 17},
    }
    reading = {"batterySoc": 80}
    result = evaluate_event(event, reading, _idle(), _NOW, TZ)
    # set_solar_sell{solarSell:0} always dispatched in-window
    cmd_names = [c[0] for c in result.commands]
    assert "set_solar_sell" in cmd_names
    solar_sell_cmd = next(c for c in result.commands if c[0] == "set_solar_sell")
    assert solar_sell_cmd[1]["solarSell"] == 0
    assert result.new_state["status"] == "active"


def test_battery_maintenance_marks_completed_at_soc_99():
    event = {
        "mode": "battery_maintenance",
        "schedule": _in_window_schedule(),
        "config": {"gridFallbackHour": 17},
    }
    reading = {"batterySoc": 99}
    result = evaluate_event(event, reading, _active(), _NOW, TZ)
    assert result.new_state.get("completed") is True
    assert result.action == "hold"


def test_battery_maintenance_grid_fallback_after_hour():
    """After gridFallbackHour (17:00 Kyiv = 14:00 UTC), dispatch set_battery_charge."""
    # _NOW = 12:00 UTC = 15:00 Kyiv → hour 15 ≥ fallbackHour 14
    event = {
        "mode": "battery_maintenance",
        "schedule": {"recurrence": "daily", "startTime": "10:00", "endTime": "23:00"},
        "config": {"gridFallbackHour": 14},  # 14:00 Kyiv = 11:00 UTC; _NOW=15:00 Kyiv > 14
    }
    reading = {"batterySoc": 70}
    result = evaluate_event(event, reading, _idle(), _NOW, TZ)
    cmd_names = [c[0] for c in result.commands]
    assert "set_battery_charge" in cmd_names
    charge_cmd = next(c for c in result.commands if c[0] == "set_battery_charge")
    assert charge_cmd[1]["gridChargeEnabled"] is True
    assert charge_cmd[1]["gridChargeSoc"] == 100


def test_battery_maintenance_no_fallback_before_hour():
    """Before gridFallbackHour, no set_battery_charge dispatched."""
    # 12:00 UTC = 15:00 Kyiv; fallbackHour=20 (Kyiv) = not yet reached
    event = {
        "mode": "battery_maintenance",
        "schedule": _in_window_schedule(),
        "config": {"gridFallbackHour": 20},
    }
    reading = {"batterySoc": 50}
    result = evaluate_event(event, reading, _idle(), _NOW, TZ)
    cmd_names = [c[0] for c in result.commands]
    assert "set_battery_charge" not in cmd_names


# ══════════════════════════════════════════════════════════════════════════════
# use_battery
# ══════════════════════════════════════════════════════════════════════════════


def test_use_battery_activate_in_window():
    event = {
        "mode": "use_battery",
        "schedule": _in_window_schedule(),
        "config": {},
    }
    result = evaluate_event(event, {"batterySoc": 70}, _idle(), _NOW, TZ)
    assert result.action == "activate"
    assert result.new_state["status"] == "active"
    cmds = dict(result.commands)
    assert cmds["set_work_mode"]["workMode"] == 2
    # The spec recipe and the cloud both name this field gridChargeEnabled
    # (evaluator.ts touPayload); "enabled" raised KeyError in write_compute.
    assert cmds["set_grid_charge_toggle"] == {"gridChargeEnabled": False}


def test_use_battery_hold_when_active():
    event = {
        "mode": "use_battery",
        "schedule": _in_window_schedule(),
        "config": {},
    }
    result = evaluate_event(event, {"batterySoc": 70}, _active(), _NOW, TZ)
    assert result.action == "hold"
    assert result.commands == []


def test_use_battery_deactivate_out_of_window():
    event = {
        "mode": "use_battery",
        "schedule": _out_window_schedule(),
        "config": {},
    }
    state = _active(previousWorkMode=0, previousTimerEnabled=True)
    result = evaluate_event(event, {}, state, _NOW, TZ)
    assert result.action == "deactivate"
    cmds = dict(result.commands)
    assert "set_work_mode" in cmds
    assert cmds["set_work_mode"]["workMode"] == 0
    assert "set_grid_charge_toggle" in cmds


# ══════════════════════════════════════════════════════════════════════════════
# gen_force
# ══════════════════════════════════════════════════════════════════════════════


def test_gen_force_activate_after_sustain_soc_below_threshold():
    """SOC below startSocPercent + 1+ min in pending_condition → activate."""
    event = {
        "mode": "gen_force",
        "schedule": _in_window_schedule(),
        "config": {"startSocPercent": 30, "targetSocPercent": 80},
    }
    state = {
        "status": "pending_condition",
        "conditionMetSince": _ago(2),  # 2 minutes → sustain elapsed
        "lastActivatedAt": None,
        "lastDeactivatedAt": None,
    }
    reading = {"batterySoc": 20, "gridPower": 0, "gridFrequency": 10}
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "activate"
    assert result.new_state["status"] == "active"
    cmds = dict(result.commands)
    assert cmds["set_gen_force"]["on"] is True


def test_gen_force_hold_when_already_active_and_soc_not_target():
    event = {
        "mode": "gen_force",
        "schedule": _in_window_schedule(),
        "config": {"startSocPercent": 30, "targetSocPercent": 80},
    }
    state = _active(lastActivatedAt=_ago(5))
    reading = {"batterySoc": 50}
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "hold"


def test_gen_force_deactivate_when_soc_reaches_target():
    event = {
        "mode": "gen_force",
        "schedule": _in_window_schedule(),
        "config": {"startSocPercent": 30, "targetSocPercent": 80},
    }
    state = _active(lastActivatedAt=_ago(60))
    reading = {"batterySoc": 85}  # above target
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "deactivate"
    cmds = dict(result.commands)
    assert cmds["set_gen_force"]["on"] is False


def test_gen_force_starts_sustain_from_idle():
    """SOC below threshold from idle → start_sustain (pending_condition)."""
    event = {
        "mode": "gen_force",
        "schedule": _in_window_schedule(),
        "config": {"startSocPercent": 30},
    }
    reading = {"batterySoc": 20}
    result = evaluate_event(event, reading, _idle(), _NOW, TZ)
    assert result.new_state["status"] == "pending_condition"
    assert result.action == "hold"


def test_gen_force_grid_down_needed_but_grid_up_stays_idle():
    """requireGridDown=True and grid is up → no activation."""
    event = {
        "mode": "gen_force",
        "schedule": _in_window_schedule(),
        "config": {"requireGridDown": True, "startSocPercent": 30},
    }
    reading = {
        "batterySoc": 10,
        "phaseVoltages": [230, 230, 230],
        "gridFrequency": 50,
        "gridPower": 500,
    }
    result = evaluate_event(event, reading, _idle(), _NOW, TZ)
    assert result.action == "hold"
    assert result.new_state["status"] == "idle"


# ══════════════════════════════════════════════════════════════════════════════
# custom (local conditions only)
# ══════════════════════════════════════════════════════════════════════════════


def test_custom_battery_soc_lte_activates_after_sustain():
    """battery_soc lte condition + sustainMinutes=0 → pending on first call, active on second."""
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 30}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
            "sustainMinutes": 0,
        },
    }
    reading = {"batterySoc": 20, "pvPower": 0, "loadPower": 500, "gridPower": 100}

    # First call: idle → pending_condition
    r1 = evaluate_event(event, reading, _idle(), _NOW, TZ)
    assert r1.new_state["status"] == "pending_condition"

    # Second call: pending_condition → activate (sustainMs=0, elapsed ≥ 0)
    r2 = evaluate_event(event, reading, r1.new_state, _NOW, TZ)
    assert r2.action == "activate"
    cmds = dict(r2.commands)
    assert "set_work_mode" in cmds
    assert cmds["set_work_mode"]["workMode"] == 0


def test_custom_hold_when_already_active_conditions_still_met():
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 30}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
            "sustainMinutes": 0,
        },
    }
    reading = {"batterySoc": 20, "pvPower": 0, "loadPower": 500, "gridPower": 0}
    result = evaluate_event(event, reading, _active(), _NOW, TZ)
    assert result.action == "hold"


def test_custom_deactivate_when_conditions_drop():
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 30}],
            "customActions": [
                {
                    "command": "set_work_mode",
                    "payload": {"workMode": 0},
                    "restorePayload": {"workMode": 2},
                }
            ],
            "sustainMinutes": 0,
        },
    }
    reading = {"batterySoc": 80, "pvPower": 0, "loadPower": 500, "gridPower": 0}
    state = _active()
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "deactivate"
    cmds = dict(result.commands)
    assert "set_work_mode" in cmds
    assert cmds["set_work_mode"]["workMode"] == 2


def test_custom_pv_power_gte_activates():
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "pv_power", "op": "gte", "thresholdW": 1000}],
            "customActions": [{"command": "set_solar_sell", "payload": {"solarSell": 1}}],
            "sustainMinutes": 0,
        },
    }
    reading = {"batterySoc": 70, "pvPower": 1500, "loadPower": 300, "gridPower": 0}

    # idle → pending
    r1 = evaluate_event(event, reading, _idle(), _NOW, TZ)
    assert r1.new_state["status"] == "pending_condition"

    # pending → activate
    r2 = evaluate_event(event, reading, r1.new_state, _NOW, TZ)
    assert r2.action == "activate"
    cmds = dict(r2.commands)
    assert "set_solar_sell" in cmds


def test_custom_grid_condition_activates_when_grid_up():
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "grid", "state": "up"}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
            "sustainMinutes": 0,
        },
    }
    reading = {
        "timestamp": _NOW.isoformat(),
        "batterySoc": 70,
        "pvPower": 0,
        "loadPower": 1000,
        "gridPower": 500,
        "phaseVoltages": [230.0],
        "gridFrequency": 50.0,
    }
    r1 = evaluate_event(event, reading, _idle(), _NOW, TZ)
    r2 = evaluate_event(event, reading, r1.new_state, _NOW, TZ)
    assert r2.action == "activate"


def test_custom_sustain_hysteresis_prevents_immediate_deactivate():
    """With sustainMinutes=2, active event doesn't immediately deactivate when conditions drop."""
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 30}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
            "sustainMinutes": 2,
        },
    }
    reading = {"batterySoc": 80, "pvPower": 0, "loadPower": 500, "gridPower": 0}
    # Active, conditions just dropped (30 sec ago — within 2-min sustain)
    state = _active(conditionLostSince=_ago(0.5))
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "hold", "should hold during release sustain window"


def test_custom_deactivates_after_release_sustain():
    """After sustainMinutes of conditions being false, deactivate."""
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 30}],
            "customActions": [
                {
                    "command": "set_work_mode",
                    "payload": {"workMode": 0},
                    "restorePayload": {"workMode": 2},
                }
            ],
            "sustainMinutes": 2,
        },
    }
    reading = {"batterySoc": 80, "pvPower": 0, "loadPower": 500, "gridPower": 0}
    # Conditions lost 3 minutes ago → beyond 2-min sustain
    state = _active(conditionLostSince=_ago(3))
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "deactivate"


@pytest.mark.parametrize(
    ("lost", "release", "action"),
    [
        (None, 1, "hold"),
        (0.5, 1, "hold"),
        (1, 1, "deactivate"),
        # A rule with no release wait of its own ends at once, as before.
        (None, None, "deactivate"),
    ],
)
def test_custom_own_release_wait(lost, release, action):
    """A start with no wait still waits before the end (svitgrid D-2700)."""
    config = {
        "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 30}],
        "customActions": [{"type": "work_mode", "value": 2}],
        "sustainMinutes": 0,
    }
    if release is not None:
        config["releaseSustainMinutes"] = release
    event = {"mode": "custom", "schedule": _in_window_schedule(), "config": config}
    reading = {"batterySoc": 80, "pvPower": 0, "loadPower": 500, "gridPower": 0}
    state = _active(conditionLostSince=None if lost is None else _ago(lost))
    assert evaluate_event(event, reading, state, _NOW, TZ).action == action


# ══════════════════════════════════════════════════════════════════════════════
# Review-fix wave tests
# ══════════════════════════════════════════════════════════════════════════════


def test_one_holds_unknown_condition_type_returns_false():
    """Unknown/future condition type → _one_holds is fail-closed (False), not fail-open.

    A cloud condition type not yet in _CLOUD_CONDITION_TYPES would pass the
    top-level guard, reach _one_holds, and must NOT automatically 'hold'.
    This prevents a future unknown type from always activating.
    """
    from custom_components.svitgrid.harvest.event_evaluator import _one_holds

    unknown = {"type": "future_ai_condition", "param": 42}
    signals = {"batterySoc": 80, "pvPowerW": 1000, "loadPowerW": 500}
    # fail-closed: unknown type → False regardless of held state
    assert _one_holds(unknown, signals, False) is False
    assert _one_holds(unknown, signals, True) is False


def test_custom_unknown_condition_type_does_not_activate():
    """Custom event with an unrecognized condition type never activates."""
    event = {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "unknown_future_type", "someParam": True}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
            "sustainMinutes": 0,
        },
    }
    reading = {"batterySoc": 80, "pvPower": 0, "loadPower": 500, "gridPower": 0}
    # First call: condition never holds → stays idle (no start_sustain)
    r1 = evaluate_event(event, reading, _idle(), _NOW, TZ)
    assert r1.action != "activate"
    assert r1.new_state.get("status", "idle") == "idle"


def test_battery_maintenance_completed_holds_without_writing():
    """A completed run in-window holds and writes nothing.

    The activation wrote set_solar_sell {solarSell: 0} once. This test used to
    expect it again on every tick, returned with action "hold"; the scheduler
    never dispatches a hold, so it was never written. A completed run with no
    grid fallback has nothing more to write until the window ends.
    """
    event = {
        "mode": "battery_maintenance",
        "schedule": _in_window_schedule(),
        "config": {"gridFallbackHour": 20},  # 20:00 Kyiv, not reached at 15:00
    }
    reading = {"batterySoc": 99}
    state = _active(completed=True, maintenancePriorSolarSell=False)
    result = evaluate_event(event, reading, state, _NOW, TZ)
    assert result.action == "hold"
    assert result.new_state.get("completed") is True
    assert result.commands == []


def test_sell_to_grid_smart_reactivates_after_pv_recovery():
    """ON-edge recovery: pending_condition + conditionMetSince > 2min + PV back above
    threshold → activate (mirrors the tested OFF-edge hysteresis).

    State machine: active→(pv drops)→deactivate→pending_condition→(pv recovers
    + 2min sustain)→activate.
    """
    event = {
        "mode": "sell_to_grid",
        "schedule": _in_window_schedule(),
        "config": {"sellMode": "smart", "pvThresholdW": 500},
    }
    state = {
        "status": "pending_condition",
        "conditionMetSince": _ago(3),  # 3 min elapsed → ON hysteresis met
        "previousWorkMode": 2,
    }
    result = evaluate_event(event, {"pvPower": 1200}, state, _NOW, TZ)
    assert result.action == "activate"
    assert result.new_state["status"] == "active"
    cmds = dict(result.commands)
    assert cmds["set_work_mode"]["workMode"] == 0


# ══════════════════════════════════════════════════════════════════════════════
# battery_maintenance restore
# ══════════════════════════════════════════════════════════════════════════════


def test_battery_maintenance_restores_the_table_its_fallback_captured():
    event = {"mode": "battery_maintenance", "schedule": _out_window_schedule(), "config": {}}
    state = _active(maintenancePriorSolarSell=True, gridFallbackFired=True, prevSlots=_PRIOR_TABLE)
    result = evaluate_event(event, {"batterySoc": 60}, state, _NOW, TZ)
    assert result.action == "deactivate"
    assert result.commands == [
        ("set_solar_sell", {"solarSell": 1}),
        ("restore_battery_charge", {"prevSlots": _PRIOR_TABLE}),
    ]
    assert "lastCommandError" not in result.new_state


def test_battery_maintenance_without_a_captured_table_restores_solar_sell_only():
    event = {"mode": "battery_maintenance", "schedule": _out_window_schedule(), "config": {}}
    state = _active(maintenancePriorSolarSell=False, gridFallbackFired=True)
    result = evaluate_event(event, {"batterySoc": 60}, state, _NOW, TZ)
    assert result.commands == [("set_solar_sell", {"solarSell": 0})]
    assert result.new_state["lastCommandError"]["reason"] == "prev_read_failed"
    assert result.new_state["lastCommandError"]["command"] == "restore_battery_charge"


def test_battery_maintenance_without_a_fallback_restores_no_charge():
    event = {"mode": "battery_maintenance", "schedule": _out_window_schedule(), "config": {}}
    state = _active(maintenancePriorSolarSell=False)
    result = evaluate_event(event, {"batterySoc": 60}, state, _NOW, TZ)
    assert result.commands == [("set_solar_sell", {"solarSell": 0})]
    assert "lastCommandError" not in result.new_state


# ─────────────── Priority profile on an edge island (svitgrid#1254) ───────────

_PI30 = {"modelId": "edecoa_em_624a", "transport": "pi30_serial", "protocolId": "pi30"}
_SNA = {"modelId": "luxpower_sna_5000_wpv", "transport": "modbus_rtu", "protocolId": "modbus_rtu"}


def _priority_rule(state: dict) -> dict:
    return {
        "id": "rule-1",
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "custom",
        "schedule": {"recurrence": "always"},
        "config": {
            "customActions": [{"type": "priority_profile", "profile": "grid_charge"}],
            "customConditions": [{"type": "battery_soc", "op": "lte", "threshold": 60}],
            "sustainMinutes": 0,
        },
        "executionState": state,
    }


_RULE_READING = {"batterySoc": 50, "pvPower": 0, "loadPower": 200, "timestamp": _NOW.isoformat()}
_SIX_HOURS_S = 6 * 3600


def test_smg_map_limits_rule_actions_for_each_smartess_model():
    state = {"status": "pending_condition", "conditionMetSince": _ago(1)}
    for model in ("anenji_anj_4200", "anenji_anj_5kw", "anenji_anj_6200", "anenji_anj_11kw"):
        inv = {"modelId": model, "protocolId": "eybond_at"}
        for number in (1, 2, 3, 4, 5, 6, 7, 11, None):
            settings = (
                None
                if number is None
                else {"kind": "smg", "model_id": model, "body": {"protocolNumber": number}}
            )
            result = evaluate_event(
                _priority_rule(state),
                _RULE_READING,
                state,
                _NOW,
                TZ,
                inverter=inv,
                settings=settings,
            )
            if number in (11, None):
                assert result.commands[0][0] == "apply_priority_profile"
            else:
                assert result.commands == []


def test_an_always_rule_applies_for_at_most_six_hours():
    state = {"status": "pending_condition", "conditionMetSince": _ago(1)}
    decision = evaluate_event(_priority_rule(state), _RULE_READING, state, _NOW, TZ, inverter=_PI30)

    revert_at = int(_NOW.timestamp()) + _SIX_HOURS_S + 600
    assert decision.action == "activate"
    assert decision.commands == [
        ("apply_priority_profile", {"profile": "grid_charge", "revertAt": revert_at})
    ]
    assert decision.new_state["priorityRevertAt"] == revert_at


def test_smg_priority_waits_for_current_measurements_before_renewal():
    inv = {"modelId": "anenji_anj_6200", "protocolId": "eybond_at"}
    settings = {"kind": "smg", "body": {"protocolNumber": 11}}
    state = {"status": "active", "priorityRevertAt": int(_NOW.timestamp()) + 25 * 60}
    for condition in (
        {"type": "battery_soc", "op": "lte", "threshold": 60},
        {"type": "pv_power", "op": "lte", "thresholdW": 500},
        {"type": "load_power", "op": "lte", "thresholdW": 500},
        {"type": "grid_voltage", "op": "lte", "thresholdV": 240},
    ):
        event = _priority_rule(state)
        event["config"]["customConditions"] = [condition]
        for ts in (_ago(16), None, "bad", _ago(-6), _ago(0)):
            reading = {**_RULE_READING, "phaseVoltages": [230.0], "timestamp": ts}
            decision = evaluate_event(
                event, reading, state, _NOW, TZ, inverter=inv, settings=settings
            )
            if ts == _ago(0):
                assert decision.commands[0][0] == "apply_priority_profile", condition
            else:
                assert decision.commands == [], (condition, ts)
                assert decision.new_state["priorityRevertAt"] == state["priorityRevertAt"]


def test_smg_priority_cannot_renew_from_an_old_grid_verdict():
    inv = {"modelId": "anenji_anj_6200", "protocolId": "eybond_at"}
    settings = {"kind": "smg", "body": {"protocolNumber": 11}}
    state = {"status": "active", "priorityRevertAt": int(_NOW.timestamp()) + 25 * 60}
    event = _priority_rule(state)
    event["config"]["customConditions"] = [{"type": "grid", "state": "up"}]
    for age in (16, 0):
        reading = {**_RULE_READING, "gridRelayClosed": True, "timestamp": _ago(age)}
        decision = evaluate_event(event, reading, state, _NOW, TZ, inverter=inv, settings=settings)
        if age:
            assert decision.commands == []
            assert decision.new_state["priorityRevertAt"] == state["priorityRevertAt"]
        else:
            assert decision.commands[0][0] == "apply_priority_profile"


def test_smg_priority_renewal_requires_fresh_inverter_temperature():
    inv = {"modelId": "anenji_anj_6200", "protocolId": "eybond_at"}
    settings = {"kind": "smg", "body": {"protocolNumber": 11}}
    state = {"status": "active", "priorityRevertAt": int(_NOW.timestamp()) + 25 * 60}
    event = _priority_rule(state)
    event["config"]["customConditions"] = [
        {"type": "inverter_temperature", "op": "gte", "thresholdC": 60, "releaseThresholdC": 55}
    ]
    for age in (20, 0):
        reading = {**_RULE_READING, "inverterTemperature": 62, "timestamp": _ago(age)}
        decision = evaluate_event(event, reading, state, _NOW, TZ, inverter=inv, settings=settings)
        if age == 0:
            assert decision.commands[0][0] == "apply_priority_profile"
        else:
            assert decision.commands == []
            assert decision.new_state["priorityRevertAt"] == state["priorityRevertAt"]


def test_an_always_rule_renews_before_revert_at():
    """An always rule re-applies once less than 30 minutes of its hold remain,
    so the box never reverts it after six hours while the condition holds."""
    held_until_s = int(_NOW.timestamp()) + 25 * 60
    state = {
        "status": "active",
        "priorityRevertAt": held_until_s + 600,
        "priorityProfilePrev": {"protocol": "pi30", "outputPriority": 2, "chargerPriority": 3},
        "priorityApplyCmdId": "cmd-apply-1",
    }
    decision = evaluate_event(_priority_rule(state), _RULE_READING, state, _NOW, TZ, inverter=_PI30)

    revert_at = int(_NOW.timestamp()) + _SIX_HOURS_S + 600
    assert decision.action == "update"
    assert decision.commands == [
        ("apply_priority_profile", {"profile": "grid_charge", "revertAt": revert_at})
    ]
    assert decision.new_state["priorityRevertAt"] == revert_at
    # The owner's values from the first apply stay held for the restore.
    assert decision.new_state["priorityProfilePrev"] == state["priorityProfilePrev"]


def test_an_always_rule_does_not_renew_early():
    state = {"status": "active", "priorityRevertAt": int(_NOW.timestamp()) + 2 * 3600 + 600}
    decision = evaluate_event(_priority_rule(state), _RULE_READING, state, _NOW, TZ, inverter=_PI30)
    assert decision.action == "hold"
    assert decision.commands == []


def test_a_rule_restores_prev_when_its_condition_goes():
    prev = {"protocol": "pi30", "outputPriority": 2, "chargerPriority": 3}
    state = {
        "status": "active",
        "priorityRevertAt": int(_NOW.timestamp()) + 3600,
        "priorityProfilePrev": prev,
        "priorityApplyCmdId": "cmd-apply-1",
    }
    reading = {**_RULE_READING, "batterySoc": 90}
    decision = evaluate_event(_priority_rule(state), reading, state, _NOW, TZ, inverter=_PI30)
    assert decision.action == "deactivate"
    assert decision.commands == [
        ("restore_priority_profile", {"prev": prev, "cmdId": "cmd-apply-1"})
    ]
    assert "priorityProfilePrev" not in decision.new_state


def test_battery_charge_on_a_priority_brand_restores_at_target_soc():
    prev = {"protocol": "pi30", "outputPriority": 2, "chargerPriority": 3}
    state = {"status": "active", "priorityProfilePrev": prev, "priorityApplyCmdId": "c1"}
    event = {
        "id": "evt-1",
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "battery_charge",
        "schedule": {"recurrence": "daily", "startTime": "14:00", "endTime": "16:00"},
        "config": {"targetSoc": 80, "chargeSource": "grid"},
        "executionState": state,
    }
    decision = evaluate_event(event, {"batterySoc": 85}, state, _NOW, TZ, inverter=_PI30)
    assert decision.commands == [("restore_priority_profile", {"prev": prev, "cmdId": "c1"})]
    assert decision.new_state["status"] == "idle"

    # The same occurrence never re-arms, even below the target.
    again = evaluate_event(event, {"batterySoc": 50}, decision.new_state, _NOW, TZ, inverter=_PI30)
    assert again.commands == []


def test_use_battery_on_an_sna_is_refused():
    """An SNA has no battery_first: the box would report success and do nothing."""
    event = {
        "id": "evt-1",
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "use_battery",
        "schedule": {"recurrence": "daily", "startTime": "14:00", "endTime": "16:00"},
        "config": {},
        "executionState": {"status": "idle"},
    }
    decision = evaluate_event(
        event, {"batterySoc": 50}, {"status": "idle"}, _NOW, TZ, inverter=_SNA
    )
    assert decision.commands == []
    assert decision.skip_reason == "profile_unsupported"


# ══════════════════════════════════════════════════════════════════════════════
# A missing load is unknown, never 0 W (svitgrid #1562)
# ══════════════════════════════════════════════════════════════════════════════


def _low_load_rule() -> dict:
    return {
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {
            "customConditions": [{"type": "load_power", "op": "lte", "thresholdW": 300}],
            "customActions": [{"command": "set_work_mode", "payload": {"workMode": 0}}],
            "sustainMinutes": 0,
        },
    }


def test_custom_load_power_is_not_met_on_a_reading_without_load():
    """SolaX, Megarevo and Huawei never report load. Read as 0 W, `load <= N`
    held forever; the API's evaluator now treats it as unknown (#1562)."""
    reading = {"batterySoc": 70, "pvPower": 0, "gridPower": 0}
    r1 = evaluate_event(_low_load_rule(), reading, _idle(), _NOW, TZ)
    r2 = evaluate_event(_low_load_rule(), reading, r1.new_state, _NOW, TZ)
    assert r2.action != "activate"
    assert r2.commands == []
    assert r2.new_state.get("status", "idle") == "idle"


def test_custom_load_power_releases_an_active_rule_when_load_goes_missing():
    reading = {"batterySoc": 70, "pvPower": 0, "gridPower": 0}
    result = evaluate_event(_low_load_rule(), reading, _active(), _NOW, TZ)
    assert result.action == "deactivate"


def test_custom_load_power_still_reads_a_real_zero():
    reading = {"batterySoc": 70, "pvPower": 0, "loadPower": 0, "gridPower": 0}
    r1 = evaluate_event(_low_load_rule(), reading, _idle(), _NOW, TZ)
    r2 = evaluate_event(_low_load_rule(), reading, r1.new_state, _NOW, TZ)
    assert r2.action == "activate"


# ─── consume_from_sun with socket control (svitgrid D-2159) ───────────────────


def _sun(**config) -> dict:
    return {
        "mode": "consume_from_sun",
        "schedule": _in_window_schedule(),
        "config": {
            "socOnThreshold": 95,
            "socOffThreshold": 80,
            "solarFloorW": 500,
            "minDurationMinutes": 5,
            "smartDeviceIds": ["boiler"],
            **config,
        },
    }


def test_consume_from_sun_activates_with_socket_control_after_the_sustain():
    state = {"status": "pending_condition", "conditionMetSince": _ago(10)}
    reading = {"batterySoc": 96, "pvPower": 300, "pvVoltage1": 380, "batteryPower": 0}
    result = evaluate_event(_sun(), reading, state, _NOW, TZ, socket_control=True)
    assert result.action == "activate"
    assert result.commands == []
    assert result.new_state["status"] == "active"
    assert result.new_state["lastActivatedAt"] == _NOW.isoformat()


def test_consume_from_sun_with_socket_control_reads_the_sun_from_pv_voltage():
    """A full battery curtails PV power to the load, so the cloud reads the
    panels' voltage instead (PV_VOLTAGE_FLOOR_V 50)."""
    curtailed = {"batterySoc": 100, "pvPower": 120, "pvVoltage1": 410, "batteryPower": 0}
    dark = {"batterySoc": 100, "pvPower": 0, "pvVoltage1": 3, "batteryPower": 0}
    started = evaluate_event(_sun(), curtailed, _idle(), _NOW, TZ, socket_control=True)
    assert started.new_state["status"] == "pending_condition"
    waiting = evaluate_event(_sun(), dark, _idle(), _NOW, TZ, socket_control=True)
    assert waiting.new_state["status"] == "idle"


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"pvVoltage2": 54, "pvChargePower": 0}, "idle"),
        ({"pvVoltage1": 3, "pvVoltage2": 54, "pvChargePower": 0}, "idle"),
        ({"pvVoltage2": 89.9, "pvChargePower": 0}, "idle"),
        ({"pvVoltage2": 90, "pvChargePower": 0}, "pending_condition"),
        ({"pvVoltage1": 54, "pvChargePower": 0}, "pending_condition"),
        ({"pvVoltage1": 310, "pvVoltage2": 54, "pvChargePower": 0}, "pending_condition"),
        ({"pvVoltage2": 54}, "pending_condition"),
        ({"pvVoltage2": 54, "pvChargePower": None}, "pending_condition"),
        ({"pvVoltage3": 54, "pvChargePower": 0}, "pending_condition"),
    ],
)
def test_input_2_of_an_anern_has_no_sun_at_its_night_voltage(fields, status):
    """It floats at 40 to 54 V at night. `pvChargePower` marks its PI30 reading.
    The API has the same rule (smart-loads.ts, svitgrid D-3743)."""
    reading = {"batterySoc": 100, "pvPower": 0, "batteryPower": 0, **fields}
    result = evaluate_event(_sun(), reading, _idle(), _NOW, TZ, socket_control=True)
    assert result.new_state["status"] == status


def test_the_night_voltage_ends_the_wait_for_the_sockets():
    state = {"status": "pending_condition", "conditionMetSince": _ago(10)}
    reading = {"batterySoc": 100, "pvPower": 0, "pvVoltage2": 54, "pvChargePower": 0}
    result = evaluate_event(_sun(), reading, state, _NOW, TZ, socket_control=True)
    assert (result.action, result.new_state["status"]) == ("hold", "idle")


def test_consume_from_sun_with_socket_control_releases_after_the_off_sustain():
    active = _active(conditionLostSince=_ago(6))
    reading = {"batterySoc": 70, "pvPower": 2000, "pvVoltage1": 400, "batteryPower": 0}
    result = evaluate_event(_sun(), reading, active, _NOW, TZ, socket_control=True)
    assert result.action == "deactivate"
    assert result.new_state["status"] == "idle"


def test_consume_from_sun_with_socket_control_and_no_socket_holds():
    state = {"status": "pending_condition", "conditionMetSince": _ago(10)}
    reading = {"batterySoc": 96, "pvVoltage1": 380, "batteryPower": 0}
    result = evaluate_event(_sun(smartDeviceIds=[]), reading, state, _NOW, TZ, socket_control=True)
    assert result.action == "hold"


# ══════════════════════════════════════════════════════════════════════════════
# battery_maintenance_charge: the cloud's due check on both paths (svitgrid D-2163)
# ══════════════════════════════════════════════════════════════════════════════

_DEYE = "deye_sg04lp3"
_MAINT = {
    "enabled": True,
    "intervalDays": 21,
    "lastRunAt": None,
    "lastRunOutcome": None,
    "gridFallbackOffsetMinutes": 120,
    "fillStartTime": None,
    "drainEnabled": False,
    "drainStartTime": None,
    "drainEndTime": None,
    "drainTargetSocPercent": None,
    "forcedNextRunDate": None,
}
# Three days before _NOW: inside a 21-day interval.
_RAN_RECENTLY = "2026-06-26T09:00:00.000Z"


def _maint_event(state: dict | None = None, **schedule) -> dict:
    return {
        "id": "maint-1",
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "battery_maintenance_charge",
        "schedule": {**_in_window_schedule(), **schedule},
        "config": {},
        "executionState": state or {},
    }


def _maint(event, reading, state, maintenance=None, now=_NOW, **kw):
    kw.setdefault("model_id", _DEYE)
    return evaluate_event(event, reading, state, now, TZ, maintenance=maintenance, **kw)


def test_maintenance_with_no_settings_is_held_with_its_reason():
    """The live bug's guard: without the interval, a daily event would charge daily."""
    decision = _maint(_maint_event(), {"batterySoc": 50}, _idle())
    assert decision.action == "skip"
    assert decision.commands == []
    assert decision.skip_reason == "maintenance_settings_missing"
    assert decision.new_state["skippedReason"] == "maintenance_settings_missing"


def test_maintenance_due_activates_with_solar_sell_off():
    decision = _maint(_maint_event(), {"batterySoc": 50}, _idle(), _MAINT)
    assert decision.action == "activate"
    assert decision.commands == [("set_solar_sell", {"solarSell": 0})]
    assert "skippedReason" not in decision.new_state


def test_maintenance_inside_its_interval_is_not_due():
    settings = {**_MAINT, "lastRunAt": _RAN_RECENTLY}
    decision = _maint(_maint_event(), {"batterySoc": 50}, _idle(), settings)
    assert decision.action == "skip"
    assert decision.skip_reason == "maintenance_not_due"
    assert decision.commands == []
    assert "skippedReason" not in decision.new_state


def test_maintenance_disabled_in_settings_is_not_due():
    decision = _maint(_maint_event(), {"batterySoc": 50}, _idle(), {**_MAINT, "enabled": False})
    assert decision.skip_reason == "maintenance_not_due"


def test_maintenance_forced_for_today_runs_inside_its_interval():
    # 2026-06-29 in Kyiv.
    settings = {**_MAINT, "lastRunAt": _RAN_RECENTLY, "forcedNextRunDate": "2026-06-29"}
    decision = _maint(_maint_event(), {"batterySoc": 50}, _idle(), settings)
    assert decision.action == "activate"


def test_maintenance_run_now_bypasses_the_due_check():
    """A run-now event (recurrence none) is the owner's explicit tap, as in the cloud."""
    event = _maint_event(recurrence="none", startDate="2026-06-29")
    decision = _maint(event, {"batterySoc": 50}, _idle())
    assert decision.action == "activate"


def test_maintenance_run_in_progress_is_not_regated():
    """Its own completion stamps today; the run must still hold to its window end."""
    settings = {**_MAINT, "lastRunAt": _NOW.isoformat()}
    state = _active(completed=True, maintenancePriorSolarSell=True)
    decision = _maint(_maint_event(state), {"batterySoc": 99}, state, settings)
    assert decision.action == "hold"
    assert decision.skip_reason is None


def test_maintenance_grid_fallback_hour_comes_from_the_offset():
    """19 - ceil(offset / 60), as deriveMaintenanceFallbackHour: 240 min -> 15:00."""
    state = _active(maintenancePriorSolarSell=False)
    late = _maint(
        _maint_event(state), {"batterySoc": 70}, state, {**_MAINT, "gridFallbackOffsetMinutes": 240}
    )
    assert late.action == "update"
    [(name, payload)] = late.commands
    assert name == "set_battery_charge"
    assert payload["gridChargeEnabled"] is True
    assert payload["gridChargeSoc"] == 100

    # The default 120 min gives 17:00, still ahead at 15:00 Kyiv.
    early = _maint(_maint_event(state), {"batterySoc": 70}, state, _MAINT)
    assert early.commands == []


def test_maintenance_event_fallback_hour_wins_over_the_offset():
    state = _active(maintenancePriorSolarSell=False)
    event = {**_maint_event(state), "config": {"gridFallbackHour": 20}}
    decision = _maint(
        event, {"batterySoc": 70}, state, {**_MAINT, "gridFallbackOffsetMinutes": 360}
    )
    assert decision.commands == []


def test_maintenance_completion_is_recorded_once():
    state = _active(maintenancePriorSolarSell=False)
    first = _maint(_maint_event(state), {"batterySoc": 99}, state, _MAINT)
    assert first.new_state["completed"] is True
    assert first.maintenance_run == "completed"

    again = _maint(_maint_event(first.new_state), {"batterySoc": 100}, first.new_state, _MAINT)
    assert again.maintenance_run is None


def test_maintenance_window_end_without_completion_is_incomplete():
    state = _active(maintenancePriorSolarSell=True)
    event = _maint_event(state, **_out_window_schedule())
    decision = _maint(event, {"batterySoc": 80}, state, _MAINT)
    assert decision.action == "deactivate"
    assert decision.commands == [("set_solar_sell", {"solarSell": 1})]
    assert decision.maintenance_run == "incomplete"


def test_maintenance_window_end_after_completion_records_nothing_more():
    state = _active(maintenancePriorSolarSell=True, completed=True)
    event = _maint_event(state, **_out_window_schedule())
    decision = _maint(event, {"batterySoc": 95}, state, _MAINT)
    assert decision.action == "deactivate"
    assert decision.maintenance_run is None


def test_maintenance_with_fill_windows_is_held_on_the_register_path():
    """The cloud's fill/drain phase machine is not ported: no charge, and the app
    keeps its warning, rather than a charge the owner did not set up."""
    settings = {**_MAINT, "fillStartTime": "02:00"}
    decision = _maint(_maint_event(), {"batterySoc": 50}, _idle(), settings)
    assert decision.action == "skip"
    assert decision.commands == []
    assert decision.skip_reason == "maintenance_windows_unsupported"
    assert decision.new_state["skippedReason"] == "maintenance_windows_unsupported"


def test_maintenance_on_a_model_the_cloud_does_not_write_is_held():
    for model_id in ("huawei_sun2000_10ktl", None):
        decision = _maint(_maint_event(), {"batterySoc": 50}, _idle(), _MAINT, model_id=model_id)
        assert decision.action == "skip"
        assert decision.commands == []
        assert decision.skip_reason == "unsupported_model"


def test_maintenance_on_an_edge_deye_runs_the_register_path():
    inverter = {"modelId": _DEYE, "transport": "solarman_v5", "protocolId": None}
    decision = _maint(
        _maint_event(), {"batterySoc": 50}, _idle(), _MAINT, inverter=inverter, model_id=None
    )
    assert decision.action == "activate"
    assert decision.commands == [("set_solar_sell", {"solarSell": 0})]


# ─── the edge box's priority-profile path ────────────────────────────────────

_PI30_PREV = {"protocol": "pi30", "outputPriority": 2, "chargerPriority": 3}


def test_priority_maintenance_with_no_settings_is_held():
    decision = _maint(_maint_event(), {"batterySoc": 50}, _idle(), inverter=_PI30, model_id=None)
    assert decision.action == "skip"
    assert decision.commands == []
    assert decision.skip_reason == "maintenance_settings_missing"


def test_priority_maintenance_inside_its_interval_does_not_charge():
    """The live bug: a daily event copied from the cloud charged every day."""
    settings = {**_MAINT, "lastRunAt": _RAN_RECENTLY}
    decision = _maint(
        _maint_event(), {"batterySoc": 50}, _idle(), settings, inverter=_PI30, model_id=None
    )
    assert decision.action == "skip"
    assert decision.skip_reason == "maintenance_not_due"
    assert decision.commands == []


def test_priority_maintenance_due_applies_grid_charge():
    settings = {**_MAINT, "fillStartTime": "02:00"}  # windows do not apply on this path
    decision = _maint(
        _maint_event(), {"batterySoc": 50}, _idle(), settings, inverter=_PI30, model_id=None
    )
    assert decision.action == "activate"
    [(name, payload)] = decision.commands
    assert name == "apply_priority_profile"
    assert payload["profile"] == "grid_charge"


def test_priority_maintenance_completion_is_recorded():
    state = {"status": "active", "priorityProfilePrev": _PI30_PREV, "priorityApplyCmdId": "c1"}
    decision = _maint(
        _maint_event(state), {"batterySoc": 99}, state, _MAINT, inverter=_PI30, model_id=None
    )
    assert decision.commands == [("restore_priority_profile", {"prev": _PI30_PREV, "cmdId": "c1"})]
    assert decision.maintenance_run == "completed"


def test_priority_maintenance_full_before_any_apply_is_completed():
    decision = _maint(
        _maint_event(), {"batterySoc": 100}, _idle(), _MAINT, inverter=_PI30, model_id=None
    )
    assert decision.commands == []
    assert decision.maintenance_run == "completed"


def test_priority_maintenance_window_end_without_completion_is_incomplete():
    state = {"status": "active", "priorityProfilePrev": _PI30_PREV, "priorityApplyCmdId": "c1"}
    event = _maint_event(state, **_out_window_schedule())
    decision = _maint(event, {"batterySoc": 80}, state, _MAINT, inverter=_PI30, model_id=None)
    assert decision.action == "deactivate"
    assert decision.maintenance_run == "incomplete"


def test_priority_maintenance_completion_marker_ends_with_the_window():
    state = {"status": "idle", "completed": True, "priorityTargetReachedAt": 1}
    event = _maint_event(state, **_out_window_schedule())
    decision = _maint(event, {"batterySoc": 80}, state, _MAINT, inverter=_PI30, model_id=None)
    assert decision.action == "hold"
    assert "completed" not in decision.new_state


def test_reading_value_renews_smg_and_srne_priority_only_on_fresh_measurement():
    for inv, settings in [
        (
            {"modelId": "anenji_anj_6200", "protocolId": "eybond_at"},
            {"kind": "smg", "body": {"protocolNumber": 11}},
        ),
        ({"modelId": "srne_anenji_12k", "protocolId": "solarman"}, None),
    ]:
        state = {"status": "active", "priorityRevertAt": int(_NOW.timestamp()) + 25 * 60}
        event = _priority_rule(state)
        event["config"]["customConditions"] = [
            dict(type="reading_value", metric="grid_import_w", op="gte", threshold=300)
        ]
        for ts in (None, _ago(16), _ago(0)):
            reading = {**_RULE_READING, "gridPower": 400, "timestamp": ts}
            d = evaluate_event(event, reading, state, _NOW, TZ, inverter=inv, settings=settings)
            if ts == _ago(0):
                assert d.commands[0][0] == "apply_priority_profile"
            else:
                assert d.commands == []


# ══════════════════════════════════════════════════════════════════════════════
# An Anenji's catalogue actions on an inverter this integration reads (D-3873)
# ══════════════════════════════════════════════════════════════════════════════


def _smg_event(*actions: dict) -> dict:
    return {
        "id": "e-smg",
        "inverterId": "inv-1",
        "mode": "custom",
        "schedule": _in_window_schedule(),
        "config": {"customActions": list(actions), "customConditions": []},
    }


_SMG_ACTIONS = (
    {"type": "battery_charge_current", "currentA": 40},
    {"type": "grid_charge_current", "currentA": 20},
    {"type": "smg_soc_thresholds", "backToGridSoc": 25, "backToBatterySoc": 40},
)


def _pending() -> dict:
    return {"status": "pending_condition", "conditionMetSince": _ago(5)}


def test_an_anenji_rule_sends_its_values_not_the_deye_cap():
    result = evaluate_event(
        _smg_event(*_SMG_ACTIONS), {}, _pending(), _NOW, TZ, model_id="anenji_anj_4200"
    )
    assert result.action == "activate"
    assert result.commands == [
        ("set_battery_charge_current", {"batteryChargeCurrentA": 40}),
        ("set_grid_charge_current", {"currentA": 20}),
        ("set_smg_soc_thresholds", {"backToGridSoc": 25, "backToBatterySoc": 40}),
    ]


def test_an_anenji_rule_restores_the_owner_values_with_its_own():
    event = {**_smg_event(*_SMG_ACTIONS), "schedule": _out_window_schedule()}
    state = _active(
        previousSmgBatteryChargeCurrentA=60,
        previousSmgGridChargeCurrentA=30,
        previousSmgBackToGridSoc=20,
        previousSmgBackToBatterySoc=30,
    )
    result = evaluate_event(event, {}, state, _NOW, TZ, model_id="anenji_anj_4200")
    assert result.action == "deactivate"
    assert result.commands == [
        (
            "restore_battery_charge_current",
            {"batteryChargeCurrentA": 60, "expectedBatteryChargeCurrentA": 40},
        ),
        ("restore_grid_charge_current", {"currentA": 30, "expectedCurrentA": 20}),
        (
            "restore_smg_soc_thresholds",
            {
                "backToGridSoc": 20,
                "backToBatterySoc": 30,
                "expectedBackToGridSoc": 25,
                "expectedBackToBatterySoc": 40,
            },
        ),
    ]
    assert "previousSmgBackToGridSoc" not in result.new_state


def test_an_anenji_restore_with_no_owner_value_is_reported():
    event = {**_smg_event(_SMG_ACTIONS[1]), "schedule": _out_window_schedule()}
    result = evaluate_event(event, {}, _active(), _NOW, TZ, model_id="anenji_anj_4200")
    assert result.commands == []
    assert result.new_state["lastCommandError"]["command"] == "restore_grid_charge_current"


def test_a_deye_battery_charge_current_keeps_its_cap_path():
    result = evaluate_event(
        _smg_event(_SMG_ACTIONS[0]), {}, _pending(), _NOW, TZ, model_id="deye_sg04lp3"
    )
    assert result.commands[0][0] == "set_battery_charge_current"
    assert "revertAtMs" in result.commands[0][1]


def test_the_scheduler_keeps_an_anenji_ack_prior_once():
    from custom_components.svitgrid.harvest.event_scheduler_loop import capture_priors

    state: dict = {}
    capture_priors(
        state,
        [
            ("set_battery_charge_current", {"prevSmgBatteryChargeCurrentA": 60.0}),
            ("set_grid_charge_current", {"prevSmgGridChargeCurrentA": 32.5}),
            ("set_smg_soc_thresholds", {"prevSmgBackToGridSoc": 20, "prevSmgBackToBatterySoc": 30}),
        ],
    )
    assert state == {
        "previousSmgBatteryChargeCurrentA": 60.0,
        "previousSmgGridChargeCurrentA": 32.5,
        "previousSmgBackToGridSoc": 20,
        "previousSmgBackToBatterySoc": 30,
    }
    capture_priors(state, [("set_grid_charge_current", {"prevSmgGridChargeCurrentA": 20})])
    assert state["previousSmgGridChargeCurrentA"] == 32.5


# ══════════════════════════════════════════════════════════════════════════════
# The SRNE schedule action on a true island (svitgrid D-4094)
# ══════════════════════════════════════════════════════════════════════════════

_SRNE_IDENTITY = {"versions": [1, 2, 3, 4], "serial": "AJ2412000123"}
_SRNE_EDGE = {"modelId": "srne_anenji_12k", "transport": "solarman_v5", "protocolId": None}


def _srne_snapshot(optional: bool = False, identity=_SRNE_IDENTITY, **words) -> dict:
    """An SRNE settings read: charge 1 at 22:00-06:00 and on, discharge 1 at
    17:30-21:45 and off, then *words* (raw, by address)."""
    schedule = [22 * 256, 6 * 256, 0, 0, 0, 0, 1, 17 * 256 + 30, 21 * 256 + 45, 0, 0, 0, 0, 0]
    for address, word in words.items():
        schedule[int(address[1:]) - 57382] = word
    blocks = [{"startRegister": 57382, "registers": schedule}]
    if optional:
        blocks.append({"startRegister": 57403, "registers": [90] * 6})
    body = {"protocol": "srne", "blocks": blocks}
    if identity is not None:
        body["identity"] = identity
    return {"inverter_id": "inv-1", "model_id": "srne_anenji_12k", "kind": "srne", "body": body}


def _srne_event(values: dict, schedule=None, event_id: str = "e-srne") -> dict:
    return {
        "id": event_id,
        "name": "Нічний заряд",
        "inverterId": "inv-1",
        "mode": "custom",
        "schedule": schedule or _in_window_schedule(),
        "config": {
            "customActions": [{"type": "srne_schedule", "values": values}],
            "customConditions": [],
        },
    }


_SRNE_VALUES = {"chargeSlot1Start": "23:00", "chargeSlot1End": "05:00", "timedChargeEnable": 1}
_SRNE_HELD = {
    "identity": _SRNE_IDENTITY,
    "prev": {"chargeSlot1Start": "22:00", "chargeSlot1End": "06:00", "timedChargeEnable": 1},
    "applied": dict(_SRNE_VALUES),
}


def _srne(event, state, settings=None, *, edge: bool = False, others=()):
    kw = {"inverter": _SRNE_EDGE} if edge else {"model_id": "srne_anenji_12k"}
    return evaluate_event(
        event, {}, state, _NOW, TZ, others, settings=settings or _srne_snapshot(), **kw
    )


@pytest.mark.parametrize("edge", [False, True])
def test_an_srne_schedule_sets_its_values_with_the_event_end_as_deadline(edge):
    event = _srne_event(
        _SRNE_VALUES, {"recurrence": "daily", "startTime": "14:00", "endTime": "16:00"}
    )
    result = _srne(event, _pending(), edge=edge)
    assert result.action == "activate"
    # 16:00 Kyiv is 13:00 UTC; the board's margin is added as for a profile.
    deadline = int(datetime(2026, 6, 29, 13, 0, tzinfo=UTC).timestamp()) + 600
    assert result.commands == [
        (
            "set_srne_schedule",
            {"identity": _SRNE_IDENTITY, "values": _SRNE_VALUES, "deadline": deadline},
        )
    ]


@pytest.mark.parametrize(
    "values,settings,reason",
    [
        ({"chargeSlot1Start": "23:00"}, None, "window_incomplete"),
        ({"lowSocAlarm": 20}, None, "setting_not_writable"),
        ({"chargeSlot1Start": "23:00", "chargeSlot1End": "25:00"}, None, "value_out_of_range"),
        ({"chargeSlot2Start": "04:00", "chargeSlot2End": "07:00"}, None, "window_overlap"),
        ({"chargeSlot2Start": "05:00", "chargeSlot2End": "05:00"}, None, "window_start_equals_end"),
        # Discharge 17:30-21:45 is off on the unit; switching it on while charge
        # 1 is moved over it clashes.
        (
            {"chargeSlot1Start": "18:00", "chargeSlot1End": "20:00", "timedDischargeEnable": 1},
            None,
            "charge_discharge_overlap",
        ),
        ({"chargeSlot1StopSoc": 80}, None, "register_not_read"),
        ({"timedChargeEnable": 0}, {"kind": "deye", "body": {}}, "settings_not_read"),
        ({"timedChargeEnable": 0}, _srne_snapshot(identity=None), "identity_unknown"),
    ],
)
def test_an_srne_schedule_that_fails_a_check_is_skipped_unsent(values, settings, reason):
    result = _srne(_srne_event(values), _pending(), settings)
    assert result.action == "skip" and result.skip_reason == reason
    assert result.commands == []
    assert result.new_state["skipReason"] == reason


def test_an_srne_schedule_checks_the_windows_against_the_live_read():
    # The same values pass while charge 2 is unset and fail once the read
    # shows the owner set it by hand.
    values = {"chargeSlot1Start": "23:00", "chargeSlot1End": "05:00"}
    assert _srne(_srne_event(values), _pending()).action == "activate"
    clash = _srne_snapshot(E57384=4 * 256, E57385=7 * 256)
    assert _srne(_srne_event(values), _pending(), clash).skip_reason == "window_overlap"


def test_an_srne_schedule_optional_row_passes_once_it_was_read():
    result = _srne(
        _srne_event({"chargeSlot1StopSoc": 80}), _pending(), _srne_snapshot(optional=True)
    )
    assert result.action == "activate"


def test_one_srne_schedule_event_at_a_time():
    other = {
        **_srne_event(_SRNE_VALUES, event_id="e-other"),
        "executionState": _active(srneSchedule=_SRNE_HELD),
    }
    result = _srne(_srne_event({"timedDischargeEnable": 0}), _pending(), others=[other])
    assert result.action == "skip" and result.skip_reason == "schedule_held_by_other"
    # Another inverter's event holds nothing here.
    elsewhere = {**other, "inverterId": "inv-2"}
    assert (
        _srne(_srne_event({"timedDischargeEnable": 0}), _pending(), others=[elsewhere]).action
        == "activate"
    )


@pytest.mark.parametrize("edge", [False, True])
def test_an_srne_schedule_restores_what_the_set_reported_at_the_end(edge):
    event = _srne_event(_SRNE_VALUES, _out_window_schedule())
    result = _srne(event, _active(srneSchedule=_SRNE_HELD), edge=edge)
    assert result.action == "deactivate"
    assert result.commands == [
        (
            "restore_srne_schedule",
            {
                "identity": _SRNE_IDENTITY,
                "values": _SRNE_HELD["prev"],
                "expected": _SRNE_HELD["applied"],
            },
        )
    ]
    assert "srneSchedule" not in result.new_state
    assert result.new_state["status"] == "idle"
    # Restored: the next evaluation sends nothing more.
    again = _srne(event, result.new_state, edge=edge)
    assert again.commands == []


def test_an_srne_schedule_restores_only_the_words_it_held():
    held = {**_SRNE_HELD, "prev": {"chargeSlot1Start": "22:00", "chargeSlot1End": "06:00"}}
    result = _srne(_srne_event(_SRNE_VALUES, _out_window_schedule()), _active(srneSchedule=held))
    assert result.commands[0][1]["values"] == held["prev"]
    assert result.commands[0][1]["expected"] == {
        "chargeSlot1Start": "23:00",
        "chargeSlot1End": "05:00",
    }


def test_an_srne_schedule_that_never_reached_the_inverter_restores_nothing():
    result = _srne(_srne_event(_SRNE_VALUES, _out_window_schedule()), _active())
    assert result.commands == []


def test_an_srne_schedule_rule_restores_when_its_condition_goes():
    event = _srne_event(_SRNE_VALUES)
    event["config"]["customConditions"] = [{"type": "battery_soc", "op": "lte", "threshold": 30}]
    state = _active(srneSchedule=_SRNE_HELD, conditionLostSince=_ago(30))
    result = evaluate_event(
        event,
        {"batterySoc": 80},
        state,
        _NOW,
        TZ,
        settings=_srne_snapshot(),
        model_id="srne_anenji_12k",
    )
    assert result.action == "deactivate"
    assert result.commands[0][0] == "restore_srne_schedule"


def test_an_srne_schedule_rule_renews_its_deadline_before_it_runs_out():
    event = _srne_event(_SRNE_VALUES, {"recurrence": "always"})
    soon = int(_NOW.timestamp()) + 600 + 10 * 60  # 10 minutes of hold left
    state = _active(srneSchedule=_SRNE_HELD, srneScheduleDeadline=soon)
    result = _srne(event, state, edge=True)
    assert result.action == "update"
    name, payload = result.commands[0]
    assert name == "set_srne_schedule" and payload["deadline"] > soon
    assert result.new_state["srneScheduleDeadline"] == payload["deadline"]
    # Plenty of hold left: nothing is sent.
    later = _srne(event, {**state, "srneScheduleDeadline": soon + 3 * 3600}, edge=True)
    assert later.commands == []


# ══════════════════════════════════════════════════════════════════════════════
# Two or more windowed events on one setting (the overlap class of svitgrid
# D-4323). The owner's value survives, and while any event still runs, the
# setting holds the value of the one that started last.
# ══════════════════════════════════════════════════════════════════════════════

_OWNER_CAP_W = 9000
_OWNER_GRID_A = 30


def _overlap_event(event_id: str, start: str, end: str, action: dict) -> dict:
    return {
        "id": event_id,
        "inverterId": "inv-1",
        "enabled": True,
        "mode": "custom",
        "schedule": {"startTime": start, "endTime": end, "recurrence": "daily"},
        "config": {"customActions": [action], "customConditions": []},
        "executionState": {},
    }


def _cap(event_id: str, start: str, end: str, watts: int) -> dict:
    return _overlap_event(event_id, start, end, {"type": "sell_power_cap", "valueW": watts})


def _grid(event_id: str, start: str, end: str, amps: float) -> dict:
    return _overlap_event(event_id, start, end, {"type": "grid_charge_current", "currentA": amps})


class _AnenjiGridCurrent:
    """An Anenji's grid charge current as smg_rule_write runs it: a restore
    that names a value the unit no longer holds is skipped (superseded)."""

    def __init__(self, amps: float):
        self.amps = float(amps)

    async def dispatch(self, name, payload):
        prev = self.amps
        if name == "set_grid_charge_current":
            self.amps = float(payload["currentA"])
            return {"readBack": True, "prevSmgGridChargeCurrentA": prev}
        if name == "restore_grid_charge_current":
            expected = payload.get("expectedCurrentA")
            if expected is not None and abs(self.amps - expected) > 0.05:
                return {"skipped": "superseded"}
            self.amps = float(payload["currentA"])
            return {"readBack": True, "prevSmgGridChargeCurrentA": prev}
        raise AssertionError(f"unexpected command {name}")


async def _timeline(events: list, unit, read, checkpoints: list[str], model_id=None) -> list:
    """Run the scheduler every 5 minutes from 09:50 to 12:30 UTC and read the
    setting at each checkpoint."""
    from custom_components.svitgrid.harvest.event_scheduler_loop import _tick
    from tests.test_island_prior_restores import _Readings, _Store

    store = _Store(events)
    day = datetime(2026, 10, 15, tzinfo=UTC)
    seen = {}
    for minute in range(9 * 60 + 50, 12 * 60 + 35, 5):
        now = day.replace(hour=minute // 60, minute=minute % 60)
        await _tick(
            _Readings({"batterySoc": 50, "pvPower": 2000}),
            store,
            lambda _i: unit,
            "UTC",
            now,
            model_for=(lambda _i: model_id) if model_id else None,
        )
        seen[f"{minute // 60:02d}:{minute % 60:02d}"] = read(unit)
    return [seen[c] for c in checkpoints]


def _deye():
    from tests.test_island_events_round4 import _Inverter

    return _Inverter(sellPowerCapW=_OWNER_CAP_W)


def _deye_cap(unit) -> int:
    return unit.regs["sellPowerCapW"]


def _anenji():
    return _AnenjiGridCurrent(_OWNER_GRID_A)


def _anenji_amps(unit) -> float:
    return unit.amps


_PARTIAL = {
    "deye": (_cap, _deye, _deye_cap, None, 1000, 2000, _OWNER_CAP_W),
    "anenji": (_grid, _anenji, _anenji_amps, "anenji_anj_4200", 20, 10, _OWNER_GRID_A),
}
# A third value, for the chain of three.
_THIRD = {"deye": 3000, "anenji": 15}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_PARTIAL))
@pytest.mark.parametrize("listed_first", ["early", "late"])
async def test_partial_overlap_hands_on_to_the_later_event_and_ends_on_the_owner(
    kind, listed_first
):
    """A 10:00-11:00 and B 10:30-11:30 on one setting: A's end leaves B's value,
    B's end puts the owner's back, whichever event the store lists first."""
    make, unit_of, read, model, a, b, owner = _PARTIAL[kind]
    early = make("evt-a", "10:00", "11:00", a)
    late = make("evt-b", "10:30", "11:30", b)
    events = [early, late] if listed_first == "early" else [late, early]
    got = await _timeline(events, unit_of(), read, ["10:15", "10:45", "11:15", "11:45"], model)
    assert got == [a, b, b, owner]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_PARTIAL))
@pytest.mark.parametrize("listed_first", ["outer", "inner"])
async def test_nested_event_gives_the_setting_back_to_the_outer_one(kind, listed_first):
    """Outer 10:00-12:00 and inner 10:30-11:00: the inner end puts the outer
    value back for the rest of its window, the outer end the owner's."""
    make, unit_of, read, model, a, b, owner = _PARTIAL[kind]
    outer = make("evt-a", "10:00", "12:00", a)
    inner = make("evt-b", "10:30", "11:00", b)
    events = [outer, inner] if listed_first == "outer" else [inner, outer]
    got = await _timeline(
        events, unit_of(), read, ["10:15", "10:45", "11:15", "11:45", "12:15"], model
    )
    assert got == [a, b, a, a, owner]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_PARTIAL))
async def test_three_overlapping_events_keep_the_latest_and_end_on_the_owner(kind):
    """A 10:00-11:00, B 10:20-12:00, C 10:40-11:30. A's end leaves C's value
    (C started last), C's end puts B's back, B's end the owner's."""
    make, unit_of, read, model, a, b, owner = _PARTIAL[kind]
    c = _THIRD[kind]
    events = [
        make("evt-a", "10:00", "11:00", a),
        make("evt-b", "10:20", "12:00", b),
        make("evt-c", "10:40", "11:30", c),
    ]
    got = await _timeline(
        events,
        unit_of(),
        read,
        ["10:10", "10:30", "10:50", "11:10", "11:40", "12:10"],
        model,
    )
    assert got == [a, b, c, c, b, owner]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_PARTIAL))
async def test_back_to_back_events_each_end_on_the_owner(kind):
    make, unit_of, read, model, a, b, owner = _PARTIAL[kind]
    events = [make("evt-a", "10:00", "11:00", a), make("evt-b", "11:00", "12:00", b)]
    got = await _timeline(events, unit_of(), read, ["10:30", "11:30", "12:30"], model)
    assert got == [a, b, owner]


@pytest.mark.asyncio
async def test_nested_anenji_events_with_one_value_keep_it_for_the_outer_window():
    """Inner and outer write the same current: the inner end must not put the
    owner's value on the unit while the outer event still runs."""
    events = [_grid("evt-a", "10:00", "12:00", 20), _grid("evt-b", "10:30", "11:00", 20)]
    got = await _timeline(
        events, _anenji(), _anenji_amps, ["10:45", "11:15", "12:15"], "anenji_anj_4200"
    )
    assert got == [20, 20, _OWNER_GRID_A]


def test_an_anenji_restore_under_a_live_event_hands_the_setting_to_it():
    """_smg_restore: an event that ends while another one holds the setting
    writes that one's value, named against its own, never the owner's."""
    ending = {**_smg_event(_SMG_ACTIONS[1]), "schedule": _out_window_schedule()}
    holder = {
        **_smg_event({"type": "grid_charge_current", "currentA": 10}),
        "id": "e-holder",
        "executionState": _active(30, previousSmgGridChargeCurrentA=_OWNER_GRID_A),
    }
    state = _active(60, previousSmgGridChargeCurrentA=_OWNER_GRID_A)
    result = evaluate_event(
        ending, {}, state, _NOW, TZ, others=[holder], model_id="anenji_anj_4200"
    )
    assert result.action == "deactivate"
    assert result.commands == [
        ("restore_grid_charge_current", {"currentA": 10, "expectedCurrentA": 20})
    ]
    assert "previousSmgGridChargeCurrentA" not in result.new_state
    assert "lastCommandError" not in result.new_state


def test_an_anenji_restore_ignores_an_event_that_holds_nothing():
    ending = {**_smg_event(_SMG_ACTIONS[1]), "schedule": _out_window_schedule()}
    idle = {
        **_smg_event({"type": "grid_charge_current", "currentA": 10}),
        "id": "e-idle",
        "executionState": {"status": "idle"},
    }
    state = _active(60, previousSmgGridChargeCurrentA=_OWNER_GRID_A)
    result = evaluate_event(ending, {}, state, _NOW, TZ, others=[idle], model_id="anenji_anj_4200")
    assert result.commands == [
        ("restore_grid_charge_current", {"currentA": _OWNER_GRID_A, "expectedCurrentA": 20})
    ]
