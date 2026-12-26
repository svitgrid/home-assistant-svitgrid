"""The two Anern presets (svitgrid D-3743)."""

import pathlib

import pytest
import yaml

from custom_components.svitgrid.eybond_at.pi30_reader import PI30_MODELS
from custom_components.svitgrid.eybond_at.setup import EYBOND_PRESET_PROTOCOL

PRESETS = pathlib.Path(__file__).resolve().parent.parent / "presets"


@pytest.mark.parametrize("size", ["4200", "6200"])
def test_the_preset_leads_to_the_pi30_reader(size):
    preset = yaml.safe_load((PRESETS / f"anern-evo-{size}-smartess-v1.yaml").read_text())
    assert preset["id"] == f"anern-evo-{size}-smartess-v1"
    assert (preset["brand"], preset["model"]) == ("Anern", f"EVO-{size}")
    assert preset["modelId"] in PI30_MODELS
    assert preset["protocolId"] == EYBOND_PRESET_PROTOCOL
    assert (preset["phases"], preset["hasBattery"], preset["pvStrings"]) == (1, True, 1)
    assert (preset["entityMap"], preset["commands"]) == ({}, [])
