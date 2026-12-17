"""Island counterpart of the API's calendar/reading-value-metrics.ts."""

from __future__ import annotations

import math

# Threshold limits. Flow direction follows the normalized reading contract.
BOUNDS = {
    "grid_export_w": (0, 100000),
    "grid_import_w": (0, 100000),
    "battery_charge_w": (0, 100000),
    "battery_discharge_w": (0, 100000),
    "battery_temperature_c": (-30, 90),
    "battery_voltage_v": (0, 1000),
    "grid_frequency_hz": (40, 70),
    "generator_power_w": (0, 100000),
    "pv_energy_today_kwh": (0, 2000),
    "export_energy_today_kwh": (0, 2000),
    "import_energy_today_kwh": (0, 2000),
}


def _number(value):
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def reading_metrics(reading: dict) -> dict:
    """Split signed flows and omit unavailable measurements."""
    values = {}
    grid = _number(reading.get("gridPower"))
    if grid is not None:
        values["grid_export_w"] = max(0, -grid)
        values["grid_import_w"] = max(0, grid)
    battery = _number(reading.get("batteryPower"))
    volts = _number(reading.get("batteryVoltage"))
    if battery is not None and (
        _number(reading.get("batterySoc")) is not None or (volts is not None and volts > 5)
    ):
        values["battery_charge_w"] = max(0, battery)
        values["battery_discharge_w"] = max(0, -battery)
    generator = _number(reading.get("generatorPower"))
    if generator is not None:
        values["generator_power_w"] = max(0, generator)
    for key, field in (
        ("battery_temperature_c", "batteryTemperature"),
        ("battery_voltage_v", "batteryVoltage"),
        ("grid_frequency_hz", "gridFrequency"),
        ("pv_energy_today_kwh", "dailyPvEnergy"),
        ("export_energy_today_kwh", "dailyExportEnergy"),
        ("import_energy_today_kwh", "dailyImportEnergy"),
    ):
        value = _number(reading.get(field))
        low, high = BOUNDS[key]
        if value is None or not low <= value <= high:
            continue
        if key == "battery_voltage_v" and value == 0:
            continue
        values[key] = value
    return {key: values[key] for key in BOUNDS if key in values}


def valid_metric_condition(condition: dict) -> bool:
    """Check the metric, thresholds and hysteresis direction before dispatch."""
    metric = condition.get("metric")
    if not isinstance(metric, str) or metric not in BOUNDS:
        return False
    low, high = BOUNDS[metric]
    threshold = _number(condition.get("threshold"))
    release = _number(condition.get("releaseThreshold", threshold))
    if threshold is None or release is None:
        return False
    if condition.get("op") == "gte":
        return low <= release <= threshold <= high
    return condition.get("op") == "lte" and low <= threshold <= release <= high
