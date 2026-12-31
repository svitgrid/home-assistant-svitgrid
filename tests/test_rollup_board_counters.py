"""The grid counters of an inverter that a Svitgrid board reads (svitgrid D-3743).

The board's readings go through `edge_reading_pipeline`, which stores them as
`dailyImportEnergy` and `dailyExportEnergy`, the cloud's names. The add-on's own
readings have `dailyGridImportEnergy` and `dailyGridExportEnergy`."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.svitgrid import rollup
from custom_components.svitgrid.const import HOURLY_RETENTION_S, RAW_RETENTION_S
from custom_components.svitgrid.edge_reading_pipeline import process
from custom_components.svitgrid.reading_store import ReadingStore

KYIV = "Europe/Kyiv"
IMPORT, EXPORT = "dailyGridImportEnergy", "dailyGridExportEnergy"
_CASES = Path(__file__).parent / "fixtures" / "island_pipeline_cases.jsonl"
DEYE = json.loads(_CASES.read_text().splitlines()[0])


@pytest.fixture
def store(tmp_path):
    return ReadingStore(None, str(tmp_path / "readings.db"))


def _iso(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _board_row(at, watts, imported, exported, prev=None):
    """The Deye of the shared fixture, as its board sends it, after the pipeline.
    `watts` is its grid power: a counter goes up only while the grid flows that way."""
    dropped = ("dailyImportEnergy", "dailyExportEnergy", "source", "phaseGridPowers")
    sent = {k: v for k, v in DEYE["payload"].items() if k not in dropped}
    sent |= {"timestamp": _iso(at), "gridPower": watts, IMPORT: imported, EXPORT: exported}
    result = process(sent, DEYE["inverter"], prev, now=at + timedelta(seconds=5))
    assert result.store_data is not None, result.rejected
    return result.store_data


def _tick(store, now):
    store._rollup_sync(now, KYIV)
    store._prune_sync(now, RAW_RETENTION_S, HOURLY_RETENTION_S)


def test_the_counters_of_a_deye_on_a_board_reach_every_answer(store):
    row = None
    for hour, watts, imported, exported in ((8, 900, 5.0, 0.0), (9, -900, 5.0, 2.0)):
        at = datetime(2026, 10, 7, hour, 30, tzinfo=UTC)
        row = _board_row(at, watts, imported, exported, row)
        assert IMPORT not in row
        store._append_sync(row)
    want = {IMPORT: 5.0, EXPORT: 2.0}

    def grid(row):
        return {k: row["energy"].get(k) for k in want}

    (today,) = store._history_range_live_sync(
        "inv-1", "2026-10-07", "2026-10-07", "2026-10-07T10:10:00Z", KYIV
    )
    (summary,) = store._today_summary_sync("2026-10-07", KYIV)
    _tick(store, "2026-10-08T00:10:00Z")
    (sealed,) = store._history_range_sync("inv-1", "2026-10-07", "2026-10-07")
    assert [grid(r) for r in (today, summary, sealed)] == [want] * 3
    # An hourly settlement takes the counters of the hours.
    hours = store._month_hourly_range_live_sync("inv-1", "2026-10", "2026-10-08T00:10:00Z", KYIV)
    assert [grid(h) for h in hours] == [{IMPORT: 5.0, EXPORT: 0.0}, want]


@pytest.mark.parametrize("order", [1, -1])
def test_the_name_of_the_add_on_wins_in_a_row_with_both(order):
    row = {IMPORT: 2.0, "dailyImportEnergy": 9.0, EXPORT: 0.0, "dailyExportEnergy": 4.0}
    energy = rollup.aggregate([{"payload": dict(list(row.items())[::order])}])["energy"]
    assert energy == {IMPORT: 2.0, EXPORT: 0.0}


def test_a_row_without_either_name_has_no_grid_energy():
    assert rollup.aggregate([{"payload": {"gridPower": 500.0}}])["energy"] == {}


@pytest.mark.parametrize(
    ("day", "start", "hours"),
    [("2026-10-25", "2026-10-24T21:00:00Z", 25), ("2026-03-29", "2026-03-28T22:00:00Z", 23)],
    ids=["25 hours", "23 hours"],
)
def test_a_day_when_the_clock_changes_keeps_its_own_counters(store, day, start, hours):
    """The counters start again at local midnight. The day has its own last
    values, not those of the day before or after."""
    start = datetime.fromisoformat(start)
    row = None
    for n in range(-1, hours + 1):
        # 40.0 and 30.0 are the day before, 1.0 and 0.5 the day after.
        imported, exported = (40.0, 30.0) if n < 0 else (0.2 * (n + 1), 0.1 * (n + 1))
        if n == hours:
            imported, exported = 1.0, 0.5
        for minute, watts in ((10, 900), (40, -900)):
            at = start + timedelta(hours=n, minutes=minute)
            row = _board_row(at, watts, imported, exported, row)
            store._append_sync(row)
    _tick(store, _iso(start + timedelta(hours=hours + 1, minutes=5)))
    (sealed,) = store._history_range_sync("inv-1", day, day)
    got = {k: sealed["energy"].get(k) for k in (IMPORT, EXPORT)}
    assert got == pytest.approx({IMPORT: 0.2 * hours, EXPORT: 0.1 * hours})
