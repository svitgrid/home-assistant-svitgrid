"""Daily counters of an inverter whose clock is not the station's (svitgrid D-3743).

The counters start again at the inverter's own midnight. Between the two
midnights a reading has the total of the other day."""

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.svitgrid import rollup
from custom_components.svitgrid.const import HOURLY_RETENTION_S, RAW_RETENTION_S
from custom_components.svitgrid.hourly_energy import per_hour_deltas, to_local_hour_rows
from custom_components.svitgrid.reading_store import ReadingStore, _connect

KYIV = "Europe/Kyiv"
IMPORT = "dailyGridImportEnergy"
MIDNIGHT = datetime(2026, 10, 6, 21, tzinfo=UTC)  # of 7 October in Kyiv
D1, D2, D3 = "2026-10-07", "2026-10-08", "2026-10-09"
A_DAY = 1440


@pytest.fixture
def store(tmp_path):
    return ReadingStore(None, str(tmp_path / "readings.db"))


def _iso(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _put(store, readings, start=MIDNIGHT):
    """`readings`: minutes from `start`, and the counter then. In one commit."""
    rows = []
    for minute, kwh in readings:
        ts = _iso(start + timedelta(minutes=minute))
        payload = {"inverterId": "i", "timestamp": ts, "batterySoc": 50.0, IMPORT: kwh}
        rows.append(("i", ts, json.dumps(payload)))
    with closing(_connect(store._db_path)) as conn, conn:
        conn.executemany(
            "INSERT OR REPLACE INTO readings_raw (inverter_id, ts, payload) VALUES (?, ?, ?)", rows
        )


def _fill(store, slow=0, days=3, step=5, rates=(0.5, 1.0, 0.2), bad=None, reboot=None):
    """`days` days. In day n the grid gives `rates[n]` kW all the time."""
    bad, rows = bad or {}, []
    for minute in range(2, days * A_DAY, step):
        own = minute - slow
        if own < 0:  # the add-on is not installed yet
            continue
        day = own // A_DAY
        since = own % A_DAY
        if reboot is not None and day == 0 and since >= reboot:
            since -= reboot
        kwh = round(rates[day % len(rates)] * since / 60, 2)
        rows.append((minute, bad.get(minute, kwh)))
    _put(store, rows)


def _roll(store, minute=3 * A_DAY + 5, start=MIDNIGHT):
    now = _iso(start + timedelta(minutes=minute))
    store._rollup_sync(now, KYIV)
    store._prune_sync(now, RAW_RETENTION_S, HOURLY_RETENTION_S)
    return now


def _days(store):
    rows = store._history_range_sync("i", "2026-01-01", "2026-12-31")
    return {r["day"]: r["energy"].get(IMPORT) for r in rows}


def _settled(store, now, month="2026-10"):
    """What the hourly settlement takes, by day."""
    rows = store._month_hourly_range_live_sync("i", month, now, KYIV)
    out: dict[str, float] = {}
    for row in per_hour_deltas(to_local_hour_rows(rows, KYIV)):
        out[row["local_date"]] = out.get(row["local_date"], 0) + row["importKwh"]
    return out


def _check(store, now, want, near=0.1):
    """The hourly settlement and the days agree, and both are `want`."""
    settled = _settled(store, now)
    assert _days(store) == pytest.approx(want, abs=near)
    assert {d: settled[d] for d in want} == pytest.approx(want, abs=near)


@pytest.mark.parametrize("step", [1, 5, 15])
@pytest.mark.parametrize("slow", [2, 7, 60, 65, 180])
def test_a_slow_clock_brings_no_total_of_yesterday(store, slow, step):
    _fill(store, slow, step=step)
    # From local midnight to its own, the inverter still counts for yesterday.
    own = (A_DAY - slow) / 60
    want = {D1: own * 0.5, D2: own * 1.0, D3: own * 0.2}
    _check(store, _roll(store), want, near=0.3)


@pytest.mark.parametrize("step", [1, 5, 15])
@pytest.mark.parametrize("fast", [7, 60, 65, 180])
def test_a_fast_clock_keeps_its_numbers(store, fast, step):
    _fill(store, -fast, step=step)
    now = _roll(store)
    settled = _settled(store, now)
    # A day is the inverter's own. No hour loses what came before the drop.
    assert _days(store)[D2] == pytest.approx(24.0, abs=0.3)
    # As ever, the hours count the minutes after the inverter's midnight with
    # both days: `per_hour_deltas` begins each local day at 0.
    ahead = fast / 60
    assert settled[D2] == pytest.approx(24.0 + ahead * 0.2, abs=0.6)


@pytest.mark.parametrize("step", [1, 5, 60])
def test_a_right_clock_keeps_its_numbers(store, step):
    _fill(store, step=step)
    now = _roll(store)
    rows = store._month_hourly_range_live_sync("i", "2026-10", now, KYIV)
    for n, row in enumerate(rows[:72]):
        last = max(m for m in range(2, 3 * A_DAY, step) if m // 60 == n)
        want = round((0.5, 1.0, 0.2)[last // A_DAY] * (last % A_DAY) / 60, 2)
        assert row["energy"][IMPORT] == want
    _check(store, now, {D1: 12.0, D2: 24.0, D3: 4.8}, near=1.1 if step == 60 else 0.1)


def test_a_reset_in_the_middle_of_the_day(store):
    """The hours have both parts. The day keeps the highest value, as before."""
    _fill(store, reboot=870)  # at 14:30, with 7.25 kWh
    now = _roll(store)
    assert _days(store)[D1] == pytest.approx(7.25, abs=0.1)
    # The part after the reset, in the hour of the reset, counts with the next hour.
    assert _settled(store, now)[D1] == pytest.approx(12.0, abs=0.2)
    assert _days(store)[D2] == pytest.approx(24.0, abs=0.1)


@pytest.mark.parametrize("slow", [0, 7, 65, -7])
@pytest.mark.parametrize("at", [2, 7, 62, 722, 1432, 1437])
def test_one_low_sample_does_not_cut_the_day(store, at, slow):
    def figures(name, bad):
        one = ReadingStore(None, store._db_path + name)
        _fill(one, slow, bad=bad)
        now = _roll(one)
        return _days(one)[D2], _settled(one, now)[D2]

    good = figures("good", {})
    assert figures("bad", {A_DAY + at: 0.0}) == pytest.approx(good, abs=0.2)


@pytest.mark.parametrize("slow", [60, 180])
def test_a_drop_exactly_on_the_hour(store, slow):
    _fill(store, slow, step=1)
    _put(store, [(A_DAY + slow, 0.0)])
    rows = store._month_hourly_range_live_sync("i", "2026-10", _roll(store), KYIV)
    midnight = _iso(MIDNIGHT + timedelta(days=1))
    first = [r for r in rows if r["hour_start"] >= midnight][: slow // 60 + 1]
    assert [IMPORT in r["energy"] for r in first] == [False] * (slow // 60) + [True]
    assert first[-1]["energy"][IMPORT] < 1.1


@pytest.mark.parametrize("slow", [0, 30, 90])
def test_one_reading_an_hour(store, slow):
    _fill(store, slow, step=60)
    own = (A_DAY - slow) / 60
    _check(store, _roll(store), {D1: own * 0.5, D2: own, D3: own * 0.2}, near=1.1)


@pytest.mark.parametrize(
    ("day", "start", "hours"),
    [("2026-10-25", "2026-10-24T21:00:00Z", 25), ("2026-03-29", "2026-03-28T22:00:00Z", 23)],
    ids=["25 hours", "23 hours"],
)
@pytest.mark.parametrize("slow", [0, 7, -7])
def test_the_days_when_the_clock_changes(store, day, start, hours, slow):
    start = datetime.fromisoformat(start)
    length = hours * 60
    rows = []
    for minute in range(-A_DAY + 2, length + A_DAY, 5):
        own = minute - slow
        since = own + A_DAY if own < 0 else own if own < length else own - length
        rows.append((minute, round(since / 60, 2)))
    _put(store, rows, start)
    now = _roll(store, length + A_DAY + 5, start)
    want = pytest.approx(hours - max(slow, 0) / 60, abs=0.1)
    assert _days(store)[day] == want
    # The hour that comes twice is one local hour, with the later value.
    assert _settled(store, now, day[:7])[day] == want


@pytest.mark.parametrize(("until", "want"), [(180, 4.2), (420, 12.0)])
def test_a_counter_that_waits_for_the_sun(store, until, want):
    """Some inverters sleep at night with the total of the day before. As in the
    cloud, a drop later than 4 hours after midnight is not taken as a new day."""
    rows = [(m, 12.0 if m > 1080 else round(m / 90, 2)) for m in range(2, A_DAY, 5)]
    for since in range(2, A_DAY, 5):
        rows.append((A_DAY + since, 12.0 if since < until else round((since - until) / 300, 2)))
    _put(store, rows)
    _roll(store, 2 * A_DAY + 5)
    assert _days(store) == pytest.approx({D1: 12.0, D2: want}, abs=0.1)


def test_a_counter_that_starts_again_at_night_by_a_restart_stays(store):
    """The clock is right: the day began at 0, and nothing is yesterday's."""
    rows = []
    for minute in range(2, 2 * A_DAY, 5):
        since = minute % A_DAY
        restarted = minute > A_DAY and since >= 120
        rows.append((minute, round((since - 120 if restarted else since) / 60, 2)))
    _put(store, rows)
    now = _roll(store, 2 * A_DAY + 5)
    assert _settled(store, now)[D2] == pytest.approx(24.0, abs=0.2)


def test_a_day_that_follows_one_without_import_stays(store):
    rows = []
    for minute in range(2, 2 * A_DAY, 5):
        since = minute - A_DAY
        rows.append((minute, 0.0 if since < 0 else round((since if since < 120 else 0) / 30, 2)))
    _put(store, rows)
    assert _days_after(store) == pytest.approx({D1: 0.0, D2: 3.9}, abs=0.1)


def _days_after(store):
    _roll(store, 2 * A_DAY + 5)
    return _days(store)


def test_every_answer_of_the_running_day_agrees(store):
    _fill(store, 7, days=2)
    minute = A_DAY + 60
    now = _iso(MIDNIGHT + timedelta(minutes=minute))
    conn_rows = store._history_range_live_sync("i", D2, D2, now, KYIV)
    # The rows after `now` are of the same day, so the whole day is here.
    whole = pytest.approx(23.8, abs=0.1)
    assert conn_rows[0]["energy"][IMPORT] == whole
    assert store._today_summary_sync(D2, KYIV)[0]["energy"][IMPORT] == whole
    for rows in (
        store._hourly_range_live_sync("i", D2, KYIV),
        store._five_min_range_live_sync("i", D2, KYIV),
    ):
        values = [r["energy"][IMPORT] for r in rows if IMPORT in r["energy"]]
        assert values[0] < 1 and values == sorted(values)
        assert values[-1] == whole


@pytest.mark.parametrize("slow", [7, 65, -7, -65])
def test_the_prune_changes_no_day(store, slow):
    """14 days later the raw rows go, hour by hour, and the days stay."""
    _fill(store, slow, days=4)
    _roll(store, 4 * A_DAY + 5)
    before = _days(store)
    for hour in range(4 * 24 + 2):
        _roll(store, 14 * A_DAY + 60 * hour + 5)
        assert _days(store) == before


def _with_a_restart(store):
    """The clock is right. The inverter starts again at 02:00 of the second day,
    when it has counted more than the whole day before."""
    rows = [(m, round(m / 120, 2)) for m in range(2, A_DAY, 5)]
    for since in range(2, 2 * A_DAY, 5):
        kwh = since * 8 / 60 if since < 120 else (since % A_DAY - 120) * 0.36 / 60
        rows.append((A_DAY + since, round(max(kwh, 0), 2)))
    _put(store, rows)


def _as_0_42_0(monkeypatch):
    """The roll-up of a version without the rule."""
    monkeypatch.setattr(rollup, "drop_totals_of_yesterday", lambda *_: None)


def _figures(store, now):
    rows = store._month_hourly_range_live_sync("i", "2026-10", now, KYIV)
    hours = {r["hour_start"]: r["energy"].get(IMPORT) for r in rows}
    return _days(store), _settled(store, now), hours


def _prune_by_the_hour(store):
    """From 14 days after the first reading until no raw row is left."""
    for hour in range(3 * 24 + 2):
        yield _roll(store, 14 * A_DAY + 60 * hour + 5)


def test_a_restart_at_night_is_the_same_day_after_the_prune(store):
    _with_a_restart(store)
    before = _figures(store, _roll(store))
    assert before[0][D2] == pytest.approx(15.6, abs=0.1)
    assert before[1][D2] == pytest.approx(23.5, abs=0.2)
    for now in _prune_by_the_hour(store):
        assert _figures(store, now) == before


@pytest.mark.parametrize("slow", [7, 65, 180, -7])
def test_no_hour_changes_with_the_prune(store, slow):
    """A slow clock keeps its corrected hours too, and not only the days."""
    _fill(store, slow)
    before = _figures(store, _roll(store))
    for now in _prune_by_the_hour(store):
        assert _figures(store, now) == before


@pytest.mark.parametrize("cut", [30, 90, 150])
def test_an_update_while_the_oldest_day_is_already_cut(store, monkeypatch, cut):
    """That day has the numbers of the old version, and keeps them."""
    _with_a_restart(store)
    with monkeypatch.context() as old:
        _as_0_42_0(old)
        _roll(store)
        before = _figures(store, _roll(store, 15 * A_DAY + cut))
    for now in _prune_by_the_hour(store):
        assert _figures(store, now) == before


@pytest.mark.parametrize(("cut", "corrected"), [(-60, True), (3, False), (30, False)])
def test_an_update_corrects_only_a_whole_day(store, monkeypatch, cut, corrected):
    _fill(store, 7)
    with monkeypatch.context() as old:
        _as_0_42_0(old)
        _roll(store)
        _roll(store, 15 * A_DAY + cut)
    now = _roll(store, 15 * A_DAY + cut + 5)
    days, settled, _hours = _figures(store, now)
    # Day 2 is the oldest one, and only its first readings may be gone.
    assert settled[D2] == pytest.approx(23.9 if corrected else 35.8, abs=0.2)
    assert days[D3] == pytest.approx(4.8, abs=0.1)
    for now in _prune_by_the_hour(store):
        assert _figures(store, now)[:2] == (days, settled)


@pytest.mark.parametrize("cut", [4, 30, 90])
def test_a_second_roll_up_of_a_cut_day_changes_nothing(store, cut):
    """Home Assistant starts again, and the prune has taken nothing meanwhile."""
    _with_a_restart(store)
    before = _figures(store, _roll(store))
    for _ in range(3):
        assert _figures(store, _roll(store, 15 * A_DAY + cut)) == before


def test_the_hours_of_a_cut_day_agree_with_the_day(store):
    _with_a_restart(store)
    _roll(store)
    now = _roll(store, 15 * A_DAY + 50)
    stored = _figures(store, now)[2]
    live = {
        r["hour"]: r["energy"].get(IMPORT) for r in store._hourly_range_live_sync("i", D2, KYIV)
    }
    assert live == {hour: stored[hour] for hour in live}


def test_a_cut_day_in_a_zone_with_a_half_hour(store):
    """Its midnight is in the middle of a stored hour."""
    zone, start = "Asia/Kolkata", MIDNIGHT + timedelta(hours=-2.5)
    rows = []
    for m in range(2, 3 * A_DAY, 5):
        since = m - A_DAY
        kwh = m / 120 if since < 0 else since * 8 / 60 if since < 120 else (since % A_DAY) / 200
        rows.append((m, round(kwh, 2)))
    _put(store, rows, start)

    def roll(minute):
        now = _iso(start + timedelta(minutes=minute))
        store._rollup_sync(now, zone)
        store._prune_sync(now, RAW_RETENTION_S, HOURLY_RETENTION_S)
        return _days(store)

    before = roll(3 * A_DAY + 65)
    for hour in range(3 * 24 + 2):
        assert roll(14 * A_DAY + 60 * hour + 5) == before
