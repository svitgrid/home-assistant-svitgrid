"""Readings of an Anern EVO through its Wi-Fi stick (svitgrid D-3743).

Held to the files that the phone and the ED board are held to.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.svitgrid.eybond_at.harvest import poll_once, run_eybond_harvest_loop
from custom_components.svitgrid.eybond_at.pi30_reader import (
    PI30_MODELS,
    Pi30StickReader,
    decode_qmod,
    decode_qpigs,
    rated_battery_volts,
)
from custom_components.svitgrid.eybond_at.session import (
    Pi30Garbled,
    Pi30Refused,
    Pi30Unanswered,
)

from .eybond_bench import AnenjiStick, run_bench
from .eybond_pi30_stick import PN, Pi30Stick

pytestmark = pytest.mark.usefixtures("socket_enabled")

FIXTURES = Path(__file__).parent / "fixtures"
VECTORS = json.loads((FIXTURES / "pi30_qpigs_vectors.json").read_text())
HELD = json.loads((FIXTURES / "anern_held_values.json").read_text())
DAY = next(v for v in VECTORS["qpigs"] if v["name"] == "em554a_off_grid_measured")
NIGHT = next(v for v in VECTORS["qpigs"] if v["name"] == "synthetic_discharge")
NO_SOC = next(v for v in VECTORS["qpigs"] if v["name"] == "synthetic_zero_soc")


@pytest.mark.parametrize("vector", VECTORS["qpigs"], ids=lambda v: v["name"])
def test_qpigs_gives_the_reading_that_the_phone_posts(vector):
    fields = decode_qpigs(vector["payload"], vector["qmod"])
    if vector["expected"] is None:
        assert fields is None
        return
    assert set(fields) == set(vector["expected"])
    for key, value in vector["expected"].items():
        assert fields[key] == (pytest.approx(value, abs=0.001) if type(value) is float else value)


@pytest.mark.parametrize("vector", VECTORS["qmod"], ids=lambda v: v["name"])
def test_qmod_is_one_capital_letter(vector):
    assert decode_qmod(vector["payload"]) == vector["mode"]


@pytest.mark.parametrize("token", ["nan", "inf", "0x10", "1e3", "٥0", "", "1_0"])
def test_a_field_that_is_no_plain_number_refuses_the_frame(token):
    fields = DAY["payload"].split(" ")
    fields[5] = token or "-"
    assert decode_qpigs(" ".join(fields)) is None


@pytest.mark.parametrize("unit", HELD["units"], ids=lambda u: u["name"])
def test_the_rated_battery_tells_the_two_models_apart(unit):
    assert rated_battery_volts(unit["qpiri"]) == PI30_MODELS[unit["modelId"]]


@pytest.mark.parametrize("reply", ["", "230.0 27.0", "1 2 3 4 5 6 7 nan", "1 2 3 4 5 6 7 0.0"])
def test_a_rating_that_cannot_be_read_is_unknown(reply):
    assert rated_battery_volts(reply) is None


class Line:
    """Answers each command from a list, in turn. An exception is raised."""

    def __init__(self, **replies):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.asked = []

    async def pi30_command(self, command, timeout_s=None):
        self.asked.append(command)
        reply = self.replies[command].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class Store:
    def __init__(self):
        self.readings = []

    async def append(self, payload, *, measured_fields):
        self.readings.append((payload, measured_fields))


def one_poll(line):
    store = Store()
    # Not `asyncio.run`: it leaves the thread without the loop that others use.
    loop = asyncio.new_event_loop()
    poll = poll_once(reader=Pi30StickReader(line), inverter_id="inv", store=store)
    try:
        loop.run_until_complete(poll)
    finally:
        loop.close()
    return store.readings


ENVELOPE = {"inverterId", "timestamp", "source"}


@pytest.mark.parametrize("vector", [DAY, NIGHT, NO_SOC], ids=lambda v: v["name"])
def test_the_stored_reading_has_the_phones_fields_and_no_other(vector):
    line = Line(QPIGS=[vector["payload"]], QMOD=[vector["qmod"]])
    [(payload, _)] = one_poll(line)
    assert set(payload) - ENVELOPE == set(vector["expected"])
    assert payload["pvPower"] == vector["expected"]["pvPower"]
    assert line.asked == ["QPIGS", "QMOD"]


def test_no_entity_is_made_for_what_an_evo_never_sends():
    """The per-string powers are posted as zeros, as the phone does. As a
    sensor that zero would look like a dead string."""
    [(payload, measured)] = one_poll(Line(QPIGS=[DAY["payload"]], QMOD=["B"]))
    assert payload["pvPower1"] == payload["pvPower2"] == 0
    assert not measured & {"pvPower1", "pvPower2", "gridPower"}
    assert {"pvPower", "loadPower", "batterySoc", "pvVoltage1", "pvCurrent1"} <= measured


@pytest.mark.parametrize("bad", [Pi30Refused("NAK"), Pi30Garbled("crc"), "230.0 50.0"])
def test_a_refused_or_short_qpigs_is_asked_once_more(bad):
    line = Line(QPIGS=[bad, DAY["payload"]], QMOD=["B"])
    assert len(one_poll(line)) == 1
    assert line.asked == ["QPIGS", "QPIGS", "QMOD"]


def test_a_qpigs_refused_twice_posts_nothing_and_asks_no_more():
    line = Line(QPIGS=[Pi30Refused("NAK"), "230.0 50.0"], QMOD=["B"])
    assert one_poll(line) == []
    assert line.asked == ["QPIGS", "QPIGS"]


@pytest.mark.parametrize("bad", [Pi30Refused("NAK"), Pi30Garbled("crc")])
def test_a_refused_qmod_leaves_the_mode_out_and_the_reading_stands(bad):
    [(payload, _)] = one_poll(Line(QPIGS=[DAY["payload"]], QMOD=[bad]))
    assert "pi30Mode" not in payload and "gridVoltage" not in payload
    assert payload["pvPower"] == 285


@pytest.mark.parametrize(
    "replies",
    [
        {"QPIGS": [Pi30Unanswered("gone"), DAY["payload"]]},
        {"QPIGS": [DAY["payload"]], "QMOD": [Pi30Unanswered("gone")]},
    ],
)
def test_a_stick_that_stops_answering_is_not_asked_again(replies):
    line = Line(**replies)
    with pytest.raises(Pi30Unanswered):
        one_poll(line)
    assert line.asked == list(replies)


def loop_over(bench, store, *, sleep=asyncio.sleep, **route):
    return asyncio.ensure_future(
        run_eybond_harvest_loop(
            hass=SimpleNamespace(is_stopping=False),
            hub=bench.hub,
            store=store,
            cadence=SimpleNamespace(interval_s=60),
            sleep=sleep,
            **route,
        )
    )


def answering(vector, **kw):
    stick = Pi30Stick(**kw)
    stick.replies |= {"QPIGS": vector["payload"], "QMOD": vector["qmod"]}
    return stick


class TestTheHarvestLoop:
    BOTH = {
        "expected_collectors": 2,
        "expected_pns": (PN,),
        "expected_serials": ("99432604107106",),
    }

    @pytest.mark.parametrize("binary", [True, False])
    def test_an_anern_and_an_anenji_behind_one_address_keep_their_own_readings(self, binary):
        anern, anenji = answering(DAY, binary=binary), AnenjiStick()
        ours, theirs = Store(), Store()

        async def run(bench):
            loop_over(bench, ours, collector_pn=PN, inverter_id="anern")
            loop_over(bench, theirs, inverter_serial=anenji.serial, inverter_id="anenji")
            await bench.until(lambda: len(ours.readings) > 1 and len(theirs.readings) > 1)

        run_bench([anern, anenji], run, **self.BOTH)
        assert {p["inverterId"] for p, _ in ours.readings} == {"anern"}
        assert all(p["pvPower"] == 285 and p["pi30Mode"] == "B" for p, _ in ours.readings)
        assert {p["inverterId"] for p, _ in theirs.readings} == {"anenji"}
        assert not any("pi30Mode" in p for p, _ in theirs.readings)

    def test_a_dead_stick_gives_no_reading_and_the_next_one_comes_from_its_new_connection(self):
        anern, store = answering(DAY), Store()

        async def run(bench):
            loop_over(bench, store, collector_pn=PN, inverter_id="anern")
            await bench.until(lambda: store.readings)
            anern.lose_power()
            await asyncio.sleep(200)
            before = len(store.readings)
            anern.return_from_power_loss()
            await bench.until(lambda: len(store.readings) > before, 120)
            assert before <= 2

        run_bench([anern], run, expected_collectors=1, expected_pns=(PN,))
        assert all(p["pvPower"] == 285 for p, _ in store.readings)
