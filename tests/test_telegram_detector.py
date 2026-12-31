"""Island Telegram outage detector: the shared cases and the derive path."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from custom_components.svitgrid.telegram.detector import evaluate

CASES = json.loads((Path(__file__).parent / "fixtures" / "island_alert_cases.json").read_text())
MIN_MS = 60_000


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def _run(steps):
    state: dict = {}
    got = []
    for index, step in enumerate(steps):
        for inv_id, reading in step["inverters"].items():
            state, alerts = evaluate(state, "hh1", inv_id, reading, step["atMs"])
            got += [(index, a) for a in alerts]
    return state, got


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_cases(case):
    _, got = _run(case["steps"])
    assert [(i, a.type, a.event_at_ms, a.battery_soc, a.household_id) for i, a in got] == [
        (e["atStep"], e["type"], _ms(e["eventAt"]), e["batterySoc"], "hh1") for e in case["expect"]
    ]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_state_round_trips_through_json(case):
    state = {}
    got = []
    for index, step in enumerate(case["steps"]):
        for inv_id, reading in step["inverters"].items():
            state, alerts = evaluate(state, "hh1", inv_id, reading, step["atMs"])
            state = json.loads(json.dumps(state))
            got += [(index, a.type) for a in alerts]
    assert got == [(e["atStep"], e["type"]) for e in case["expect"]]


def test_missing_grid_present_is_derived_and_first_down_is_held():
    t0 = 1_793_181_600_000
    dead = {"gridVoltage": 0, "gridFrequency": 0, "gridPower": 0, "batterySoc": 70}
    live = {"gridVoltage": 230, "gridFrequency": 50, "gridPower": 500, "batterySoc": 70}
    state, alerts = evaluate({}, "hh1", "inv1", live, t0)
    assert alerts == []
    # The first down reading is held by the debounce: no clock starts.
    state, alerts = evaluate(state, "hh1", "inv1", dead, t0 + MIN_MS)
    assert alerts == []
    # The second confirms the grid down and starts the 5 minute clock.
    state, alerts = evaluate(state, "hh1", "inv1", dead, t0 + 2 * MIN_MS)
    assert alerts == []
    state, alerts = evaluate(state, "hh1", "inv1", dead, t0 + 6 * MIN_MS)
    assert alerts == []
    state, alerts = evaluate(state, "hh1", "inv1", dead, t0 + 7 * MIN_MS)
    assert [(a.type, a.event_at_ms, a.battery_soc) for a in alerts] == [
        ("outage", t0 + 2 * MIN_MS, 70)
    ]
    # The restore waits five minutes of steady grid and is timed at its start.
    state, alerts = evaluate(state, "hh1", "inv1", live, t0 + 9 * MIN_MS)
    assert alerts == []
    state, alerts = evaluate(state, "hh1", "inv1", live, t0 + 14 * MIN_MS)
    assert [(a.type, a.event_at_ms) for a in alerts] == [("grid_restored", t0 + 9 * MIN_MS)]


def test_direct_harvest_per_phase_voltages_count_when_frequency_holds():
    # A harvested reading carries gridVoltageL1..3, not phaseVoltages. The dead
    # phases are the only sign of the outage when the frequency register holds.
    t0 = 1_793_181_600_000
    phases = {"gridVoltageL1": 0, "gridVoltageL2": 0, "gridVoltageL3": 0}
    dead = {**phases, "gridFrequency": 50, "gridPower": 0, "batterySoc": 70}
    live = {
        "gridVoltageL1": 230,
        "gridVoltageL2": 231,
        "gridVoltageL3": 229,
        "gridFrequency": 50,
        "gridPower": 500,
        "batterySoc": 70,
    }
    state, _ = evaluate({}, "hh1", "inv1", live, t0)
    state, _ = evaluate(state, "hh1", "inv1", dead, t0 + MIN_MS)
    state, _ = evaluate(state, "hh1", "inv1", dead, t0 + 2 * MIN_MS)
    state, alerts = evaluate(state, "hh1", "inv1", dead, t0 + 7 * MIN_MS)
    assert [(a.type, a.event_at_ms) for a in alerts] == [("outage", t0 + 2 * MIN_MS)]


def test_per_phase_voltages_alone_can_show_the_outage():
    # 23 register specs carry no frequency. Their voltages are all there is.
    t0 = 1_793_181_600_000
    dead = {"gridVoltageL1": 0, "gridPower": 0, "batterySoc": 70}
    live = {"gridVoltageL1": 230, "gridPower": 500, "batterySoc": 70}
    state, _ = evaluate({}, "hh1", "inv1", live, t0)
    state, _ = evaluate(state, "hh1", "inv1", dead, t0 + MIN_MS)
    state, _ = evaluate(state, "hh1", "inv1", dead, t0 + 2 * MIN_MS)
    state, alerts = evaluate(state, "hh1", "inv1", dead, t0 + 7 * MIN_MS)
    assert [(a.type, a.event_at_ms) for a in alerts] == [("outage", t0 + 2 * MIN_MS)]


def test_restore_uses_reading_timestamp_when_present():
    t0 = 1_793_181_600_000
    edge = {
        "gridPresent": False,
        "gridConfirmedSource": "edge",
        "gridConfirmedAt": datetime.fromtimestamp(t0 / 1000, UTC).isoformat(),
        "batterySoc": 50,
    }
    state, alerts = evaluate({}, "hh1", "inv1", edge, t0)
    assert [a.type for a in alerts] == ["outage"]
    up = {"gridPresent": True, "batterySoc": 51, "timestamp": "2026-10-28T10:20:00.000Z"}
    state, _ = evaluate(state, "hh1", "inv1", up, t0 + 25 * MIN_MS)
    _, alerts = evaluate(state, "hh1", "inv1", {"gridPresent": True}, t0 + 30 * MIN_MS)
    assert alerts[0].event_at_ms == _ms("2026-10-28T10:20:00.000Z")


def _edge(**extra):
    return {"gridPresent": False, "gridConfirmedSource": "edge", **extra}


def test_restore_without_soc_carries_none():
    t0 = 1_793_181_600_000
    state, _ = evaluate({}, "hh1", "inv1", _edge(batterySoc=50), t0)
    state, _ = evaluate(state, "hh1", "inv1", {"gridPresent": True}, t0 + MIN_MS)
    _, alerts = evaluate(state, "hh1", "inv1", {"gridPresent": True}, t0 + 6 * MIN_MS)
    assert [(a.type, a.battery_soc) for a in alerts] == [("grid_restored", None)]


def test_outage_without_soc_carries_none():
    """A battery with no BMS sends no batterySoc; the outage carries None, not
    0, so the message leaves the figure out (svitgrid D-2294)."""
    _, alerts = evaluate({}, "hh1", "inv1", _edge(), 1_793_181_600_000)
    assert [(a.type, a.battery_soc) for a in alerts] == [("outage", None)]


def test_outage_with_zero_soc_keeps_zero():
    _, alerts = evaluate({}, "hh1", "inv1", _edge(batterySoc=0), 1_793_181_600_000)
    assert [(a.type, a.battery_soc) for a in alerts] == [("outage", 0)]


@pytest.mark.parametrize("stamp", [None, "not a date", 123])
def test_restore_event_at_falls_back_to_now(stamp):
    t0 = 1_793_181_600_000
    state, _ = evaluate({}, "hh1", "inv1", _edge(batterySoc=50), t0)
    up = {"gridPresent": True, "batterySoc": 50}
    if stamp is not None:
        up["timestamp"] = stamp
    state, _ = evaluate(state, "hh1", "inv1", up, t0 + MIN_MS)
    _, alerts = evaluate(state, "hh1", "inv1", {"gridPresent": True}, t0 + 6 * MIN_MS)
    assert alerts[0].event_at_ms == t0 + MIN_MS


def test_edge_without_confirmed_at_uses_down_since_then_now():
    t0 = 1_793_181_600_000
    # No gridDownSince yet: falls back to now.
    _, alerts = evaluate({}, "hh1", "a", _edge(batterySoc=50), t0)
    assert alerts[0].event_at_ms == t0
    # A clock already running: gridDownSince wins over now.
    state, _ = evaluate({}, "hh1", "b", {"gridPresent": False, "batterySoc": 50}, t0)
    _, alerts = evaluate(state, "hh1", "b", _edge(batterySoc=50), t0 + 2 * MIN_MS)
    assert alerts[0].event_at_ms == t0


BATTERY_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "island_battery_alert_cases.json").read_text()
)
BATTERY_KINDS = {"low_battery", "critical_battery", "battery_full"}


def _run_battery(steps, round_trip=False):
    state: dict = {}
    got = []
    for index, step in enumerate(steps):
        for inv_id, reading in step["inverters"].items():
            state, alerts = evaluate(state, "hh1", inv_id, dict(reading), step["atMs"])
            if round_trip:
                state = json.loads(json.dumps(state))
            got += [(index, a) for a in alerts if a.type in BATTERY_KINDS]
    return got


@pytest.mark.parametrize("case", BATTERY_CASES, ids=[c["name"] for c in BATTERY_CASES])
@pytest.mark.parametrize("round_trip", [False, True], ids=["live", "json"])
def test_shared_battery_cases(case, round_trip):
    got = _run_battery(case["steps"], round_trip)
    assert [(i, a.type, a.inverter_id, a.event_at_ms, a.battery_soc) for i, a in got] == [
        (e["atStep"], e["type"], e["inverterId"], _ms(e["eventAt"]), e["batterySoc"])
        for e in case["expect"]
    ]


def test_battery_alert_without_soc_fires_nothing():
    t0 = 1_793_181_600_000
    state, alerts = evaluate({}, "hh1", "inv1", {"gridPresent": True, "batterySoc": 25}, t0)
    _, alerts = evaluate(state, "hh1", "inv1", {"gridPresent": True}, t0 + MIN_MS)
    assert alerts == []


@pytest.mark.parametrize(("mains", "alerted"), [(False, ["outage"]), (True, [])])
def test_an_outage_at_an_spi_needs_its_mains_flag(mains, alerted):
    """An Anern SPI sends no grid power and no frequency (svitgrid D-3743)."""
    t0 = 1_793_181_600_000
    up = {"gridVoltage": 230, "mainsPresent": True, "batterySoc": 70}
    down = {"gridVoltage": 0, "mainsPresent": mains, "batterySoc": 70}
    steps = [{"atMs": t0, "inverters": {"inv1": up}}]
    steps += [{"atMs": t0 + n * MIN_MS, "inverters": {"inv1": down}} for n in range(1, 10)]
    assert [alert.type for _, alert in _run(steps)[1]] == alerted
