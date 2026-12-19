"""Anenji HA presets: shape validation + readings behavior.

Anenji support ships as data-only haPresets (no protocol code). These tests
lock the two preset YAMLs' shape and prove the ESPHome preset's entity map
drives a correct /ingest/reading payload through build_reading_payload.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

from custom_components.svitgrid.readings_publisher import build_reading_payload

PRESETS_DIR = pathlib.Path(__file__).resolve().parent.parent / "presets"
ANENJI_IDS = ["anenji-esphome-v1", "anenji-generic-v1"]
ALLOWED_PROTOCOLS = {"home_assistant", "home_assistant_solarman"}
REQUIRED = ["id", "version", "brand", "model", "phases", "hasBattery", "protocolId", "entityMap"]


def _load(preset_id: str) -> dict:
    path = PRESETS_DIR / f"{preset_id}.yaml"
    return yaml.safe_load(path.read_text())


@pytest.mark.parametrize("preset_id", ANENJI_IDS)
def test_preset_shape_is_valid(preset_id):
    p = _load(preset_id)
    for field in REQUIRED:
        assert field in p, f"{preset_id}: missing {field}"
    assert p["id"] == preset_id
    assert p["brand"] == "Anenji"
    # version is a numeric string per HaPresetSchema (/^\d+$/).
    assert isinstance(p["version"], str) and p["version"].isdigit()
    assert p["phases"] in (1, 2, 3)
    assert p["protocolId"] in ALLOWED_PROTOCOLS
    # Anenji uses a raw HA poller (Modbus/ESPHome/MQTT), never Solarman.
    assert p["protocolId"] == "home_assistant"
    assert isinstance(p["entityMap"], dict) and p["entityMap"], "entityMap must be non-empty"
    # Control is deferred until hardware verification — no recipes yet.
    assert p.get("commands", []) == []


def test_esphome_map_produces_canonical_reading(hass):
    p = _load("anenji-esphome-v1")
    em = p["entityMap"]
    # Feed HA states named exactly as the ESPHome Anenji config slugifies them.
    hass.states.async_set(em["batterySoc"], "73", {"unit_of_measurement": "%"})
    hass.states.async_set(em["batteryPower"], "-1200", {"unit_of_measurement": "W"})
    hass.states.async_set(em["pv1Power"], "1500", {"unit_of_measurement": "W"})
    hass.states.async_set(em["pv2Power"], "900", {"unit_of_measurement": "W"})
    hass.states.async_set(em["gridPower"], "300", {"unit_of_measurement": "W"})
    hass.states.async_set(em["loadPower"], "2700", {"unit_of_measurement": "W"})

    payload = build_reading_payload(hass=hass, inverter_id="anenji-1", entity_map=em)

    assert payload["batterySoc"] == 73.0
    assert payload["batteryPower"] == -1200.0
    assert payload["gridPower"] == 300.0
    assert payload["loadPower"] == 2700.0
    # Per-string PV is renamed to the API's canonical pvPowerN, total summed.
    assert payload["pvPower1"] == 1500.0
    assert payload["pvPower2"] == 900.0
    assert payload["pvPower"] == 2400.0
    assert "pv1Power" not in payload


# ── Every catalogued Anenji model has a collector preset ──────────────────
#
# The app's catalogue (packages/inverter_protocol models_catalog.dart in the
# svitgrid repo) lists the Anenji models an owner can pick. The HA pairing
# dropdown shows only models with a preset here, so a catalogued model with
# no preset cannot be paired through Home Assistant. `anenji_anj_5kw` was
# missed exactly that way.
#
# The two repositories share no source, so ANENJI_CATALOG mirrors the app's
# Anenji models. The last test checks the mirror against an app checkout when
# one is at hand.

ANENJI_CATALOG = {
    "anenji_anj_4200",
    "anenji_anj_5kw",
    "anenji_anj_6200",
    "anenji_anj_11kw",
    "anenji_ges_12kw",
}

# model id -> why it has no preset. Empty: every model has one.
ANENJI_PRESET_EXEMPT: dict[str, str] = {}


def _collector_presets() -> dict[str, list[str]]:
    by_model: dict[str, list[str]] = {}
    for path in sorted(PRESETS_DIR.glob("anenji-*.yaml")):
        p = yaml.safe_load(path.read_text())
        if p.get("protocolId") == "home_assistant_eybond" and p.get("modelId"):
            by_model.setdefault(p["modelId"], []).append(p["id"])
    return by_model


@pytest.mark.parametrize("model_id", sorted(ANENJI_CATALOG - set(ANENJI_PRESET_EXEMPT)))
def test_every_catalogued_anenji_model_has_a_collector_preset(model_id):
    assert model_id in _collector_presets(), (
        f"{model_id} is in the app catalogue but no presets/anenji-*.yaml names it; "
        "add a preset or an ANENJI_PRESET_EXEMPT entry with the reason"
    )


def test_every_anenji_collector_preset_names_a_catalogued_model():
    stray = set(_collector_presets()) - ANENJI_CATALOG
    assert not stray, f"presets name models the catalogue lacks: {sorted(stray)}"
    assert set(ANENJI_PRESET_EXEMPT) <= ANENJI_CATALOG


def test_the_catalog_mirror_holds_every_anenji_model_of_the_app():
    """When an app checkout is at hand (SVITGRID_REPO, or ~/git/svitgrid).

    A subset check: the app may lag this branch, but a model the app has and
    the mirror lacks is the gap this guard exists for."""
    import os
    import re

    root = pathlib.Path(os.environ.get("SVITGRID_REPO", pathlib.Path.home() / "git" / "svitgrid"))
    catalog = (
        root
        / "packages"
        / "inverter_protocol"
        / "lib"
        / "src"
        / "registers"
        / "models_catalog.dart"
    )
    if not catalog.exists():
        pytest.skip(f"no app catalogue at {catalog}")
    app_ids = set()
    for chunk in catalog.read_text().split("InverterModel(")[1:]:
        body = chunk.split(");")[0]
        model = re.match(r"\s*id:\s*'([^']+)'", body)
        if model and re.search(r"brand:\s*InverterBrand\.anenji,", body):
            app_ids.add(model.group(1))
    assert app_ids, "found no Anenji model in the app catalogue"
    assert app_ids <= ANENJI_CATALOG, f"add to ANENJI_CATALOG: {sorted(app_ids - ANENJI_CATALOG)}"
