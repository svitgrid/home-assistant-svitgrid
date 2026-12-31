"""The energy of a day for an inverter without a daily counter of it (svitgrid
D-3743): an Anern EVO, an Anern SPI, an Edecoa.

The rules and cases are the cloud's, at svitgrid 62ab13e996:

- the hour: `foldHourAccumulator` and `finalizeHourAccumulator`, tests in
  packages/reading-core/src/__tests__/hour-accumulator.test.ts, and the first
  test of services/worker/src/__tests__/fold.postgres.test.ts
  (`HOURLY_ENERGY_METHOD` is `legacy_mean`);
- the day: "daily row" of services/worker/src/__tests__/readings-jobs.test.ts;
- counter or integral: services/api/src/__tests__/derive-consumption.test.ts.
"""

import json
from datetime import datetime, timedelta

import pytest

from custom_components.svitgrid import rollup
from custom_components.svitgrid.const import HOURLY_RETENTION_S, RAW_RETENTION_S
from custom_components.svitgrid.history_upload import cloud_day
from custom_components.svitgrid.reading_store import ReadingStore
from custom_components.svitgrid.telegram.summaries import summary_totals

from .test_eybond_at_spi_reader import WITHOUT_BMS

KYIV = "Europe/Kyiv"  # UTC+3 in July
INV = "evo"


@pytest.fixture
def store(tmp_path):
    return ReadingStore(None, str(tmp_path / "readings.db"))


def _row(ts, watts, **more):
    return {"inverterId": INV, "timestamp": ts, "pvPower": watts, "batterySoc": 50.0, **more}


