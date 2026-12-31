"""The meaning of a power clamp's data points (svitgrid D-2592): a port of the
server's tests (services/api/src/__tests__/services/tuya-meter.test.ts)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.svitgrid.tuya.meter import (
    meter_from_dps,
    next_meter_state,
    raw_numbers,
    stored_state,
)

T0 = datetime(2026, 12, 31, 12, tzinfo=UTC)


def day(at: datetime) -> str:
    return at.date().isoformat()


def test_keeps_only_numbers_of_data_points():
    raw = {"101": 1, "102": 1.5, "103": True, "104": "9", "1234": 1, "x": 1, "105": float("nan")}
    assert raw_numbers(raw) == {"101": 1, "102": 1.5}


def test_scales_each_phase_and_the_totals():
    r = meter_from_dps(
        {"101": 2314, "102": 5500, "103": -1210, "113": 340, "131": 1420, "133": -870, "139": 5}
    )
    assert r == {
        "powerW": -870,
        "consumedWh": 14200,
        "exportedWh": 50,
        "phases": {
            "a": {"powerW": -1210, "voltageV": 231.4, "currentMa": 5500},
            "b": {"powerW": 340},
        },
    }


def test_sums_the_phases_only_when_the_clamp_sends_no_total():
    assert meter_from_dps({"103": 100, "113": -30})["powerW"] == 70
    assert "powerW" not in meter_from_dps({"103": 100, "133": 9_000_000})
    assert meter_from_dps({}) == {"phases": {}}


def test_counts_the_day_and_a_restarted_counter_adds_nothing():
    s = next_meter_state(None, {"consumedWh": 1000}, T0, day)
    assert s["consumedTodayWh"] == 0
    assert "exportedTodayWh" not in s
    s = next_meter_state(s, {"consumedWh": 1500}, T0 + timedelta(minutes=1), day)
    assert s["consumedTodayWh"] == 500
    s = next_meter_state(s, {}, T0 + timedelta(minutes=2), day)
    s = next_meter_state(s, {"consumedWh": 20}, T0 + timedelta(minutes=3), day)
    assert s["consumedTodayWh"] == 500
    s = next_meter_state(s, {"consumedWh": 50}, T0 + timedelta(minutes=4), day)
    assert s["consumedTodayWh"] == 530
    assert next_meter_state(s, {"consumedWh": 99}, T0, day) is s


def test_a_long_gap_over_midnight_adds_nothing_a_short_one_counts():
    late = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    s = next_meter_state(None, {"consumedWh": 1000}, late, day)
    near = next_meter_state(s, {"consumedWh": 1100}, late + timedelta(minutes=15), day)
    assert near["consumedTodayWh"] == 100
    far = next_meter_state(s, {"consumedWh": 1100}, late + timedelta(hours=2), day)
    assert far["consumedTodayWh"] == 0


def test_a_damaged_stored_state_is_dropped():
    assert stored_state({"at": "2026-12-31T12:00:00.000Z", "consumedWh": 1}) is not None
    assert stored_state({"at": "yesterday"}) is None
    assert stored_state({"at": "2026-12-31T12:00:00.000Z", "consumedWh": "1"}) is None
    assert stored_state([]) is None
