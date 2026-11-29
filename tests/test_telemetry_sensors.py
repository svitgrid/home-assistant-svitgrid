from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.util.dt import utcnow
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.svitgrid.activity import ActivityTracker
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.sensor import async_setup_entry
from custom_components.svitgrid.telemetry_sensors import TelemetrySensor


@pytest.mark.asyncio
async def test_telemetry_uses_readings_for_each_configured_inverter(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "inverters": [
                {"inverter_id": "native-one", "brand": "Anenji"},
                {"inverter_id": "native-two", "brand": "Deye"},
                {"inverter_id": "relay", "brand": "Solis"},
            ]
        },
    )
    entry.add_to_hass(hass)
    now = utcnow()
    previous = (now - timedelta(seconds=3)).isoformat()
    payload = {"inverterId": "native-one", "timestamp": previous, "gridVoltageL1": 230}
    listeners = []
    store = SimpleNamespace(
        add_telemetry_listener=lambda listener: listeners.append(listener) or listeners.clear,
        latest_telemetry={"native-one": payload},
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "activity": ActivityTracker(),
        "telemetry_inverter_ids": {"native-one", "native-two"},
        "telemetry_cadence": SimpleNamespace(interval_s=5),
        "store": store,
    }
    added = []
    await async_setup_entry(hass, entry, added.extend)
    sensors = [entity for entity in added if isinstance(entity, TelemetrySensor)]
    assert len(sensors) == 1
    voltage = sensors[0]
    assert voltage.entity_registry_enabled_default is False
    assert voltage.native_value == 230
    assert voltage.native_unit_of_measurement == "V"
    assert voltage.device_info["identifiers"] == {(DOMAIN, "native-one")}

    listeners[0]({**payload, "timestamp": now.isoformat(), "gridVoltageL1": 0})
    listeners[0]({**payload, "inverterId": "relay"})
    listeners[0]({**payload, "inverterId": "native-two"})
    assert voltage.available and voltage.native_value == 0
    sensors = [entity for entity in added if isinstance(entity, TelemetrySensor)]
    assert len(sensors) == 2
    assert sensors[1].native_value == 230
    assert sensors[1].unique_id != voltage.unique_id

    async_fire_time_changed(hass, now + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert not voltage.available


@pytest.mark.asyncio
async def test_registry_toggle_survives_entry_reload(hass, enable_custom_integrations, monkeypatch):
    from unittest.mock import Mock

    from homeassistant.components.config.entity_registry import websocket_update_entity
    from homeassistant.helpers import entity_registry as er

    from custom_components import svitgrid
    from custom_components.svitgrid.reading_store import ReadingStore
    from custom_components.svitgrid.telemetry_sensors import SvitgridTelemetryEntitiesView

    inverter_id = "native-one"
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"inverters": [{"inverter_id": inverter_id}]}
    )
    entry.add_to_hass(hass)
    store = ReadingStore(hass, hass.config.path("readings.db"))
    payload = {"inverterId": inverter_id, "timestamp": utcnow().isoformat(), "gridVoltageL1": 230}
    await store.append({**payload, "batteryVoltage": 0}, measured_fields={"gridVoltageL1"})

    async def setup(hass, entry):
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "activity": ActivityTracker(),
            "telemetry_inverter_ids": {inverter_id},
            "telemetry_cadence": SimpleNamespace(interval_s=5),
            "store": store,
        }
        await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
        return True

    async def unload(hass, entry):
        return await hass.config_entries.async_unload_platforms(entry, ["sensor"])

    monkeypatch.setattr(svitgrid, "async_setup_entry", setup)
    monkeypatch.setattr(svitgrid, "async_unload_entry", unload)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{inverter_id}_telemetry_gridVoltageL1"
    )
    assert entity_id
    assert registry.async_get(entity_id).disabled_by == er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(entity_id) is None

    class Request(dict):
        app = {"hass": hass}

    request = Request(hass_user=SimpleNamespace(is_admin=True))
    response = await SvitgridTelemetryEntitiesView().get(request)
    import json

    entities = json.loads(response.body)["inverters"][0]["entities"]
    assert [(item["entityId"], item["enabled"]) for item in entities] == [(entity_id, False)]

    connection = Mock(user=SimpleNamespace(is_admin=True))
    websocket_update_entity(
        hass,
        connection,
        {
            "id": 1,
            "type": "config/entity_registry/update",
            "entity_id": entity_id,
            "disabled_by": None,
        },
    )
    connection.send_result.assert_called_once()
    store = ReadingStore(hass, hass.config.path("readings.db"))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(entity_id).disabled_by is None
    assert hass.states.get(entity_id).state == "unavailable"
    await store.append(
        {**payload, "timestamp": utcnow().isoformat()}, measured_fields={"gridVoltageL1"}
    )
    assert hass.states.get(entity_id).state == "230"