def _add(store, start, watts, *, every_min=5, **more):
    """One reading of each of `watts`, `every_min` minutes apart from `start`."""
    at = datetime.fromisoformat(start.replace("Z", "+00:00"))
    for n, w in enumerate(watts):
        ts = (at + timedelta(minutes=n * every_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store._append_sync(_row(ts, w, **more))


def _hours(*watts, **more):
    return [{"payload": _row(ts, w, **more)} for ts, w in watts]


def _tick(store, now, tz=KYIV):
    store._rollup_sync(now, tz)
    store._prune_sync(now, RAW_RETENTION_S, HOURLY_RETENTION_S)


def _days(store, start, end, now, tz=KYIV):
    rows = store._history_range_live_sync(INV, start, end, now, tz)
    return {r["day"]: r["energy"].get("dailyPvEnergy") for r in rows}


# ── the hour ──────────────────────────────────────────────────────────────


def _hour_kwh(rows):
    return rollup.aggregate_hour(rows)["energy"].get("pvEnergyIntegrated")


def test_each_5_minutes_have_one_vote_however_many_readings_they_hold():
    """hour-accumulator.test.ts: 2 readings of 1000 W, 4 of 2000 W, 1500 W."""
    busy = [("2026-07-18T05:00:00Z", 1000.0), ("2026-07-18T05:01:00Z", 1000.0)]
    busy += [(f"2026-07-18T05:0{m}:00.500Z", 2000.0) for m in (5, 6, 7, 8)]
    assert _hour_kwh(_hours(*busy)) == pytest.approx(1.5)


def test_an_hour_with_a_gap_has_its_mean_power_for_the_whole_hour():
    """fold.postgres.test.ts: 10 minutes of 1200 W are 1200 Wh, not 200."""
    ten = [(f"2026-07-18T05:0{m}:00Z", 1200.0) for m in range(10)]
    assert _hour_kwh(_hours(*ten)) == pytest.approx(1.2)


def test_a_negative_mean_is_no_energy():
    assert _hour_kwh(_hours(("2026-07-18T05:00:00Z", -40.0))) == 0


def test_an_hour_with_a_counter_or_without_solar_power_has_none():
    assert _hour_kwh(_hours(("2026-07-18T05:00:00Z", 900.0), dailyPvEnergy=0.0)) is None
    assert _hour_kwh([{"payload": {"timestamp": "2026-07-18T05:00:00Z", "loadPower": 9}}]) is None


# ── the day ───────────────────────────────────────────────────────────────


def test_a_day_is_the_sum_of_its_hours(store):
    """readings-jobs.test.ts: two hours of 1000 Wh are 2000 Wh."""
    _add(store, "2026-07-15T08:00:00Z", [1000.0] * 24)
    _tick(store, "2026-07-16T00:10:00Z")
    assert _days(store, "2026-07-15", "2026-07-15", "2026-07-16T00:10:00Z") == {"2026-07-15": 2.0}


def test_the_counter_wins_and_is_never_changed(store):
    """readings-jobs.test.ts and derive-consumption.test.ts: 2.6 and a real 0."""
    _add(store, "2026-07-15T08:00:00Z", [5000.0] * 12, dailyPvEnergy=1.2)
    _add(store, "2026-07-15T09:00:00Z", [5000.0] * 12, dailyPvEnergy=2.6)
    _add(store, "2026-07-16T08:00:00Z", [400.0] * 12, dailyPvEnergy=0.0)
    _tick(store, "2026-07-17T00:10:00Z")
    (one, two) = store._history_range_sync(INV, "2026-07-15", "2026-07-16")
    assert (one["energy"], two["energy"]) == ({"dailyPvEnergy": 2.6}, {"dailyPvEnergy": 0.0})


def test_an_inverter_that_has_a_counter_keeps_a_day_without_it_empty(store):
    """Its number for such a day was "none", and it stays so. The days before
    the first counter are computed, also after the counter appears."""
    _add(store, "2026-07-14T08:00:00Z", [1000.0] * 12)
    _add(store, "2026-07-15T08:00:00Z", [1000.0] * 12, dailyPvEnergy=1.0)
    _add(store, "2026-07-16T08:00:00Z", [1000.0] * 12)
    _tick(store, "2026-07-17T00:10:00Z")
    _add(store, "2026-07-17T08:00:00Z", [1000.0] * 12)
    days = _days(store, "2026-07-14", "2026-07-17", "2026-07-17T10:00:00Z")
    assert days == {"2026-07-14": 1.0, "2026-07-15": 1.0, "2026-07-16": None, "2026-07-17": None}
    (today,) = store._today_summary_sync("2026-07-17", KYIV)
    assert today["energy"] == {}


def test_a_day_ends_at_local_midnight(store):
    """21:00Z is midnight in Kyiv in July."""
    _add(store, "2026-07-15T20:00:00Z", [600.0] * 12 + [900.0] * 12)
    _tick(store, "2026-07-17T00:10:00Z")
    days = _days(store, "2026-07-15", "2026-07-16", "2026-07-17T00:10:00Z")
    assert days == {"2026-07-15": 0.6, "2026-07-16": 0.9}


def test_a_day_that_the_inverter_was_away_for_adds_nothing(store):
    _add(store, "2026-07-15T08:00:00Z", [1000.0] * 12)
    _add(store, "2026-07-15T14:00:00Z", [1000.0] * 12)
    _tick(store, "2026-07-16T00:10:00Z")
    assert _days(store, "2026-07-14", "2026-07-15", "2026-07-16T00:10:00Z") == {"2026-07-15": 2.0}


def test_a_day_without_solar_power_has_no_energy(store):
    row = {"inverterId": INV, "timestamp": "2026-07-15T08:00:00Z", "loadPower": 300.0}
    store._append_sync(row)
    _tick(store, "2026-07-16T00:10:00Z")
    assert _days(store, "2026-07-15", "2026-07-15", "2026-07-16T00:10:00Z") == {"2026-07-15": None}


# ── today ─────────────────────────────────────────────────────────────────


def test_today_has_its_finished_hours_in_both_answers(store, freezer):
    """derived-daily.ts: an integral "assumes a whole hour", so the hour that
    runs is left out until it ends."""
    freezer.move_to("2026-07-15T10:20:00Z")
    _add(store, "2026-07-15T08:00:00Z", [1000.0] * 24 + [4000.0] * 4)
    now = "2026-07-15T10:20:00Z"
    assert _days(store, "2026-07-15", "2026-07-15", now) == {"2026-07-15": 2.0}
    (today,) = store._today_summary_sync("2026-07-15", KYIV)
    assert (today["energy"]["dailyPvEnergy"], today["sample_count"]) == (2.0, 28)
    assert today["peaks"]["pvPower"] == 4000.0


# ── what is stored already ────────────────────────────────────────────────


def test_days_that_were_sealed_before_get_their_energy_from_the_stored_hours(store):
    """The roll-up seals each day again from its hours, which are kept for two
    years. An older hour has only its mean power."""
    conn = store._connect_for_test()
    for hour, watts in (("08", 1000.0), ("09", 500.0)):
        conn.execute(
            "INSERT INTO readings_hourly VALUES (?,?,?,?,?,?)",
            (INV, f"2026-05-01T{hour}:00:00Z", 12, json.dumps({"pvPower": watts}), "{}", "{}"),
        )
    # Its hours are pruned, so it can't be computed any more.
    conn.execute(
        "INSERT INTO readings_daily VALUES (?,?,?,?,?,?)", (INV, "2024-01-01", 9, *["{}"] * 3)
    )
    conn.commit()
    conn.close()
    _tick(store, "2026-07-16T00:10:00Z")
    days = _days(store, "2024-01-01", "2026-05-01", "2026-07-16T00:10:00Z")
    assert days == {"2024-01-01": None, "2026-05-01": 1.5}


def test_a_day_keeps_its_energy_when_its_readings_are_pruned(store):
    """The prune cuts an hour in two, and the roll-up then folds the rest of it."""
    _add(store, "2026-07-01T10:00:00Z", [m * 100.0 for m in range(0, 60, 5)])
    want = {"2026-07-01": 2.75}
    for now in ("2026-07-02T00:40:00Z", "2026-07-15T10:40:00Z", "2026-07-15T11:40:00Z"):
        _tick(store, now)
        assert _days(store, "2026-07-01", "2026-07-01", now) == want


def test_the_rebuild_for_another_timezone_computes_it_too(store):
    # The rebuild leaves the first local day alone, so that one is a day earlier.
    _add(store, "2026-07-14T08:00:00Z", [100.0] * 12)
    _add(store, "2026-07-15T18:00:00Z", [600.0] * 36 + [900.0] * 12)
    _tick(store, "2026-07-17T00:10:00Z", None)
    store._rebuild_daily_local_sync(KYIV, "2026-07-17T00:10:00Z")
    days = _days(store, "2026-07-15", "2026-07-16", "2026-07-17T00:10:00Z")
    assert days == {"2026-07-15": pytest.approx(1.8), "2026-07-16": 0.9}


# ── who reads a day ───────────────────────────────────────────────────────


def _sealed(store):
    _add(store, "2026-07-15T08:00:00Z", [1000.0] * 24)
    _tick(store, "2026-07-16T00:10:00Z")
    return store._history_range_sync(INV, "2026-07-15", "2026-07-15")


def test_the_upload_sends_no_computed_energy_as_a_counter(store):
    """The cloud computes it from the hours that go up with it."""
    (day,) = _sealed(store)
    assert cloud_day(day["day"], day) is None


def test_the_telegram_report_counts_it_but_is_not_sent_for_it_alone(store):
    """It would say that the house used 0 kWh."""
    rows = _sealed(store)
    assert summary_totals([rows]) is None
    counted = {"energy": {"dailyPvEnergy": 3.0, "dailyLoadEnergy": 4.0}, "peaks": {"pvPower": 9}}
    assert summary_totals([rows, [counted]]) == {"pv": 5.0, "load": 4.0, "import": 0, "export": 0}


# ── load, grid and battery ────────────────────────────────────────────────

IMPORT, EXPORT = "dailyGridImportEnergy", "dailyGridExportEnergy"
CHARGE, DISCHARGE = "dailyBatteryChargeEnergy", "dailyBatteryDischargeEnergy"
LOAD, SOLAR = "dailyLoadEnergy", "dailyPvEnergy"


def _day_energy(store, *hours, **more):
    """The sealed energy of a day whose hours from 08:00Z have these readings."""
    for n, readings in enumerate(hours):
        for m, fields in enumerate(readings):
            ts = f"2026-07-15T{8 + n:02d}:{m * 5:02d}:00Z"
            store._append_sync({"inverterId": INV, "timestamp": ts, **fields, **more})
    _tick(store, "2026-07-16T00:10:00Z")
    (day,) = store._history_range_sync(INV, "2026-07-15", "2026-07-15")
    return {k: v for k, v in day["energy"].items() if k.startswith("daily")}


def test_the_hour_has_the_clouds_signs():
    """hour-accumulator.test.ts, "exact HourlyAggregate shape": B1 and B2. The
    battery's -150 and 200 W are 25 W of charge. Such an hour has only its net,
    and the other side is 0."""
    b1 = {"pvPower": 500, "gridPower": -100, "loadPower": 1000, "batteryPower": -150}
    b2 = {"pvPower": 800, "gridPower": 300, "loadPower": 1200, "batteryPower": 200}
    rows = [
        {"payload": {"timestamp": "2026-07-18T05:00:00Z", **b1}},
        {"payload": {"timestamp": "2026-07-18T05:05:00Z", **b2}},
    ]
    assert rollup.aggregate_hour(rows)["energy"] == pytest.approx(
        {
            "pvEnergyIntegrated": 0.65,
            "loadEnergyIntegrated": 1.1,
            "batteryChargeEnergyIntegrated": 0.025,
            "batteryDischargeEnergyIntegrated": 0,
        }
    )


def test_a_day_adds_charge_and_discharge_apart(store):
    out = [{"batteryPower": -600, "loadPower": 1200}] * 12
    into = [{"batteryPower": 600, "loadPower": 1500}] * 12
    assert _day_energy(store, out, into, into) == pytest.approx(
        {CHARGE: 1.2, DISCHARGE: 0.6, LOAD: 4.2}
    )


def test_the_days_of_an_evo(store):
    """It measures its load and its battery, and no grid power."""
    reading = {"pvPower": 2000.0, "loadPower": 500.0, "batteryPower": 1400.0}
    assert _day_energy(store, [reading] * 12, [reading] * 12) == {
        SOLAR: 4.0,
        LOAD: 1.0,
        CHARGE: 2.8,
        DISCHARGE: 0.0,
    }


@pytest.mark.parametrize("counter", [SOLAR, IMPORT, EXPORT, LOAD, CHARGE, DISCHARGE])
def test_a_counter_decides_for_its_own_energy_only(store, counter):
    power = {"pvPower": 1000.0, "gridPower": 1000.0, "loadPower": 1000.0, "batteryPower": 1000.0}
    computed = {SOLAR: 1.0, LOAD: 1.0, CHARGE: 1.0, DISCHARGE: 0.0}
    energy = _day_energy(store, [power] * 12, **{counter: 7.25})
    assert energy == computed | {counter: 7.25}
    # The next day has power and no counter: what the counter covered stays empty.
    _add(store, "2026-07-16T08:00:00Z", [1000.0] * 12, **power)
    _tick(store, "2026-07-17T00:10:00Z")
    (day,) = store._history_range_sync(INV, "2026-07-16", "2026-07-16")
    named = {k: v for k, v in day["energy"].items() if k.startswith("daily")}
    assert named == {k: v for k, v in computed.items() if k != counter}


def test_the_upload_sends_only_the_real_counters(store):
    _add(store, "2026-07-15T08:00:00Z", [1000.0] * 12, dailyPvEnergy=1.5, loadPower=300.0)
    _tick(store, "2026-07-16T00:10:00Z")
    (day,) = store._history_range_sync(INV, "2026-07-15", "2026-07-15")
    assert day["energy"][LOAD] == 0.3
    sent = cloud_day(day["day"], day)
    assert {k: v for k, v in sent.items() if "nergy" in k} == {"dailyPvEnergy": 1.5}


# ── what nobody measured ──────────────────────────────────────────────────


def test_the_days_of_an_spi(store):
    """It measures no grid power and no load. Without a BMS it measures no
    battery power either, and its row says so."""
    assert WITHOUT_BMS["batteryPowerMeasured"] is False
    without, with_bms = WITHOUT_BMS | {"pvPower": 730.0}, {"pvPower": 730.0, "batteryPower": -270.0}
    assert _day_energy(store, [without] * 12) == {SOLAR: 0.73}
    for m in range(12):
        ts = f"2026-07-16T08:{m * 5:02d}:00Z"
        store._append_sync({"inverterId": INV, "timestamp": ts, **with_bms})
    want = {SOLAR: 0.73, CHARGE: 0.0, DISCHARGE: 0.27}
    today = store._history_range_live_sync(
        INV, "2026-07-16", "2026-07-16", "2026-07-16T10:00:00Z", KYIV
    )
    _tick(store, "2026-07-17T00:10:00Z")
    for (day,) in (today, store._history_range_sync(INV, "2026-07-16", "2026-07-16")):
        assert {k: v for k, v in day["energy"].items() if k.startswith("daily")} == want


@pytest.mark.parametrize("watts", [20000.0, -20000.0])
def test_grid_energy_comes_from_counters_only(store, watts):
    """The `gridPower` of a string inverter can be its own output
    (presets/solis-30k-5g-solarman-v1.yaml), and a settlement takes the grid
    energy of a day. The cloud's settlement takes counters only too."""
    assert _day_energy(store, [{"gridPower": watts, "pvPower": 20000.0}] * 12) == {SOLAR: 20.0}


def test_no_energy_comes_from_the_others(store):
    """Solar, load and battery would give the grid of an EVO. The cloud does not
    compute it, and so the import stays absent."""
    reading = {"pvPower": 0.0, "loadPower": 900.0, "batteryPower": 300.0, "gridVoltage": 231.0}
    assert not {IMPORT, EXPORT} & set(_day_energy(store, [reading] * 12))


def test_an_hour_that_lost_a_value_adds_nothing_to_it(store):
    """fold.postgres.test.ts: "leaves a field out of a bucket whose own readings
    lack it". Two hours of battery power and one without are two hours."""
    battery, lost = {"batteryPower": 500.0, "pvPower": 1.0}, {"pvPower": 1.0}
    energy = _day_energy(store, [battery] * 12, [lost] * 12, [battery] * 12)
    assert energy[CHARGE] == 1.0


# ── the days when the clock changes ───────────────────────────────────────


@pytest.mark.parametrize(
    ("day", "start", "hours"),
    [("2026-10-25", "2026-10-24T21:00:00Z", 25), ("2026-03-29", "2026-03-28T22:00:00Z", 23)],
    ids=["25 hours", "23 hours"],
)
def test_a_day_when_the_clock_changes_has_all_its_hours(store, day, start, hours):
    """In Kyiv, 2026-10-25 has the hour of 03:00 twice and 2026-03-29 has none.
    The day has each of its hours once, and none of its neighbours' hours."""
    around = datetime.fromisoformat(start) - timedelta(hours=1)
    reading = {"loadPower": 500.0, "batteryPower": -200.0}
    _add(store, around.isoformat(), [9000.0] * 12, loadPower=9000.0)
    _add(store, start, [1000.0] * 12 * hours, **reading)
    after = datetime.fromisoformat(start) + timedelta(hours=hours)
    _add(store, after.isoformat(), [9000.0] * 12, loadPower=9000.0)
    want = {SOLAR: 1.0 * hours, LOAD: 0.5 * hours, CHARGE: 0.0, DISCHARGE: 0.2 * hours}

    def energy(row):
        return {k: v for k, v in row["energy"].items() if k.startswith("daily")}

    # While it is today, and an hour after its end, when it is sealed.
    last = (after - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (today,) = store._history_range_live_sync(INV, day, day, last, KYIV)
    assert energy(today) == pytest.approx({k: v / hours * (hours - 1) for k, v in want.items()})
    _tick(store, (after + timedelta(hours=1, minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    (sealed,) = store._history_range_sync(INV, day, day)
    assert energy(sealed) == pytest.approx(want)
