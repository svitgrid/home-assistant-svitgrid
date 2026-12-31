"""Readings of an Anern SPI through its Wi-Fi stick (svitgrid D-3743).

The fields are those that the phone posts for the same frames
(`spi_stick_reader_test.dart`). One thing differs: without a BMS the phone posts
a battery power of 0 with a mark. Here the 0 is added when the reading is sent,
so that no page of this Home Assistant shows it.
"""

import asyncio
import json
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at.harvest import poll_once
from custom_components.svitgrid.eybond_at.session import Pi30Unanswered
from custom_components.svitgrid.eybond_at.spi_reader import SpiStickReader
from custom_components.svitgrid.mqtt_control import MqttControlState
from custom_components.svitgrid.reading_sender import Cadence, drain_once

from .eybond_bench import AnenjiStick, run_bench
from .eybond_pi30_stick import PN, SPI_PN, SpiStick
from .test_eybond_at_pi30_reader import DAY, Store, answering, loop_over
from .test_eybond_at_spi_stick import with_session
from .test_reading_sender import _FakeClient, _store

pytestmark = pytest.mark.usefixtures("socket_enabled")

FRAMES = json.loads((Path(__file__).parent / "fixtures" / "spi_frames.json").read_text())
CYCLE = ["Q1", "RH", "RB", "solar"]
RECORDED = {
    "pvPower": 730,
    "pvVoltage1": 108.0,
    "batteryPower": 176,
    "batteryCurrent": 3.3,
    "batterySoc": 81,
    "batteryVoltage": 53.4,
    "batteryTemperature": 25.0,
    "inverterTemperature": 36.5,
    "gridVoltage": 238.0,
    "mainsPresent": True,
}
WITHOUT_BMS = {
    "pvPower": 730,
    "pvVoltage1": 108.0,
    "batteryPowerMeasured": False,
    "batteryVoltage": 53.4,
    "inverterTemperature": 36.5,
    "gridVoltage": 238.0,
    "mainsPresent": True,
}


def with_sum(frame: bytes) -> bytes:
    return frame + bytes([sum(frame[2:]) & 0xFF])


# The recorded frame with no volts and no watts, in the mode of the night.
NIGHT = with_sum(bytes.fromhex("aabb020000000000021601430000020001" + "02be00"))


def readings(stick, times=1):
    got = []

    async def scenario(_bench, session):
        for _ in range(times):
            got.append(await SpiStickReader(session).read())

    with_session(scenario, stick)
    return [r if r is None else r.values for r in got]


def changed(**replies):
    stick = SpiStick()
    stick.replies |= replies
    return stick


def test_a_reading_has_the_sun_the_battery_and_the_grid_voltage_and_no_guess():
    stick = SpiStick()
    assert readings(stick) == [RECORDED]
    assert stick.asked == CYCLE


def test_without_the_bms_only_the_voltage_of_the_battery_is_known():
    assert readings(SpiStick(bms=False)) == [WITHOUT_BMS]


def test_a_current_that_the_unit_does_not_vouch_for_is_left_out():
    (reading,) = readings(changed(RH=b"\x01" + bytes(28) + b"\r"))
    assert reading == {
        k: v for k, v in RECORDED.items() if k not in ("batteryPower", "batteryCurrent")
    } | {"batteryPowerMeasured": False}


@pytest.mark.parametrize("case", FRAMES["battery_temperature"], ids=lambda c: c["what"])
def test_a_battery_temperature_that_no_battery_has_is_left_out(case):
    (reading,) = readings(changed(RB=bytes.fromhex(case["reply"])[8:]))
    wanted = {k: v for k, v in RECORDED.items() if k != "batteryTemperature"}
    if case["cellTemperature"] is not None:
        wanted["batteryTemperature"] = case["cellTemperature"]
    assert reading == wanted


@pytest.mark.parametrize("trap", FRAMES["header_trap"], ids=lambda t: t["what"])
def test_a_solar_reply_that_reads_as_a_header(trap):
    got = readings(changed(solar=bytes.fromhex(trap["reply"])), times=2)
    assert [r["pvPower"] for r in got] == [trap["watts"]] * 2


def test_a_reading_that_misses_the_solar_controller_is_none():
    stick = changed(solar=bytes.fromhex("4e414b0d0a"))
    assert readings(stick) == [None]
    assert stick.asked == [*CYCLE, "solar"]


@pytest.mark.parametrize("command", CYCLE)
def test_a_broken_reply_is_asked_for_once_more(command):
    stick = SpiStick()

    async def scenario(_bench, session):
        stick.break_next.add(command)
        assert (await SpiStickReader(session).read()).values == RECORDED

    with_session(scenario, stick)
    at = CYCLE.index(command)
    assert stick.asked == [*CYCLE[: at + 1], *CYCLE[at:]]


