"""Daily and weekly island Telegram reports (svitgrid D-2152)."""

from datetime import UTC, datetime

import pytest

from custom_components.svitgrid import rollup
from custom_components.svitgrid.telegram import copy, prefs
from custom_components.svitgrid.telegram.summaries import due_summaries, summary_totals

KYIV = "Europe/Kyiv"
ON = prefs.merged({"dailyReport": True, "weeklyReport": True, "dailyReportTime": "09:00"})


def _due(now, stamps=None, p=ON):
    return [
        (d.kind, d.period, d.from_day, d.to_day) for d in due_summaries(p, stamps or {}, now, KYIV)
    ]


def test_daily_waits_for_the_report_time_on_the_stations_clock():
    # Wednesday 2026-10-28: 06:59 UTC is 08:59 in Kyiv, 07:00 UTC is 09:00.
    assert _due(datetime(2026, 10, 28, 6, 59, tzinfo=UTC)) == [
        ("weekly_summary", "2026-10-19", "2026-10-19", "2026-10-25")
    ]
    assert _due(datetime(2026, 10, 28, 7, 0, tzinfo=UTC))[0] == (
        "daily_summary",
        "2026-10-27",
        "2026-10-27",
        "2026-10-27",
    )


def test_a_sent_period_is_not_due_again():
    now = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
    assert _due(now, {"daily": "2026-10-27", "weekly": "2026-10-19"}) == []


def test_weekly_waits_for_monday_08_00():
    # Monday 2026-10-26: 05:59 UTC is 07:59 in Kyiv.
    monday_early = datetime(2026, 10, 26, 5, 59, tzinfo=UTC)
    assert [k for k, *_ in _due(monday_early, {"daily": "2026-10-25"})] == []
    monday = datetime(2026, 10, 26, 6, 0, tzinfo=UTC)
    assert _due(monday, {"daily": "2026-10-25"}) == [
        ("weekly_summary", "2026-10-19", "2026-10-19", "2026-10-25")
    ]


def test_reports_off_are_never_due():
    off = prefs.merged({})
    assert _due(datetime(2026, 10, 28, 12, 0, tzinfo=UTC), p=off) == []


def _row(pv=None, load=None, imp=None, exp=None, peak_pv=None):
    energy = {
        k: v
        for k, v in (
            ("dailyPvEnergy", pv),
            ("dailyLoadEnergy", load),
            ("dailyGridImportEnergy", imp),
            ("dailyGridExportEnergy", exp),
        )
        if v is not None
    }
    peaks = {} if peak_pv is None else {"pvPower": peak_pv}
    return {"energy": energy, "peaks": peaks}


def test_totals_sum_every_inverter_and_day():
    totals = summary_totals(
        [
            [_row(10.0, 8.0, 1.0, 2.0, 3000), _row(5.0, 4.0, 0.5, 1.0, 2000)],
            [_row(2.5, 1.0, 0.0, 0.0, 900)],
        ]
    )
    assert totals == {"pv": 17.5, "load": 13.0, "import": 1.5, "export": 3.0}


def test_a_pv_counter_with_no_pv_power_counts_zero():
    """The cloud's phantom-PV gate: a day whose PV peak is 0 produced nothing."""
    assert summary_totals([[_row(4.0, 3.0, peak_pv=0)]])["pv"] == 0


def test_no_energy_at_all_is_no_report_never_a_zero():
    assert summary_totals([]) is None
    assert summary_totals([[{"energy": {}, "peaks": {}}]]) is None


def _computed(**energy):
    """A day of an inverter without counters, as `rollup.merge_day` writes it."""
    marks = {rollup.INTEGRALS[c].name: v for c, v in energy.items()}
    return {"energy": energy | marks, "peaks": {"pvPower": 2000}}


EVO = _computed(
    dailyPvEnergy=4.0,
    dailyLoadEnergy=3.0,
    dailyBatteryChargeEnergy=1.5,
    dailyBatteryDischargeEnergy=0.5,
)
SPI = _computed(dailyPvEnergy=6.0, dailyBatteryChargeEnergy=2.0, dailyBatteryDischargeEnergy=1.0)


def test_the_daily_report_of_an_evo_goes_out():
    """It says the solar energy and the load, and an EVO measures both. The
    cloud's daily report takes the same computed load (`dailySummaryEnergy`)."""
    totals = summary_totals([[EVO]])
    assert (totals["pv"], totals["load"]) == (4.0, 3.0)
    assert copy.render_summary("daily_summary", "en", totals).endswith(
        "Yesterday: 4.0 kWh generated, 3.0 kWh consumed"
    )


def test_the_weekly_report_of_an_evo_is_not_sent():
    """It would say 0 kWh imported and exported, which an EVO does not measure."""
    assert summary_totals([[EVO, EVO]], weekly=True) is None
    counters = {"dailyGridImportEnergy": 1.0, "dailyGridExportEnergy": 2.0}
    measured = {"energy": EVO["energy"] | counters, "peaks": EVO["peaks"]}
    assert summary_totals([[measured]], weekly=True) == {
        "pv": 4.0,
        "load": 3.0,
        "import": 1.0,
        "export": 2.0,
    }


@pytest.mark.parametrize("weekly", [False, True])
def test_no_report_of_an_spi_claims_a_load(weekly):
    assert summary_totals([[SPI]], weekly=weekly) is None
    # Beside an EVO the load would be that of a part of the house.
    assert summary_totals([[EVO], [SPI]], weekly=weekly) is None


@pytest.mark.parametrize("weekly", [False, True])
def test_a_station_with_a_counter_has_its_report_as_before(weekly):
    totals = summary_totals([[_row(10.0, 8.0, 1.0, 2.0, 3000)], [SPI], [EVO]], weekly=weekly)
    assert totals == {"pv": 20.0, "load": 11.0, "import": 1.0, "export": 2.0}


def test_summary_copy():
    totals = {"pv": 12.34, "load": 10.0, "import": 1.0, "export": 3.0}
    assert copy.render_summary("daily_summary", "uk", totals) == (
        "<b>Щоденний звіт</b>\nЗа вчора: 12.3 кВт·год згенеровано, 10.0 кВт·год спожито"
    )
    weekly = copy.render_summary("weekly_summary", "en", totals)
    assert weekly.startswith("<b>Weekly Energy Summary</b>\nThis week: 12.3 kWh generated")
    assert weekly.endswith("Self-consumption: 76%")
