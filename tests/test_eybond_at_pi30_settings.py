"""The write planner of the Anern EVO settings (svitgrid D-3743).

The cases of `anern_held_values.json` are the ones that the phone and the ED
board are held to.
"""

from __future__ import annotations

import hashlib
import json
import os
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


# ── a battery on its BMS ───────────────────────────────────────────────────
BY_THE_BMS = {
    "maxChargeCurrent": 80,
    "backToGridVoltage": 47.0,
    "backToBatteryVoltage": 55.0,
    "bulkVoltage": 56.0,
    "floatVoltage": 54.1,
    "cutoffVoltage": 43.0,
}


@pytest.mark.parametrize("battery", ["4", "5", "6", "12"])
@pytest.mark.parametrize("key", BY_THE_BMS)
def test_what_the_bms_decides_is_refused(key, battery):
    assert code_of(plan(key, BY_THE_BMS[key], fields={13: battery})) == "pi30_bms_controls"


def test_the_bms_is_named_before_the_range_the_order_and_a_held_value():
    for volts in (99.0, 58.0, 44.0, 46.0, None):
        got = plan("backToGridVoltage", volts, fields={13: "6"})
        assert (code_of(got), got.held) == ("pi30_bms_controls", 46.0)


def test_the_bms_is_named_on_the_smaller_model_too():
    got = plan("backToGridVoltage", 23.5, model="anern_evo_4200", fields={13: "5"})
    assert code_of(got) == "pi30_bms_controls"


def test_a_bms_leaves_the_priorities_the_grid_current_and_the_flags_open():
    bms = {"fields": {13: "6"}}
    assert plan("outputPriority", 2, **bms).wire == "POP02"
    assert plan("chargerPriority", 2, **bms).wire == "PCP02"
    assert plan("maxAcChargeCurrent", 50, **bms).wire == "MUCHGC050"
    assert plan("buzzer", 0, **bms).wire == "PDa"


@pytest.mark.parametrize("battery", ["0", "1", "2", "3"])
def test_a_plain_battery_is_no_bms(battery):
    assert plan("maxChargeCurrent", 80, fields={13: battery}).wire == "MCHGC080"


def test_another_unit_is_named_before_the_bms():
    unit = anern.UnitView.of(with_fields(QPIRI_6200, {13: "6"}), QFLAG, BINARY)
    got = anern.plan_write("anern_evo_4200", "maxChargeCurrent", 80, unit)
    assert code_of(got) == "pi30_identity_changed"


@pytest.mark.parametrize("key", ["bmsSetting", "delayedGridAccess", "secondLoadLimit"])
@pytest.mark.parametrize("model", RATINGS)
def test_programs_43_to_45_are_for_the_screen(key, model):
    """On every model, as the phone and the board answer. Only the menu of the
    larger models has them."""
    assert code_of(plan(key, 1, model=model)) == "pi30_screen_only"


def test_a_charger_code_of_3_is_shown_as_solar_first():
    assert anern.on_screen("chargerPriority", 3) == ("16", "CSO")
    assert anern.on_screen("chargerPriority", 0) == ("16", "CSO")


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


# Of the product's file. Change it together with a new copy of the file
# (scripts/sync-pi30-fixtures.sh), from the output of `shasum -a 256`.
CATALOGUE_SHA256 = "4e26f2fb086df47e6e040e0a637de32d06310dac79d25df76b8e0e158c4b8d0a"


def product_catalogue() -> Path | None:
    """The product's file in the checkout that SVITGRID_REPO names. A checkout
    that nobody named may be older than this copy, and proves nothing."""
    if not (root := os.environ.get("SVITGRID_REPO")):
        return None
    source = Path(root) / "packages" / "inverter_protocol" / "anern-evo-settings.json"
    assert source.is_file(), f"SVITGRID_REPO is set, and there is no {source}"
    return source


def test_the_catalogue_is_the_monorepo_file():
    copy = anern.CATALOGUE_PATH.read_bytes()
    assert hashlib.sha256(copy).hexdigest() == CATALOGUE_SHA256
    if source := product_catalogue():
        assert copy == source.read_bytes()


def test_a_named_checkout_without_the_file_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("SVITGRID_REPO", str(tmp_path))
    with pytest.raises(AssertionError, match="SVITGRID_REPO is set"):
        product_catalogue()


def test_no_named_checkout_leaves_the_pinned_hash_to_decide(monkeypatch):
    monkeypatch.delenv("SVITGRID_REPO", raising=False)
    assert product_catalogue() is None


# ── the ranges ────────────────────────────────────────────────────────────
CATALOGUE = json.loads(anern.CATALOGUE_PATH.read_text())
BOUNDED = [p for p in CATALOGUE["programs"] if p["bounds"]]


@pytest.mark.parametrize("program", BOUNDED, ids=lambda p: p["key"])
def test_each_model_has_the_range_of_its_class(program):
    for model, its_class in CATALOGUE["rangeClass"].items():
        assert anern.range_of(model, program["key"]) == program["bounds"][str(its_class)]


@pytest.mark.parametrize(
    ("model", "key", "last"),
    [
        ("anern_evo_4200", "maxChargeCurrent", 120),
        ("anern_evo_6200", "maxChargeCurrent", 120),
        ("anern_evo_7200", "maxChargeCurrent", 140),
        ("anern_evo_8200", "maxChargeCurrent", 160),
        ("anern_evo_10200", "maxChargeCurrent", 160),
        ("anern_evo_6200", "maxAcChargeCurrent", 100),
        ("anern_evo_7200", "maxAcChargeCurrent", 120),
        ("anern_evo_10200", "maxAcChargeCurrent", 140),
        ("anern_evo_6200", "bulkVoltage", 58),
        ("anern_evo_10200", "bulkVoltage", 61.0),
    ],
)
def test_the_battery_voltage_does_not_give_the_range(model, key, last):
    """Four models have 48 V."""
    assert anern.range_of(model, key)["max"] == last


@pytest.mark.parametrize("model", ["anern_evo_2000", "anern_evo_3200"])
@pytest.mark.parametrize("program", BOUNDED, ids=lambda p: p["key"])
def test_nobody_published_the_ranges_of_the_small_models(model, program):
    """That an EVO-3200 has 24 V, as an EVO-4200 has, gives it none."""
    assert anern.range_of(model, program["key"]) is None


def test_a_model_with_no_range():
    assert anern.range_of("edecoa_em_624a", "maxChargeCurrent") is None
    assert anern.range_of("anern_evo_6200", "buzzer") is None


def test_every_model_but_the_7200_can_be_written():
    assert {f"anern_evo_{n}" for n in (4200, 6200, 8200, 10200)} == anern.ANERN_MODELS