@pytest.mark.parametrize("command", CYCLE)
def test_a_reply_that_is_broken_twice_gives_no_reading(command):
    good = SpiStick().replies[command]
    stick = changed(**{command: good[:-3] + bytes([good[-3] ^ 1]) + good[-2:]})
    assert readings(stick) == [None]


def test_an_inverter_that_goes_silent_is_not_asked_again():
    stick = changed(RB=None)

    async def scenario(_bench, session):
        with pytest.raises(Pi30Unanswered):
            await SpiStickReader(session).read()

    with_session(scenario, stick)
    assert stick.asked == CYCLE[:3]


def polled(stick):
    store = Store()

    async def scenario(_bench, session):
        await poll_once(reader=SpiStickReader(session), inverter_id="spi", store=store)

    with_session(scenario, stick)
    return store.readings


def test_a_night_without_the_bms_is_a_reading():
    stick = SpiStick(bms=False)
    stick.replies["solar"] = NIGHT
    ((payload, _measured),) = polled(stick)
    assert (payload["pvPower"], payload["batteryVoltage"]) == (0, 53.4)
    assert "pvVoltage1" not in payload


@pytest.mark.parametrize("stick", [SpiStick, lambda: SpiStick(bms=False)], ids=["BMS", "no BMS"])
def test_what_is_not_measured_is_not_in_the_row(stick):
    ((payload, measured),) = polled(stick())
    absent = {"gridPower", "loadPower", "gridFrequency", "dailyPvEnergy"}
    if payload.get("batteryPowerMeasured") is False:
        absent |= {"batteryPower", "batterySoc", "batteryCurrent", "batteryTemperature"}
    assert not absent & (set(payload) | measured)


# ── sent ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mqtt", [False, True], ids=["http", "mqtt"])
async def test_the_cloud_gets_the_zero_and_the_mark(tmp_path, mqtt):
    """The API wants a number, and drops it when it reads the mark."""
    store, sent = _store(tmp_path), []
    row = {"inverterId": "spi", "timestamp": "2026-12-30T10:00:00Z", **WITHOUT_BMS}
    store._append_sync(row)

    class Publisher:
        async def ensure_connected(self):
            return True

        async def publish_and_wait(self, payload):
            sent.append(json.loads(payload))
            return True

    client = _FakeClient({"results": [{"ok": True, "inverterId": "spi"}]})
    control = MqttControlState()
    control.mqtt_primary = control.bootstrapped = mqtt
    await drain_once(
        store=store,
        api_client=client,
        api_key="k",
        now_iso="2026-12-30T10:00:10Z",
        cadence=Cadence(interval_s=10),
        control=control,
        publisher=Publisher() if mqtt else None,
    )
    ((reading,),) = [sent] if mqtt else client.calls
    assert reading == row | {"batteryPower": 0}
    (stored,) = [r["payload"] for r in store._live_snapshot_sync()]
    assert "batteryPower" not in stored


# ── the harvest loop ──────────────────────────────────────────────────────


def test_the_loop_reads_an_spi_and_its_neighbours_each_in_its_own_way():
    spi = SpiStick("spi", "10.0.0.12")
    evo, anenji = answering(DAY, address="10.0.0.9"), AnenjiStick(address="10.0.0.10")
    stores = {name: Store() for name in ("spi", "evo", "anenji")}
    config = {
        "expected_collectors": 3,
        "expected_pns": (SPI_PN, PN),
        "expected_serials": ("99432604107106",),
    }

    async def run(bench):
        loop_over(
            bench, stores["spi"], collector_pn=SPI_PN, model_id="anern_spi", inverter_id="spi"
        )
        loop_over(
            bench, stores["evo"], collector_pn=PN, model_id="anern_evo_6200", inverter_id="evo"
        )
        loop_over(bench, stores["anenji"], inverter_serial="99432604107106", inverter_id="anenji")
        await bench.until(lambda: all(s.readings for s in stores.values()), 90)

    run_bench([spi, evo, anenji], run, **config)
    assert stores["spi"].readings[0][0]["pvPower"] == 730
    assert stores["evo"].readings[0][0]["pvPower"] == 285
    assert "MD" not in evo.asked


@pytest.mark.parametrize(
    ("stick", "model_id", "pn"),
    [
        (lambda: SpiStick(), "anern_evo_6200", SPI_PN),
        (lambda: answering(DAY), "anern_spi", PN),
    ],
    ids=["an SPI behind the stick of an EVO", "an EVO behind the stick of an SPI"],
)
def test_another_kind_of_inverter_behind_the_stick_is_not_read(stick, model_id, pn):
    store, stick = Store(), stick()

    async def run(bench):
        loop_over(bench, store, collector_pn=pn, model_id=model_id, inverter_id="i")
        await asyncio.sleep(120)

    run_bench([stick], run, expected_collectors=1, expected_pns=(pn,))
    assert store.readings == []
    assert not {"QPIGS", "Q1"} & set(stick.asked)
