"""A native-harvest row stores battery current in the sign of battery power
(svitgrid D-2950), and the cloud still receives the current it did before:
the register's own sign, on the live send and on the history upload."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from custom_components.svitgrid.battery_sign import BATTERY_CURRENT_FLIPPED
from custom_components.svitgrid.harvest import engine as eng
from custom_components.svitgrid.harvest.register_spec import RegisterSpec
from custom_components.svitgrid.history_upload import fold_buckets
from custom_components.svitgrid.reading_sender import Cadence, drain_once
from custom_components.svitgrid.reading_store import ReadingStore


def _spec(discharge_positive: bool) -> RegisterSpec:
    return RegisterSpec.from_dict(
        {
            "modelId": "deye_sg04lp3",
            "version": 1,
            "protocol": "solarman_v5",
            "port": 8899,
            "defaultSlaveId": 1,
            "flags": {"batteryPositiveIsDischarge": discharge_positive},
            "reads": [
                {"field": "batterySoc", "address": 588},
                {"field": "batteryPower", "address": 590, "signed": True},
                {"field": "batteryVoltage", "address": 587, "scale": 0.01},
                {"field": "batteryCurrent", "address": 591, "signed": True, "scale": 0.01},
                {"field": "gridPower", "address": 625, "signed": True},
                {"field": "loadPower", "address": 653},
                {"field": "pv1Power", "address": 672},
            ],
            "derivations": [
                {
                    "field": "batteryPower",
                    "op": "builtin",
                    "builtin": "battery_sign_normalize",
                    "inputs": ["batteryPower"],
                },
                {"field": "totalPvPower", "op": "sum", "inputs": ["pv1Power"]},
            ],
            "writes": [],
        }
    )


# Discharging 1500 W at 28.68 A, in a discharge-positive register.
_RAW = {1: {588: 78, 590: 1500, 587: 5230, 591: 2868, 625: 0, 653: 1800, 672: 300}}


async def _poll(hass, monkeypatch, discharge_positive: bool) -> dict:
    monkeypatch.setattr(eng, "read_raw", AsyncMock(return_value=_RAW))
    store = type("S", (), {"append": AsyncMock()})()
    await eng.poll_once(
        hass=hass,
        spec=_spec(discharge_positive),
        cfg={},
        inverter_id="inv-1",
        store=store,
    )
    store.append.assert_awaited_once()
    return store.append.await_args.args[0]


class _SyncStore(ReadingStore):
    async def skip_aged(self, now_iso, cap_s):
        return self._skip_aged_sync(now_iso, cap_s)

    async def get_sendable(self, now_iso, cap_s, limit):
        return self._get_sendable_sync(now_iso, cap_s, limit)

    async def mark_sent(self, keys):
        return self._mark_sent_sync(keys)

    async def mark_failed(self, keys, now_iso):
        return self._mark_failed_sync(keys, now_iso)


class _FakeClient:
    def __init__(self):
        self.calls = []

    async def push_readings_batch(self, api_key, readings):
        self.calls.append(readings)
        return {"results": [{"ok": True, "inverterId": "inv-1"}]}


async def _send(tmp_path, row: dict, flip_ids) -> dict:
    store = _SyncStore(None, str(tmp_path / "readings.db"))
    store._append_sync({**row, "timestamp": "2026-07-04T10:00:00Z"})
    client = _FakeClient()
    await drain_once(
        store=store,
        api_client=client,
        api_key="k",
        now_iso="2026-07-04T12:00:00Z",
        cadence=Cadence(interval_s=10),
        discharge_positive_ids=set(flip_ids),
    )
    return client.calls[0][0]


@pytest.mark.asyncio
async def test_native_row_stores_current_in_the_sign_of_power(hass, monkeypatch):
    row = await _poll(hass, monkeypatch, discharge_positive=True)
    assert row["batteryPower"] == -1500.0
    assert row["batteryCurrent"] == pytest.approx(-28.68)
    assert row[BATTERY_CURRENT_FLIPPED] is True


@pytest.mark.asyncio
async def test_charge_positive_spec_keeps_its_current_unmarked(hass, monkeypatch):
    row = await _poll(hass, monkeypatch, discharge_positive=False)
    assert row["batteryPower"] == 1500.0
    assert row["batteryCurrent"] == pytest.approx(28.68)
    assert BATTERY_CURRENT_FLIPPED not in row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flip_ids", "power"),
    [
        # A native inverter added from a Solarman preset: the sender re-inverts power.
        ({"inv-1"}, 1500.0),
        # A native inverter with no Solarman preset: power goes as stored.
        (set(), -1500.0),
    ],
)
async def test_native_row_uploads_the_registers_current(
    hass, monkeypatch, tmp_path, flip_ids, power
):
    row = await _poll(hass, monkeypatch, discharge_positive=True)
    sent = await _send(tmp_path, row, flip_ids)
    assert sent["batteryPower"] == power
    assert sent["batteryCurrent"] == pytest.approx(28.68)
    assert BATTERY_CURRENT_FLIPPED not in sent


@pytest.mark.asyncio
async def test_native_row_history_upload_sends_the_registers_current(hass, monkeypatch):
    row = await _poll(hass, monkeypatch, discharge_positive=True)
    [bucket] = fold_buckets(
        [{**row, "timestamp": "2026-07-04T10:00:00Z"}],
        datetime(2026, 7, 4, 10, tzinfo=UTC),
        datetime(2026, 7, 4, 10, 5, tzinfo=UTC),
    )
    assert bucket["batteryPower"] == -1500.0
    assert bucket["batteryCurrent"] == pytest.approx(28.68)
    assert BATTERY_CURRENT_FLIPPED not in bucket
