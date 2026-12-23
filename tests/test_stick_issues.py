"""The repair notice for an inverter whose stick was never chosen (svitgrid D-3743)."""

from __future__ import annotations

import pytest
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.svitgrid import stick_issues
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.local_pairing import build_local_inverters

EVO, ANENJI = "anern-evo-6200-smartess-v1", "anenji-anj-6200-smartess-v1"


def waiting(*inverters):
    return [i["inverter_id"] for i in stick_issues.without_stick(list(inverters))]


@pytest.mark.parametrize("preset_id", [EVO, ANENJI])
def test_a_guests_phone_names_no_stick(preset_id):
    built = build_local_inverters([{"inverterId": "a", "presetId": preset_id}])
    assert waiting(*built) == ["a"]


def direct(inverter_id, **config):
    return {"inverter_id": inverter_id, "harvest_config": {"protocol": "eybond_at", **config}}


def test_what_is_read_already_is_left_alone():
    one = direct("a", model_id="anenji_anj_6200")
    assert waiting(one) == []  # the one connection is its own
    assert waiting(direct("a", collector_pn="E5"), direct("b", inverter_serial="9")) == []
    assert waiting({"inverter_id": "a", "preset_id": ANENJI, "entity_map": {"x": "y"}}) == []
    assert waiting({"inverter_id": "a", "preset_id": "deye-sun-sg04lp3-solarman-v1"}) == []
    assert waiting({"inverter_id": "a", "preset_id": EVO, "harvest_config": {"ip": "1"}}) == []


def test_a_collector_that_cannot_be_told_from_another_waits():
    assert waiting(direct("a"), direct("b", inverter_serial="9")) == ["a"]
    assert waiting(direct("a", model_id="anern_evo_6200")) == ["a"]


async def test_the_notice_comes_and_goes(hass):
    entry = MockConfigEntry(domain=DOMAIN)
    inverter = {"inverter_id": "a", "preset_id": EVO, "brand": "Anern", "model": "EVO-6200"}
    await stick_issues.async_update(hass, entry, [inverter])
    (issue,) = ir.async_get(hass).issues.values()
    assert issue.translation_placeholders == {"inverter": "Anern EVO-6200"}
    assert issue.learn_more_url.startswith("homeassistant://config/integrations")
    await stick_issues.async_update(hass, entry, [inverter | direct("a", collector_pn="E5")])
    assert not ir.async_get(hass).issues
    await stick_issues.async_update(hass, entry, [inverter])
    stick_issues.async_clear(hass, entry)
    assert not ir.async_get(hass).issues
