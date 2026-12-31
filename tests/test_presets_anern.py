"""The Anern presets (svitgrid D-3743)."""

import os
import pathlib
import re

import pytest
import yaml

from custom_components.svitgrid.bundled_presets import list_bundled_presets, load_bundled_preset
from custom_components.svitgrid.edge_reading_pipeline import LV_PACK_NOMINAL_V, limits_for_model
from custom_components.svitgrid.eybond_at.pi30_identity import EVO_SIZES
from custom_components.svitgrid.eybond_at.pi30_reader import PI30_MODELS
from custom_components.svitgrid.eybond_at.setup import EYBOND_PRESET_PROTOCOL
from custom_components.svitgrid.eybond_at.spi import SPI_MODEL

PRESETS = pathlib.Path(__file__).resolve().parent.parent / "presets"
CATALOGUE = "packages/inverter_protocol/lib/src/registers/models_catalog.dart"

# Solar inputs at setup, rated watts and battery volts, as in the product's
# catalogue. The EVO-8200 starts with one input: some units have no other.
MODELS = {
    "anern_evo_2000": (1, 1600, 12),
    "anern_evo_3200": (1, 3000, 24),
    "anern_evo_4200": (1, 4200, 24),
    "anern_evo_6200": (1, 6200, 48),
    "anern_evo_7200": (1, 7200, 48),
    "anern_evo_8200": (1, 8200, 48),
    "anern_evo_10200": (2, 10200, 48),
}

# In the product's catalogue, and without a preset here: only an ED board on a
# cable reads them, and the server refuses them for the add-on. Any other new
# Anern must be put in one of the two lists.
WITHOUT_A_PRESET = {
    "anern_fgi_s5000",
    "anern_fgi_s6500",
    "anern_fgi_p6500",
    "anern_fgi_s12000",
    "anern_fgi_du4200",
    "anern_fgi_du4200_12v",
}

# The Anern FGI-AS12000P has the id of its Anenji twin, and that one's preset.
TWIN = "anenji_ges_12kw"

# One id for all its sizes. The catalogue has no battery voltage for it: most
# sizes are 48 V, and some are sold as 96 V. Its rated watts are the largest's.
SPI = "anern_spi"
SPI_MODEL_NAME = "SPI (4–12 kW)"


@pytest.mark.parametrize("model_id", MODELS)
def test_the_preset_leads_to_the_pi30_reader(model_id):
    size = model_id.removeprefix("anern_evo_")
    path = PRESETS / f"anern-evo-{size}-smartess-v1.yaml"
    assert path.exists()
    preset = yaml.safe_load(path.read_text())
    assert preset["id"] == f"anern-evo-{size}-smartess-v1"
    assert (preset["brand"], preset["model"]) == ("Anern", f"EVO-{size}")
    assert preset["modelId"] == model_id
    assert preset["protocolId"] == EYBOND_PRESET_PROTOCOL
    inputs, watts, volts = MODELS[model_id]
    assert (preset["phases"], preset["hasBattery"], preset["pvStrings"]) == (1, True, inputs)
    assert (preset["entityMap"], preset["commands"]) == ({}, [])
    # What the stick is judged by when the owner has chosen this preset.
    assert EVO_SIZES[model_id] == (volts, watts) and PI30_MODELS[model_id] == volts


def test_every_model_has_one_preset_that_a_station_without_a_cloud_has_too():
    """The app looks a preset up by `modelId`, and takes it only when one has it."""
    bundled = [load_bundled_preset(p["id"]) for p in list_bundled_presets()]
    ids = [p["modelId"] for p in bundled if p["brand"] == "Anern"]
    assert sorted(ids) == sorted([*MODELS, SPI])
    assert sorted(MODELS) == sorted(PI30_MODELS)


def test_the_preset_of_the_spi():
    """It leads to a reader of its own: an SPI speaks no PI30."""
    preset = yaml.safe_load((PRESETS / "anern-spi-smartess-v1.yaml").read_text())
    assert preset["id"] == "anern-spi-smartess-v1"
    assert (preset["brand"], preset["model"]) == ("Anern", SPI_MODEL_NAME)
    assert (preset["modelId"], preset["protocolId"]) == (SPI_MODEL, EYBOND_PRESET_PROTOCOL)
    assert (preset["phases"], preset["hasBattery"], preset["pvStrings"]) == (1, True, 1)
    assert (preset["entityMap"], preset["commands"]) == ({}, [])
    assert SPI == SPI_MODEL and SPI not in PI30_MODELS


def test_a_model_that_only_a_board_reads_has_no_preset():
    files = [yaml.safe_load(path.read_text()) for path in PRESETS.glob("*.yaml")]
    bundled = [load_bundled_preset(p["id"]) for p in list_bundled_presets()]
    ids = {p.get("modelId") for p in files + bundled}
    assert set(MODELS) <= ids, "the presets were read"
    assert not ids & WITHOUT_A_PRESET
    assert not set(PI30_MODELS) & WITHOUT_A_PRESET


def test_the_presets_agree_with_the_products_catalogue():
    """The catalogue in the checkout that SVITGRID_REPO names."""
    if not (root := os.environ.get("SVITGRID_REPO")):
        pytest.skip("SVITGRID_REPO is not set")
    source = (pathlib.Path(root) / CATALOGUE).read_text()
    found, seen = {}, 0
    for entry in re.findall(r"InverterModel\(\n(.*?)\n  \);", source, re.DOTALL):
        if "brand: InverterBrand.anern," not in entry:
            continue
        seen += 1
        fields = dict(re.findall(r"^    (\w+): (.+),$", entry, re.MULTILINE))
        model_id = fields["id"].strip("'")
        if model_id in WITHOUT_A_PRESET or model_id == TWIN:
            continue
        if model_id == SPI:
            assert fields["displayName"] == f"'Anern {SPI_MODEL_NAME}'"
            assert (fields["phases"], fields["pvTotalOnly"]) == ("1", "true")
            assert int(fields["ratedPowerW"]) == limits_for_model(SPI).rated_power_w
            assert "nominalPackVoltage" not in fields and SPI not in LV_PACK_NOMINAL_V
            continue
        one = "true" in (fields.get("pvTotalOnly"), fields.get("startsWithOnePvInput"))
        assert fields["phases"] == "1"
        found[model_id] = (
            1 if one else int(fields["mpptCount"]),
            int(fields["ratedPowerW"]),
            int(fields["nominalPackVoltage"]),
        )
    assert found == MODELS
    assert seen == source.count("InverterBrand.anern,"), "an entry was not read"
