"""The write planner of the Anern EVO settings (svitgrid D-3743).

The cases of `anern_held_values.json` are the ones that the phone and the ED
board are held to.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at import pi30_settings as anern
from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming

BINARY, AT = CollectorFraming.BINARY, CollectorFraming.AT
VECTORS = json.loads((Path(__file__).parent / "fixtures/anern_held_values.json").read_text())
UNITS = {u["name"]: u for u in VECTORS["units"]}

QPIRI_6200 = (
    "230.0 27.0 230.0 50.0 27.0 6200 6200 48.0 46.0 44.0 56.4 "
    "54.0 2 30 060 0 1 1 1 01 0 0 54.0 0 1 46.0 10 44.0"
)
QPIRI_4200 = (
    "230.0 27.0 230.0 50.0 27.0 4200 4200 24.0 23.0 20.0 28.2 "
    "27.0 2 30 060 0 1 1 1 01 0 0 27.0 0 1 23.0 10 22.0"
)
QFLAG = "EakuvxyzDbj"
RATINGS = {"anern_evo_4200": QPIRI_4200, "anern_evo_6200": QPIRI_6200}


def with_fields(qpiri: str, fields: dict[int, str]) -> str:
    out = qpiri.split()
    for place, text in fields.items():
        out[place - 1] = text
    return " ".join(out)


def plan(key, value, *, model="anern_evo_6200", fields=None, qflag=QFLAG, framing=BINARY):
    unit = anern.UnitView.of(with_fields(RATINGS[model], fields or {}), qflag, framing)
    return anern.plan_write(model, key, value, unit)


def code_of(result) -> str:
    assert isinstance(result, anern.Refused), result
    return result.code


@pytest.mark.parametrize(
    "case", VECTORS["cases"], ids=lambda c: f"{c['unit']}-{c['key']}-{c['case']}"
)
def test_a_shared_case(case):
    unit = UNITS[case["unit"]]
    view = anern.UnitView.of(unit["qpiri"], unit["qflag"], CollectorFraming(unit["framing"]))
    result = anern.plan_write(unit["modelId"], case["key"], case["value"], view)
    if "skipped" in case:
        assert result is None
    elif "refused" in case:
        assert code_of(result) == case["refused"]
    else:
        assert isinstance(result, anern.Step), result
        assert result.value == pytest.approx(case["value"])
        assert result.fallback == case.get("fallbackWire")
        if "modbus" in case:
            assert result.modbus.hex(" ") == case["modbus"]
        else:
            assert (result.wire, result.modbus) == (case["wire"], None)


def test_the_cases_cover_every_writable_key():
    assert len(anern.WRITABLE) == 16
    for name in UNITS:
        covered = {c["key"] for c in VECTORS["cases"] if c["unit"] == name}
        assert covered == anern.WRITABLE


@pytest.mark.parametrize(
    ("key", "value", "how", "code"),
    [
        ("backToGridVoltage", 41.0, {}, "pi30_out_of_range"),
        ("backToGridVoltage", 46.5, {}, "pi30_out_of_range"),
        ("maxAcChargeCurrent", 15, {}, "pi30_out_of_range"),
        ("maxChargeCurrent", 65, {}, "pi30_out_of_range"),
        ("backToBatteryVoltage", 0, {}, "pi30_not_offered"),
        ("backToGridVoltage", float("nan"), {}, "pi30_out_of_range"),
        ("backToGridVoltage", float("inf"), {}, "pi30_out_of_range"),
        ("maxChargeCurrent", 10**400, {}, "pi30_out_of_range"),
        ("buzzer", True, {}, "pi30_out_of_range"),
        ("buzzer", "1", {}, "pi30_out_of_range"),
        ("buzzer", None, {}, "pi30_out_of_range"),
        ("buzzer", 2, {}, "pi30_out_of_range"),
        ("chargerPriority", 3, {}, "pi30_out_of_range"),
        ("somethingElse", 1, {}, "pi30_locked"),
        (None, 1, {}, "pi30_locked"),
        (["buzzer"], 1, {}, "pi30_locked"),
        ("batteryType", 2, {}, "pi30_locked"),
        ("recordFaultCode", 1, {}, "pi30_flag_unproven"),
        ("gridTie", 1, {}, "pi30_screen_only"),
        ("bulkVoltage", 56.0, {"fields": {13: "3"}}, "pi30_needs_user_battery"),
        ("floatVoltage", 55.0, {"fields": {13: "0"}}, "pi30_needs_user_battery"),
        ("cutoffVoltage", 43.0, {"fields": {13: "1"}}, "pi30_needs_user_battery"),
        ("buzzer", 0, {"qflag": None}, "pi30_not_read"),
        ("buzzer", 0, {"qflag": "Eak"}, "pi30_not_read"),
        ("buzzer", 0, {"qflag": "EaDa"}, "pi30_not_read"),
        ("buzzer", 0, {"qflag": "EkDb"}, "pi30_not_read"),
        ("chargerPriority", 0, {"framing": AT}, "pi30_cso_unavailable"),
        ("chargerPriority", 0, {"model": "anern_evo_4200"}, "pi30_cso_unavailable"),
        ("backToGridVoltage", 44.0, {}, "pi30_order"),
        ("backToGridVoltage", 51.0, {"fields": {23: "51.0"}}, "pi30_order"),
        ("backToBatteryVoltage", 48.0, {"fields": {9: "48.0"}}, "pi30_order"),
        ("cutoffVoltage", 46.0, {}, "pi30_order"),
    ],
)
def test_refused(key, value, how, code):
    assert code_of(plan(key, value, **how)) == code


def test_a_refusal_names_what_the_inverter_holds():
    assert plan("backToGridVoltage", 41.0).held == 46.0
    assert plan("buzzer", 0, qflag=None).held is None


def test_a_pair_that_the_write_does_not_touch_does_not_block_it():
    # Set on the screen: back to grid is above back to battery.
    broken = {9: "56.0", 23: "54.0"}
    assert plan("buzzer", 0, fields=broken).wire == "PDa"
    assert plan("cutoffVoltage", 43.0, fields=broken).wire == "PSDV43.0"


def test_a_held_ful_is_no_voltage():
    assert plan("backToGridVoltage", 47.0, fields={23: "00.0"}).wire == "PBCV47.0"


def test_back_to_battery_above_bulk_is_allowed():
    assert plan("backToBatteryVoltage", 58).wire == "PBDV58.0"


@pytest.mark.parametrize("model", ["anern_evo_4200", "edecoa_em_624a", None])
def test_another_unit_than_the_stored_model(model):
    unit = anern.UnitView.of(QPIRI_6200, QFLAG, BINARY)
    assert code_of(anern.plan_write(model, "buzzer", 0, unit)) == "pi30_identity_changed"


@pytest.mark.parametrize(
    "qpiri",
    ["", " ".join(QPIRI_6200.split()[:24]), with_fields(QPIRI_6200, {15: "0x0"})],
)
def test_a_damaged_qpiri_gives_no_view(qpiri):
    assert anern.UnitView.of(qpiri, QFLAG, BINARY) is None


def test_a_field_that_no_setting_reads_may_be_anything():
    view = anern.UnitView.of(with_fields(QPIRI_6200, {20: "--"}), QFLAG, BINARY)
    assert view.is_model("anern_evo_6200")


def test_every_refusal_has_a_code_that_the_app_knows():
    assert {"pi30_locked", "pi30_order", "pi30_write_unconfirmed"} <= anern.REFUSAL_CODES


def test_the_catalogue_is_the_monorepo_file():
    source = Path.home() / "git/svitgrid/packages/inverter_protocol/anern-evo-settings.json"
    if not source.exists():
        pytest.skip("no svitgrid checkout")
    assert anern.CATALOGUE_PATH.read_text() == source.read_text()
