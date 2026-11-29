"""Opt-in Home Assistant entities backed by the existing inverter readings."""

from __future__ import annotations

from datetime import datetime
from math import isfinite

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity_registry import RegistryEntryDisabler
from homeassistant.helpers.event import async_call_later
from homeassistant.util.dt import parse_datetime, utcnow

from .const import DOMAIN
from .readings_publisher import _clamp_interval


def _measurement(key, name, device_class, unit):
    return SensorEntityDescription(
        key=key,
        name=name,
        device_class=device_class,
        native_unit_of_measurement=unit,
        state_class=SensorStateClass.MEASUREMENT if unit else None,
        entity_registry_enabled_default=False,
    )


MEASUREMENTS = (
    _measurement("gridVoltageL1", "Grid voltage L1", SensorDeviceClass.VOLTAGE, "V"),
    _measurement("gridVoltageL2", "Grid voltage L2", SensorDeviceClass.VOLTAGE, "V"),
    _measurement("gridVoltageL3", "Grid voltage L3", SensorDeviceClass.VOLTAGE, "V"),
    _measurement("gridFrequency", "Grid frequency", SensorDeviceClass.FREQUENCY, "Hz"),
    _measurement("gridPower", "Grid power", SensorDeviceClass.POWER, "W"),
    _measurement("loadVoltageL1", "Load voltage L1", SensorDeviceClass.VOLTAGE, "V"),
    _measurement("loadVoltageL2", "Load voltage L2", SensorDeviceClass.VOLTAGE, "V"),
    _measurement("loadVoltageL3", "Load voltage L3", SensorDeviceClass.VOLTAGE, "V"),
    _measurement("runningState", "Inverter operating state", None, None),
    _measurement("loadPower", "Load power", SensorDeviceClass.POWER, "W"),
    _measurement("batteryVoltage", "Battery voltage", SensorDeviceClass.VOLTAGE, "V"),
    _measurement("batteryCurrent", "Battery current", SensorDeviceClass.CURRENT, "A"),
    _measurement("batteryPower", "Battery power", SensorDeviceClass.POWER, "W"),
    _measurement("batterySoc", "Battery state of charge", SensorDeviceClass.BATTERY, "%"),
    _measurement(
        "inverterTemperature", "Inverter temperature", SensorDeviceClass.TEMPERATURE, "°C"
    ),
    _measurement("pvPower", "PV power", SensorDeviceClass.POWER, "W"),
    *(
        _measurement(f"pv{metric}{index}", f"PV {index} {metric.lower()}", device_class, unit)
        for index in range(1, 5)
        for metric, device_class, unit in (
            ("Power", SensorDeviceClass.POWER, "W"),
            ("Voltage", SensorDeviceClass.VOLTAGE, "V"),
            ("Current", SensorDeviceClass.CURRENT, "A"),
        )
    ),
)


def _unique_id(entry_id, inverter_id, key):
    return f"{entry_id}_{inverter_id}_telemetry_{key}"


def _value(payload, key):
    value = payload.get(key)
    if type(value) in (float, int) and isfinite(value):
        return value
    return None


class InverterTelemetry:
    """Share one last reading and one expiry timer across an inverter's entities."""

    def __init__(self, hass, entry_id, inverter_id, label, device_info, add_entities, cadence):
        self.hass = hass
        self.entry_id = entry_id
        self.inverter_id = inverter_id
        self.label = label
        self.device_info = device_info
        self._add_entities = add_entities
        self._cadence = cadence
        self.signal = f"{DOMAIN}_telemetry_{entry_id}_{inverter_id}"
        self.payload = {}
        self._timestamp: datetime | None = None
        self._added = set()
        self._cancel_expiry = None

    @callback
    def register(self, keys):
        entities = [
            TelemetrySensor(self, description)
            for description in MEASUREMENTS
            if description.key in keys and description.key not in self._added
        ]
        if entities:
            self._added.update(entity.entity_description.key for entity in entities)
            self._add_entities(entities)

    @callback
    def update(self, payload):
        stamp = parse_datetime(payload.get("timestamp") or "")
        if stamp is None or stamp.tzinfo is None:
            return
        if self._timestamp is not None and stamp <= self._timestamp:
            return
        self._timestamp = stamp
        self.register(
            {
                description.key
                for description in MEASUREMENTS
                if _value(payload, description.key) is not None
            }
        )
        self.close()
        age = (utcnow() - stamp).total_seconds()
        interval = _clamp_interval(self._cadence.interval_s)
        remaining = max(120, 2.5 * interval) - max(0, age)
        if remaining <= 0:
            self._expire()
            return
        self.payload = payload
        self._cancel_expiry = async_call_later(self.hass, remaining, self._expire)
        async_dispatcher_send(self.hass, self.signal)

    @callback
    def _expire(self, _now=None):
        self._cancel_expiry = None
        self.payload = {}
        async_dispatcher_send(self.hass, self.signal)

    @callback
    def close(self):
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None

    @callback
    def registry_entities(self, registry):
        for description in MEASUREMENTS:
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, _unique_id(self.entry_id, self.inverter_id, description.key)
            )
            if entity_id:
                yield description, registry.async_get(entity_id)


class TelemetrySensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, telemetry, description):
        self._telemetry = telemetry
        self.entity_description = description
        self._attr_unique_id = _unique_id(
            telemetry.entry_id, telemetry.inverter_id, description.key
        )
        self._attr_device_info = telemetry.device_info

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._telemetry.signal, self.async_write_ha_state)
        )

    @property
    def native_value(self):
        return _value(self._telemetry.payload, self.entity_description.key)

    @property
    def available(self):
        return self.native_value is not None


class SvitgridTelemetryEntitiesView(HomeAssistantView):
    """List the Svitgrid entities the panel can manage through HA's registry."""

    url = "/api/svitgrid/telemetry-entities"
    name = "api:svitgrid:telemetry-entities"

    async def get(self, request):
        if not request["hass_user"].is_admin:
            raise web.HTTPForbidden
        hass = request.app["hass"]
        registry = er.async_get(hass)
        inverters = []
        for entry in hass.config_entries.async_entries(DOMAIN):
            state = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
            for telemetry in state.get("telemetry", {}).values():
                entities = [
                    {
                        "entityId": entity.entity_id,
                        "name": entity.name or description.name,
                        "enabled": entity.disabled_by is None,
                        "editable": entity.disabled_by
                        in (None, RegistryEntryDisabler.INTEGRATION, RegistryEntryDisabler.USER),
                    }
                    for description, entity in telemetry.registry_entities(registry)
                ]
                inverters.append(
                    {
                        "id": telemetry.signal,
                        "name": telemetry.label,
                        "inverterId": telemetry.inverter_id,
                        "entities": entities,
                    }
                )
        return self.json({"inverters": inverters})
