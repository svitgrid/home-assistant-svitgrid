"""Which Anern EVO an inverter is, by its size (svitgrid D-3743).

`anern_identity.json` holds the phone and the ED board to the same answers.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.svitgrid.bundled_presets import list_bundled_presets, load_bundled_preset
from custom_components.svitgrid.eybond_at import pi30_settings as anern
from custom_components.svitgrid.eybond_at.pi30_identity import EVO_SIZES, RATED_VA, evo_of
from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming
from custom_components.svitgrid.eybond_at.pi30_reader import PI30_MODELS, rated_battery_volts
from custom_components.svitgrid.eybond_at.spi import SPI_MODEL
from custom_components.svitgrid.settings_read_plan import ANERN_MODELS as OFFERED
from custom_components.svitgrid.settings_read_plan import CLOUD_STICK_MODELS

FIXTURES = Path(__file__).parent / "fixtures"
ROWS = json.loads((FIXTURES / "anern_identity.json").read_text())["rows"]
CAPTURES = json.loads((FIXTURES / "anern_evo_captures.json").read_text())["units"]
OF_12_VOLTS = json.loads((FIXTURES / "pi30_12v_unit.json").read_text())
HOSTS = json.loads((FIXTURES / "anern_larger_hosts.json").read_text())
LARGER = HOSTS["models"]
MOCKS = json.loads((FIXTURES / "anern_mock_units.json").read_text())["units"]
CATALOGUE = json.loads(anern.CATALOGUE_PATH.read_text())
WRITTEN = {"anern_evo_4200", "anern_evo_6200", "anern_evo_8200", "anern_evo_10200"}


def by_name(rows, key="name"):
    return [pytest.param(row, id=row[key]) for row in rows]


@pytest.mark.parametrize("row", by_name(ROWS))
def test_the_size_names_the_model(row):
    assert evo_of(row["qpiri"]) == row["model"]


@pytest.mark.parametrize("unit", by_name(MOCKS, "id"))
def test_the_units_that_the_mocks_play(unit):
    assert evo_of(unit["qpiri"]) == unit["model"]


@pytest.mark.parametrize(
    "unit", by_name([u for u in CAPTURES if "10200" in u["id"] and "QPIRI" in u["replies"]], "id")
)
def test_every_published_10200_is_one(unit):
    assert evo_of(unit["replies"]["QPIRI"]) == "anern_evo_10200"


@pytest.mark.parametrize("row", by_name(ROWS))
def test_only_the_model_that_was_chosen_is_written_or_copied(row):
    """A model that is only read is named too, for its settings to be read."""
    unit = anern.UnitView.of(row["qpiri"], None, CollectorFraming.BINARY)
    for model in EVO_SIZES:
        assert unit.is_model(model) == (model == row["model"])
        wrong = anern.Refused("pi30_identity_changed" if model in WRITTEN else "pi30_locked")
        if model != row["model"]:
            assert anern.plan_write(model, "buzzer", 1, unit) == wrong


@pytest.mark.parametrize(
    ("watts", "volts", "model"),
    [("4200", "24.0", "anern_evo_4200"), ("6200", "48.0", "anern_evo_6200")],
)
@pytest.mark.parametrize("rated", ["230.0 27.0", "230.0 44.3", "0.0 0.0", "- -"])
def test_a_4200_and_a_6200_need_no_rated_current(watts, volts, model, rated):
    output_v, amps = rated.split()
    assert evo_of(f"{output_v} 27.0 {output_v} 50.0 {amps} {watts} {watts} {volts}") == model


def test_another_unit_of_12_volts_is_no_evo():
    """It is a published reply, and larger than an EVO-2000."""
    assert rated_battery_volts(OF_12_VOLTS["qpiri"]) == OF_12_VOLTS["packVoltage"] == 12
    assert evo_of(OF_12_VOLTS["qpiri"]) is None


def test_the_models_of_this_release_are_here():
    """The API sends them to an add-on from `minAddonVersion` on."""
    small = {"anern_evo_4200", "anern_evo_6200"}
    assert set(LARGER) == set(EVO_SIZES) - small | anern.CABLE_ONLY_MODELS
    assert HOSTS["spi"] == {"model": SPI_MODEL, "minAddonVersion": HOSTS["minAddonVersion"]}


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "230.0 27.0",
        "230.0 44.3 230.0 50.0 44.3 0200 0200",
        "230.0 44.3 - 50.0 44.3 0200 0200 48.0",
        "230.0 44.3 230.0 50.0 nan 0200 0200 48.0",
        "230.0 44.3 230.0 50.0 44.3 0200 O200 48.0",
    ],
)
def test_a_reply_that_cannot_be_read_names_nothing(reply):
    assert evo_of(reply) is None


def test_the_sizes_agree_with_the_catalogue():
    assert set(EVO_SIZES) == set(CATALOGUE["models"]) - set(CATALOGUE["cableOnlyModels"])
    assert CATALOGUE["ratedVa"] == RATED_VA
    for model in EVO_SIZES:
        assert EVO_SIZES[model] == (
            CATALOGUE["voltageClass"][model],
            CATALOGUE["ratedWatts"][model],
        )


def test_every_size_is_read_as_pi30_and_offered():
    assert PI30_MODELS == {
        "anern_evo_2000": 12,
        "anern_evo_3200": 24,
        "anern_evo_4200": 24,
        "anern_evo_6200": 48,
        "anern_evo_7200": 48,
        "anern_evo_8200": 48,
        "anern_evo_10200": 48,
    }
    presets = [load_bundled_preset(p["id"]) for p in list_bundled_presets()]
    assert {p["modelId"] for p in presets if p.get("modelId") in PI30_MODELS} == set(PI30_MODELS)
    assert set(PI30_MODELS) <= CLOUD_STICK_MODELS
    assert OFFERED & set(PI30_MODELS) == anern.ANERN_MODELS == WRITTEN
