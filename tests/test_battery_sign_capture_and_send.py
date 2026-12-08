"""End-to-end battery-sign normalization: capture flips for solarman inverters
(so the local store + panel show the right charge/discharge direction), and the
sender re-inverts before upload (so the server's existing negation still yields
correct cloud data). Regression for the local HA panel showing a charging
battery as 'discharging' (bilinskij.yaroslav, ha-2ab2f102335d, 2026-07-04)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.svitgrid.battery_sign import BATTERY_CURRENT_FLIPPED
from custom_components.svitgrid.history_upload import fold_buckets
from custom_components.svitgrid.reading_sender import Cadence, drain_once
from custom_components.svitgrid.reading_store import ReadingStore
from custom_components.svitgrid.readings_publisher import _aggregate_samples, build_reading_payload

# --- capture side -----------------------------------------------------------


def test_capture_flips_battery_for_solarman(hass):
    # HA Solarman reports a CHARGING battery as a NEGATIVE value.
    hass.states.async_set("sensor.batt_power", "-800", {})
    payload = build_reading_payload(
        hass=hass,
        inverter_id="ha-x",
        entity_map={"batteryPower": "sensor.batt_power"},
        discharge_positive=True,
    )
    # Stored in Svitgrid convention: charge is POSITIVE → panel shows charging.
    assert payload["batteryPower"] == 800.0


def test_capture_does_not_flip_without_convention(hass):
    hass.states.async_set("sensor.batt_power", "-800", {})
    payload = build_reading_payload(
        hass=hass,
        inverter_id="ha-x",
        entity_map={"batteryPower": "sensor.batt_power"},
        # discharge_positive defaults False (manual / non-solarman inverter)
    )
    assert payload["batteryPower"] == -800.0


# --- send side --------------------------------------------------------------


class _SyncStore(ReadingStore):
    async def skip_aged(self, now_iso, cap_s):
        return self._skip_aged_sync(now_iso, cap_s)

    async def get_sendable(self, now_iso, cap_s, limit):
        return self._get_sendable_sync(now_iso, cap_s, limit)

    async def mark_sent(self, keys):
        return self._mark_sent_sync(keys)

    async def mark_failed(self, keys, now_iso):
        return self._mark_failed_sync(keys, now_iso)

    async def set_lifecycle(self, *a):
        return None


class _FakeClient:
    def __init__(self, response):
        self._response = response
        self.calls = []

    async def push_readings_batch(self, api_key, readings):
        self.calls.append(readings)
        return self._response


@pytest.mark.asyncio
async def test_sender_reinverts_battery_for_solarman(tmp_path):
    store = _SyncStore(None, str(tmp_path / "readings.db"))
    now = "2026-07-04T12:00:00Z"
    # Local store holds Svitgrid convention (charge positive) after capture.
    store._append_sync(
        {"inverterId": "ha-solar", "timestamp": "2026-07-04T10:00:00Z", "batteryPower": 800.0}
    )
    store._append_sync(
        {"inverterId": "ha-manual", "timestamp": "2026-07-04T10:00:01Z", "batteryPower": 800.0}
    )
    client = _FakeClient(
        {
            "results": [
                {"ok": True, "inverterId": "ha-solar"},
                {"ok": True, "inverterId": "ha-manual"},
            ]
        }
    )
    cadence = Cadence(interval_s=10)

    sent = await drain_once(
        store=store,
        api_client=client,
        api_key="k",
        now_iso=now,
        cadence=cadence,
        discharge_positive_ids={"ha-solar"},
    )

    assert sent == 2
    uploaded = {r["inverterId"]: r["batteryPower"] for r in client.calls[0]}
    # Solarman inverter re-inverted to raw discharge-positive for the server.
    assert uploaded["ha-solar"] == -800.0
    # Non-solarman inverter uploaded unchanged.
    assert uploaded["ha-manual"] == 800.0


@pytest.mark.asyncio
async def test_sender_leaves_battery_when_no_solarman_ids(tmp_path):
    store = _SyncStore(None, str(tmp_path / "readings.db"))
    now = "2026-07-04T12:00:00Z"
    store._append_sync(
        {"inverterId": "ha-manual", "timestamp": "2026-07-04T10:00:00Z", "batteryPower": 500.0}
    )
    client = _FakeClient({"results": [{"ok": True, "inverterId": "ha-manual"}]})
    cadence = Cadence(interval_s=10)

    await drain_once(store=store, api_client=client, api_key="k", now_iso=now, cadence=cadence)

    assert client.calls[0][0]["batteryPower"] == 500.0


# --- battery current moves with battery power (svitgrid D-2663) ----------------

_MAP = {"batteryPower": "sensor.batt_power", "batteryCurrent": "sensor.batt_current"}


def _relay_row(hass, power="-600", current="-11.54"):
    hass.states.async_set("sensor.batt_power", power, {})
    hass.states.async_set("sensor.batt_current", current, {})
    return build_reading_payload(
        hass=hass, inverter_id="ha-solar", entity_map=_MAP, discharge_positive=True
    )


async def _send(tmp_path, row, flip_ids=frozenset({"ha-solar"})):
    store = _SyncStore(None, str(tmp_path / "readings.db"))
    store._append_sync({**row, "inverterId": "ha-solar", "timestamp": "2026-07-04T10:00:00Z"})
    client = _FakeClient({"results": [{"ok": True, "inverterId": "ha-solar"}]})
    await drain_once(
        store=store,
        api_client=client,
        api_key="k",
        now_iso="2026-07-04T12:00:00Z",
        cadence=Cadence(interval_s=10),
        discharge_positive_ids=set(flip_ids),
    )
    return client.calls[0][0]


def test_capture_stores_current_charge_positive(hass):
    row = _relay_row(hass)
    assert (row["batteryPower"], row["batteryCurrent"]) == (600.0, 11.54)


async def test_relay_row_reaches_the_cloud_with_the_sources_signs(hass, tmp_path):
    sent = await _send(tmp_path, _relay_row(hass))
    # The cloud's home_assistant_solarman hook negates both.
    assert (sent["batteryPower"], sent["batteryCurrent"]) == (-600.0, -11.54)
    assert BATTERY_CURRENT_FLIPPED not in sent


async def test_aggregated_relay_row_reaches_the_cloud_with_the_sources_signs(hass, tmp_path):
    agg = _aggregate_samples([_relay_row(hass), _relay_row(hass, "-800", "unavailable")], 120)
    assert (agg["batteryPower"], agg["batteryCurrent"]) == (700.0, 11.54)
    sent = await _send(tmp_path, agg)
    assert (sent["batteryPower"], sent["batteryCurrent"]) == (-700.0, -11.54)
    assert BATTERY_CURRENT_FLIPPED not in sent


async def test_unflipped_current_is_sent_as_stored(tmp_path):
    # A native-harvest row (power charge-positive, current raw; svitgrid
    # D-2316), and a relay row stored before this fix, have the same shape.
    sent = await _send(tmp_path, {"batteryPower": -600.0, "batteryCurrent": 11.54})
    assert (sent["batteryPower"], sent["batteryCurrent"]) == (600.0, 11.54)


async def test_row_outside_the_flip_set_sends_the_sources_current_and_loses_the_marker(
    hass, tmp_path
):
    # A marked current always goes back to the source's sign, as the history
    # upload does: a native-harvest row of an inverter with no Solarman preset
    # carries the marker too (svitgrid D-2950).
    sent = await _send(tmp_path, _relay_row(hass), flip_ids=())
    assert (sent["batteryPower"], sent["batteryCurrent"]) == (600.0, -11.54)
    assert BATTERY_CURRENT_FLIPPED not in sent


def test_history_upload_sends_current_raw_as_the_import_expects(hass):
    # The cloud's import keeps battery power and flips battery current of an
    # add-on's Solarman bucket (history-import.ts, svitgrid D-2316). One bucket
    # can hold rows from both sides of the upgrade.
    relay = {**_relay_row(hass), "timestamp": "2026-07-04T10:00:00Z"}
    legacy = {
        "timestamp": "2026-07-04T10:01:00Z",
        "batteryPower": 600.0,
        "batteryCurrent": -11.54,
    }
    [bucket] = fold_buckets(
        [relay, legacy],
        datetime(2026, 7, 4, 10, tzinfo=UTC),
        datetime(2026, 7, 4, 10, 5, tzinfo=UTC),
    )
    assert (bucket["batteryPower"], bucket["batteryCurrent"]) == (600.0, -11.54)
    assert BATTERY_CURRENT_FLIPPED not in bucket
    assert relay["batteryCurrent"] == 11.54  # never mutates the stored payload
