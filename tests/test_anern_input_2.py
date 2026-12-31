"""The second solar input of an Anern EVO-8200 and EVO-10200 (svitgrid D-3743).

The phone, the ED board and this integration replay `anern_input_2.json`.
"""

import asyncio
import itertools
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.svitgrid.executors.pi30_rule_executor import Pi30RuleExecutor
from custom_components.svitgrid.executors.pi30_stick_executor import SnapshotFailed
from custom_components.svitgrid.eybond_at import anern_input_2 as input_2
from custom_components.svitgrid.eybond_at import harvest, read_now
from custom_components.svitgrid.eybond_at import setup as eybond_setup
from custom_components.svitgrid.eybond_at.modbus_rtu import crc16
from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming
from custom_components.svitgrid.eybond_at.pi30_reader import Pi30StickReader
from custom_components.svitgrid.eybond_at.session import (
    Pi30Garbled,
    Pi30NotSent,
    Pi30Unanswered,
    TransactionFailed,
)
from custom_components.svitgrid.history_upload import fold_buckets
from custom_components.svitgrid.reading_sender import Cadence, drain_once
from custom_components.svitgrid.reading_store import ReadingStore
from custom_components.svitgrid.rollup import aggregate
from custom_components.svitgrid.telegram.strings import sweep_inverter

from .eybond_bench import run_bench
from .eybond_pi30_stick import PN, QPIRI_6200, AnernStick
from .test_anern_rule_vectors import INVERTER, store_at
from .test_anern_rules import NOW, Clock, current, profile, volts
from .test_eybond_at_pi30_settings import with_fields
from .test_poll_byte_log import ANERN_AT, ANERN_BINARY, QPIGS, log_of

pytestmark = pytest.mark.usefixtures("socket_enabled")

SHARED = json.loads((Path(__file__).parent / "fixtures" / "anern_input_2.json").read_text())
ASKED = "050311d30002314a"
SUN = bytes.fromhex("050304340c9c041903")  # 312.4 V, 1180 W
NIGHT = bytes.fromhex("050304b8010400c853")  # 44.0 V, 4 W
ZEROS = bytes.fromhex("05030400000000bff3")
QPIGS_W = 453  # solar input 1 in QPIGS


# ── the state from poll to poll ────────────────────────────────────────────


@pytest.mark.parametrize("scenario", SHARED["scenarios"], ids=lambda s: s["name"])
def test_a_shared_scenario(scenario):
    unit = input_2.SolarInput2(scenario.get("model", "anern_evo_8200"))
    unit.interval_s = 30
    for poll in scenario["polls"]:
        now = poll["atMs"] / 1000
        assert unit.is_due(now) is poll["ask"], poll
        if poll["ask"]:
            unit.note(bytes.fromhex(poll["reply"]) if poll["reply"] else None, now)
        assert unit.value_at(now) == (
            (poll["post"]["volts"], poll["post"]["watts"]) if poll["post"] else None
        ), poll
        assert unit.missing_at(now) == poll.get("missing"), poll
        if scenario.get("logs"):
            assert unit.news() == poll.get("log"), poll


def test_the_field_and_its_values_are_the_shared_ones():
    assert input_2.MISSING_FIELD == SHARED["missing"]["field"] == "pvInput2Missing"
    assert sorted(input_2.MISSING) == sorted(SHARED["missing"]["values"])


def test_the_reason_after_text_and_after_a_change_of_the_stick():
    unit = unit_8200()
    unit.note(ZEROS, 0)
    unit.not_asked()
    assert unit.missing_at(1) == "not_asked"
    unit.note(None, 300)
    assert unit.missing_at(300) == "no_answer"
    unit.note(SUN, 600)
    unit.not_asked()
    # The held value is posted, so nothing is missing yet.
    assert unit.missing_at(720) is None
    assert unit.missing_at(720.1) == "not_asked"


def test_a_value_that_runs_out_with_no_lost_answer_has_no_reason():
    """Writes kept each question back: nobody knows why input 2 is missing."""
    unit = unit_8200()
    assert unit.missing_at(0) is None
    unit.note(ZEROS, 0)
    unit.note(SUN, 300)
    assert (unit.value_at(421), unit.missing_at(421)) == (None, None)


def test_the_question_and_who_gets_it():
    assert input_2.REQUEST.hex() == SHARED["request"] == ASKED
    assert sorted(input_2.MODELS) == sorted(SHARED["models"])
    assert not input_2.MODELS & set(SHARED["neverAsked"])


def with_crc(body: bytes) -> bytes:
    return body + crc16(body).to_bytes(2, "little")


@pytest.mark.parametrize(
    "reply",
    [
        b"",
        SUN[:-1],
        SUN + b"\0",
        with_crc(b"\x01" + SUN[1:7]),
        with_crc(b"\x05\x04" + SUN[2:7]),
        with_crc(b"\x05\x03\x05" + SUN[3:7]),
        SUN[:7] + SUN[:6:-1],
    ],
    ids=["empty", "cut", "longer", "slave", "function", "count", "checksum order"],
)
def test_no_other_frame_is_an_answer(reply):
    assert input_2.decode(SUN) == (312.4, 1180)
    assert input_2.decode(reply) is None


@pytest.mark.parametrize("interval_s", [120, 300, 900, 1800])
def test_one_missed_poll_keeps_the_value_and_the_second_does_not(interval_s):
    """Whatever the interval, with a poll that comes some seconds late."""
    unit = input_2.SolarInput2("anern_evo_8200")
    unit.interval_s = interval_s
    unit.note(SUN, 0)
    unit.note(None, interval_s + 5)
    assert unit.value_at(interval_s + 5) == (312.4, 1180)
    assert unit.value_at(interval_s + 60) == (312.4, 1180)
    assert unit.value_at(interval_s + 60.1) is None
    unit.note(None, 2 * interval_s + 10)
    assert unit.value_at(2 * interval_s + 10) is None


def test_the_wait_that_was_under_way_decides_and_not_a_later_interval():
    unit = input_2.SolarInput2("anern_evo_8200")
    unit.interval_s = 300
    unit.note(SUN, 0)
    unit.interval_s = 30
    unit.note(None, 301)
    assert unit.value_at(301) == (312.4, 1180)


# ── one poll ───────────────────────────────────────────────────────────────


class Line:
    """A session that answers from `replies`. An exception there is raised."""

    framing = CollectorFraming.BINARY
    answer_timeout_ms = 3000
    collector_pn = PN

    def __init__(self, reply=SUN, qmod="B"):
        self.replies = {"QPIGS": QPIGS, "QMOD": qmod, ASKED: reply}
        self.asked = []

    def _answer(self, what):
        self.asked.append(what)
        reply = self.replies[what]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def pi30_command(self, command):
        return self._answer(command)

    async def forward_rtu(self, frame, timeout_s=None, *, turn_s=None, after_late=False):
        assert 0 < timeout_s <= 8 and turn_s is not None
        return self._answer(frame.hex())


def one_poll(line, unit, writes=None):
    loop = asyncio.new_event_loop()
    try:
        reader = Pi30StickReader(line, unit, writes=lambda: writes)
        return loop.run_until_complete(reader.read())
    finally:
        loop.close()


def unit_8200():
    return input_2.SolarInput2("anern_evo_8200")


def test_the_powers_of_both_inputs_are_added_up():
    line = Line()
    reading = one_poll(line, unit_8200())
    assert line.asked == ["QPIGS", "QMOD", ASKED]
    v = reading.values
    assert (v["pvPower1"], v["pvPower2"]) == (QPIGS_W, 1180)
    assert v["pvPower"] == v["pvChargePower"] == QPIGS_W + 1180
    assert (v["pvVoltage1"], v.get("pvVoltage2")) == (422.1, 312.4)
    assert reading.not_measured == frozenset()
    assert "pvInput2Missing" not in v


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (Pi30Unanswered("silence"), "no_answer"),
        (Pi30Garbled("bad"), "no_answer"),
        (TransactionFailed("gone"), "no_answer"),
        (ZEROS, "zeros"),
        (bytes.fromhex("0583028130"), "no_answer"),
        (b"", "no_answer"),
    ],
)
def test_an_input_that_nobody_read_costs_nothing_else(reply, why):
    line = Line(reply)
    reading = one_poll(line, unit_8200())
    assert line.asked == ["QPIGS", "QMOD", ASKED]  # and only once
    v = reading.values
    assert "pvVoltage2" not in v
    assert v["pvPower"] == v["pvChargePower"] == v["pvPower1"] == QPIGS_W
    # A posted 0 would say that the input was read and gives nothing.
    assert "pvPower2" not in v
    assert v.get("pvInput2Missing") == why
    assert (v["batterySoc"], v["pi30Mode"]) == (94, "B")
    assert reading.not_measured == frozenset()


def test_a_night_before_the_first_sun_posts_no_voltage():
    reading = one_poll(Line(NIGHT), unit_8200())
    assert "pvVoltage2" not in reading.values and reading.values["pvPower2"] == 0
    assert "pvInput2Missing" not in reading.values


def test_a_night_after_sun_posts_its_voltage_with_no_power():
    unit = unit_8200()
    one_poll(Line(SUN), unit)
    v = one_poll(Line(NIGHT), unit).values
    assert (v.get("pvVoltage2"), v["pvPower2"], v["pvPower"]) == (44.0, 0, QPIGS_W)
    assert "pvInput2Missing" not in v


def test_a_text_stick_says_that_nobody_asked():
    line = Line()
    line.framing = CollectorFraming.AT
    v = one_poll(line, unit_8200()).values
    assert line.asked == ["QPIGS", "QMOD"]
    assert (v.get("pvInput2Missing"), "pvPower2" in v) == ("not_asked", False)


def test_a_first_poll_during_a_write_gives_no_reason():
    writes = read_now.WritesUnderWay()
    with writes.running():
        v = one_poll(Line(), unit_8200(), writes).values
    assert "pvPower2" not in v and "pvInput2Missing" not in v


def test_an_inverter_with_one_input_gets_no_new_field():
    v = one_poll(Line(), None).values
    assert "pvInput2Missing" not in v and v["pvPower2"] == 0


# ── on the way to the cloud and to the app ─────────────────────────────────


class ExecHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class Cloud:
    def __init__(self):
        self.got = []

    async def push_readings_batch(self, api_key, readings):
        self.got += readings
        return {"results": [{"ok": True, "inverterId": r["inverterId"]} for r in readings]}


@pytest.mark.parametrize(
    ("reply", "why"), [(ZEROS, "zeros"), (b"", "no_answer"), (None, "not_asked"), (SUN, None)]
)
def test_the_reason_reaches_the_cloud_and_the_app(tmp_path, reply, why):
    """Stored, given to the listeners, shown live, and sent as it was read."""
    line = Line(reply)
    if reply is None:
        line.framing = CollectorFraming.AT
    store, cloud, heard = ReadingStore(ExecHass(), str(tmp_path / "r.db")), Cloud(), []
    store.add_telemetry_listener(heard.append)

    async def run():
        reader = Pi30StickReader(line, unit_8200())
        payload = await harvest.poll_once(reader=reader, inverter_id="inv", store=store)
        [live] = await store.live_snapshot()
        now = payload["timestamp"]
        sent = await drain_once(
            store=store, api_client=cloud, api_key="k", now_iso=now, cadence=Cadence(interval_s=60)
        )
        assert sent == 1
        return [payload, live["payload"], *cloud.got, *heard]

    loop = asyncio.new_event_loop()
    try:
        steps = loop.run_until_complete(run())
    finally:
        loop.close()
    assert [s.get("pvInput2Missing") for s in steps] == [why] * 4
    assert [s.get("pvPower2") for s in steps] == [None if why else 1180] * 4


def test_the_averages_leave_the_reason_out():
    """An hour and a 5-minute bucket hold numbers only."""
    at = datetime(2026, 12, 28, 12, tzinfo=UTC)
    row = one_poll(Line(ZEROS), unit_8200()).values
    assert row.get("pvInput2Missing") == "zeros"
    row |= {"inverterId": "inv", "timestamp": "2026-12-28T12:01:00Z"}
    plain = {k: v for k, v in row.items() if k != "pvInput2Missing"}
    assert aggregate([{"payload": row}]) == aggregate([{"payload": plain}])
    buckets = [fold_buckets([r], at, at + timedelta(minutes=5)) for r in (row, plain)]
    assert buckets[0] and buckets[0] == buckets[1]


@pytest.mark.parametrize("why", ["a write runs", "the line stayed busy"])
def test_a_question_that_never_left_is_no_lost_answer(why, caplog):
    caplog.set_level(logging.INFO)
    unit, writes = unit_8200(), read_now.WritesUnderWay()
    one_poll(Line(), unit)
    caplog.clear()
    line = Line(Pi30NotSent(why))
    if why == "a write runs":
        with writes.running():
            v = one_poll(line, unit, writes).values
        assert line.asked == ["QPIGS", "QMOD"]
    else:
        v = one_poll(line, unit, writes).values
    assert v["pvPower2"] == 1180 and caplog.messages == []
    assert unit.is_due(0)


# ── the harvest loop, byte for byte ────────────────────────────────────────


class TwoInputs(AnernStick):
    """A stick whose inverter answers the question with `second`, if it does."""

    def __init__(self, *, second=SUN, second_after=None, **kw):
        super().__init__(**kw)
        self.replies["QPIGS"] = QPIGS
        self.second, self.second_after = second, second_after

    def received(self, connection, data):
        if data[8:] != input_2.REQUEST or not self.binary:
            return super().received(connection, data)
        self.asked.append("input 2")
        if self.second is not None:
            tid = int.from_bytes(data[:2], "big")
            connection.send(self._frame(tid, 4, self.second), self.second_after)

    @property
    def questions(self):
        return self.asked.count("input 2")


@pytest.mark.parametrize("model", SHARED["models"])
def test_the_question_ends_every_poll(model):
    log, readings = log_of(TwoInputs(), collector_pn=PN, model_id=model)
    pi30 = [what[16:] for _at, what in log if "ff04" in what]
    poll = ["5150494753b7a90d", "514d4f4449c10d", ASKED]
    assert pi30 == ["515049beac0d", "514d4ebb640d", *poll * 3]
    assert readings == 3


@pytest.mark.parametrize("model", [*SHARED["neverAsked"], None])
def test_no_other_model_gets_one_byte_more(model):
    got = log_of(TwoInputs(), collector_pn=PN, model_id=model)
    assert got == (ANERN_BINARY, 3)


@pytest.mark.parametrize("model", SHARED["models"])
def test_a_stick_that_takes_only_text_gets_nothing_and_the_log_says_so_once(model, caplog):
    caplog.set_level(logging.INFO)
    got = log_of(TwoInputs(binary=False), collector_pn=PN, model_id=model)
    assert got == (ANERN_AT, 2)
    assert news(caplog) == ["not asked: this stick takes only text"]


def news(caplog):
    mark = "solar input 2: "
    return [m.split(mark)[1] for m in caplog.messages if mark in m]


def polls(stick, scenario, *, interval_s=300, model="anern_evo_8200", trigger=None):
    """The values of each reading that the loop stored during `scenario`."""
    stored = []
    cadence = SimpleNamespace(interval_s=interval_s)

    class Store:
        async def append(self, payload, *, measured_fields):
            stored.append(payload)

    async def run(bench):
        loop = asyncio.get_running_loop()
        clock = SimpleNamespace(monotonic=loop.time)
        with patch.object(harvest, "time", clock), patch.object(read_now, "time", clock):
            task = asyncio.ensure_future(
                harvest.run_eybond_harvest_loop(
                    hass=SimpleNamespace(is_stopping=False),
                    hub=bench.hub,
                    store=Store(),
                    cadence=cadence,
                    inverter_id="inv",
                    collector_pn=PN,
                    model_id=model,
                    read_now=trigger,
                )
            )
            await bench.until(lambda: stored)
            bench.cadence = cadence
            await scenario(bench, stored)
            assert not task.done()
            task.cancel()

    run_bench([stick], run, expected_collectors=1, expected_pns=(PN,))
    return stored


@pytest.mark.parametrize("interval_s", [60, 300, 900])
def test_the_loss_shows_from_the_second_missed_poll(interval_s, caplog):
    caplog.set_level(logging.INFO)
    stick = TwoInputs()

    async def scenario(bench, stored):
        stick.second = None
        await bench.until(lambda: len(stored) == 3, 3 * interval_s)
        stick.second = SUN
        await bench.until(lambda: stored[-1].get("pvPower2") and len(stored) > 3, 9 * interval_s)

    stored = polls(stick, scenario, interval_s=interval_s)
    assert [r.get("pvPower2") for r in stored[:3]] == [1180, 1180, None]
    assert [r.get("pvVoltage2") for r in stored[:3]] == [312.4, 312.4, None]
    assert [r.get("pvInput2Missing") for r in stored[:3]] == [None, None, "no_answer"]
    assert "pvInput2Missing" not in stored[-1]
    assert [r["pvPower"] for r in stored[:3]] == [QPIGS_W + 1180, QPIGS_W + 1180, QPIGS_W]
    assert news(caplog) == [
        f"312.4 V, 1180 W ({SUN.hex()})",
        "no answer",
        "no answer; asked again in 5 min",
        f"312.4 V, 1180 W ({SUN.hex()})",
    ]


def test_at_5_minutes_between_polls_a_lost_input_is_asked_on_each():
    stick = TwoInputs()

    async def scenario(bench, stored):
        stick.second = None
        await bench.until(lambda: len(stored) == 7, 3000)

    polls(stick, scenario)
    assert stick.questions == 7


def test_a_new_connection_does_not_start_the_wait_again():
    stick = TwoInputs(second=ZEROS)

    async def scenario(bench, stored):
        for _ in range(4):
            await asyncio.sleep(30)
            stick.dial()
        await bench.until(lambda: len(stored) >= 4)

    polls(stick, scenario, interval_s=30)
    assert (stick.dials > 4, stick.questions) == (True, 1)


def test_a_new_connection_keeps_what_was_read():
    stick = TwoInputs()

    async def scenario(bench, stored):
        stick.second = None
        stick.dial()
        await bench.until(lambda: len(stored) == 2, 400)

    stored = polls(stick, scenario)
    assert [r.get("pvVoltage2") for r in stored] == [312.4, 312.4]


def test_a_reading_on_request_does_not_shorten_the_time():
    """The request falls between two regular polls, and the owner's app has
    set a short interval meanwhile. The regular poll still comes after 300 s."""
    stick, trigger = TwoInputs(), read_now.StickReadNow()
    trigger.is_here = lambda: True

    async def scenario(bench, stored):
        await asyncio.sleep(30)
        bench.cadence.interval_s = 5
        trigger.request()
        await bench.until(lambda: len(stored) == 2, 30)
        stick.second = None
        await bench.until(lambda: len(stored) == 3, 300)

    stored = polls(stick, scenario, trigger=trigger)
    assert stored[-1].get("pvVoltage2") == 312.4


async def test_the_loop_gets_the_stored_model(monkeypatch):
    got = []

    async def loop(**kw):
        got.append(kw.get("model_id"))

    async def nothing(_self):
        pass

    monkeypatch.setattr(eybond_setup, "run_eybond_harvest_loop", loop)
    monkeypatch.setattr(eybond_setup.EybondAtHub, "start", nothing)
    route = {"listen_port": 0, "announce_target": "127.0.0.1", "collector_pn": PN}
    hass = SimpleNamespace(
        data={}, async_create_background_task=lambda coro, name: asyncio.ensure_future(coro)
    )
    _hub, tasks = await eybond_setup.start_eybond_hub(
        hass=hass,
        inverters=[
            {"inverter_id": "a", "harvest_config": {**route, "model_id": "anern_evo_10200"}}
        ],
        store=None,
        cadence=None,
    )
    await asyncio.gather(*tasks.values())
    assert got == ["anern_evo_10200"]


# ── beside a write ─────────────────────────────────────────────────────────


QPIRI_8200 = with_fields(QPIRI_6200, {2: "35.6", 5: "35.6", 6: "8200", 7: "8200"})


def writing(stick, tmp_path, scenario, *, interval_s=5):
    """The loop polls while the real executor writes, both for an EVO-8200."""
    trigger = read_now.StickReadNow()

    async def run(bench, stored):
        executor = Pi30RuleExecutor(
            hub=bench.hub,
            pn=PN,
            model_id="anern_evo_8200",
            inverter_id=INVERTER,
            holds=store_at(tmp_path / "holds.db"),
            now_ms=Clock(),
        )
        trigger.writes = executor.writes
        await scenario(bench, stored, executor)

    return polls(stick, run, interval_s=interval_s, trigger=trigger)


def assert_no_setter_follows_a_question(asked):
    """Nor is there a question between the first command of a write and its last
    setter: that one, too, comes before the next setter."""
    asked = [c for c in asked if c not in ("heartbeat", "QPIGS", "QMOD")]
    for i, command in enumerate(asked):
        if command[0] in "PM" or command == "CSO":
            before = asked[: i + 1]
            start = len(before) - before[::-1].index("QMN")
            assert "input 2" not in before[start:], before[start - 3 :]


def test_no_question_lands_inside_a_write_or_a_rule(tmp_path):
    """Each offset puts the poll at another place in the writes."""
    stick = TwoInputs(qpiri=QPIRI_8200)

    async def scenario(bench, _stored, executor):
        for i in range(20):
            await asyncio.sleep(1.3)
            to_grid, to_battery = (46, 53) if i % 2 else (47, 54)
            name = "battery_first" if i % 2 else "grid_charge"
            assert (await executor.write("backToGridVoltage", 45 + i % 2))["ok"]
            await executor.dispatch_rule(f"v{i}", *volts(to_grid, to_battery))
            await executor.dispatch_rule(f"p{i}", *profile(name))
            await executor.dispatch_rule(f"c{i}", *current(80 if i % 2 else 60))

    writing(stick, tmp_path, scenario)
    assert len(stick.setters) > 60 and stick.questions > 5
    assert_no_setter_follows_a_question(stick.asked)


@pytest.mark.parametrize("second", [SUN, None], ids=["slow", "silent"])
def test_a_write_waits_for_the_question_and_then_reads_first(tmp_path, second):
    stick = TwoInputs(qpiri=QPIRI_8200)
    at = {}

    async def scenario(bench, stored, executor):
        stick.second, stick.second_after = second, 2.0
        asked = stick.questions
        await bench.until(lambda: stick.questions > asked, 10)
        at["question"] = bench.now
        stick.asked.clear()
        write = asyncio.ensure_future(executor.write("backToGridVoltage", 47))
        await bench.until(lambda: "QMN" in stick.asked, 20)
        at["query"] = bench.now
        at["result"] = await write

    writing(stick, tmp_path, scenario)
    assert at["query"] - at["question"] >= 2.0
    assert at["result"]["ok"] is True
    assert stick.asked[0] == "QMN"
    assert_no_setter_follows_a_question(["input 2", *stick.asked])


def test_a_poll_during_a_write_keeps_the_value_and_the_next_one_asks(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    stick = TwoInputs(qpiri=QPIRI_8200)

    async def scenario(bench, stored, executor):
        before, asked = len(stored), stick.questions
        with executor.writes.running():
            await bench.until(lambda: len(stored) == before + 2, 20)
            assert stick.questions == asked
        await bench.until(lambda: len(stored) == before + 3, 20)
        assert stick.questions == asked + 1

    stored = writing(stick, tmp_path, scenario)
    assert {r.get("pvVoltage2") for r in stored} == {312.4}
    assert news(caplog) == [f"312.4 V, 1180 W ({SUN.hex()})"]


def test_a_write_that_never_gets_the_line_gives_up(tmp_path):
    async def run():
        executor = Pi30RuleExecutor(
            hub=None,
            pn=PN,
            model_id="anern_evo_6200",
            inverter_id=INVERTER,
            holds=store_at(tmp_path / "holds.db"),
            now_ms=Clock(),
        )
        with executor.writes.held_off() as free:
            assert free
            assert not await executor._take_turn(0.01)
        with executor.writes.running(), executor.writes.held_off() as free:
            assert not free
        assert await executor._take_turn(0.01)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(run())
    finally:
        loop.close()


UNITS = json.loads((Path(__file__).parent / "fixtures" / "anern_mock_units.json").read_text())
QPIRI = {u["model"]: u["qpiri"] for u in reversed(UNITS["units"])} | {"anern_evo_6200": QPIRI_6200}


@pytest.mark.parametrize("refusals", [1, 2])
@pytest.mark.parametrize(
    ("command", "model"),
    [
        *itertools.product(["write", "rule", "snapshot"], [*SHARED["models"], "anern_evo_6200"]),
        # Locked: a write to it asks the inverter nothing.
        ("snapshot", "anern_evo_7200"),
    ],
)
def test_a_refused_first_command_after_modbus_is_asked_once_more(
    tmp_path, command, model, refusals
):
    """Only for the models that get Modbus in their poll."""
    stick = AnernStick(qpiri=QPIRI[model])
    result = {}

    async def run(bench):
        await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
        stick.asked.clear()
        left = [None] * refusals

        def qmn(_command):
            if left:
                left.pop()
                return "NAK"
            return stick.replies["QMN"]

        stick.on["QMN"] = qmn
        executor = Pi30RuleExecutor(
            hub=bench.hub,
            pn=PN,
            model_id=model,
            inverter_id=INVERTER,
            holds=store_at(tmp_path / "holds.db"),
            now_ms=Clock(),
        )
        if command == "write":
            result["error"] = (await executor.write("backToGridVoltage", 47)).get("error")
        elif command == "rule":
            _ok, parts = await executor.dispatch_rule("cmd-1", *current(60))
            result["error"] = str(parts)
        else:
            try:
                await executor.read_snapshot()
                result["error"] = None
            except SnapshotFailed as err:
                result["error"] = str(err)

    run_bench([stick], run, expected_collectors=1, expected_pns=(PN,))
    asked = [c for c in stick.asked if c != "heartbeat"]
    if model in SHARED["models"] and refusals == 1:
        assert asked[:3] == ["QMN", "QMN", "QPIRI"]
    else:
        # The refusal stands, as before.
        assert asked == ["QMN"] * (2 if model in SHARED["models"] else 1)
        code = {
            "write": "pi30_identity_changed",
            "rule": "pi30_not_read",
            "snapshot": "not an Anern EVO",
        }[command]
        assert code in result["error"]


# ── the check for a dead string ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("why", "alert"),
    [("never read", None), ("lost", None), ("text", None), ("read as 0 W in sun", "PV2")],
)
def test_only_a_string_that_was_read_can_be_dead(why, alert):
    strings = [{"id": "PV1", "peakPowerWp": 4000}, {"id": "PV2", "peakPowerWp": 4000}]
    sunny = with_crc(b"\x05\x03\x04" + (3000).to_bytes(2, "little") + b"\0\0")
    reply = {"never read": None, "read as 0 W in sun": sunny}.get(why, SUN)
    unit = input_2.SolarInput2("anern_evo_10200")
    line = Line(reply)
    line.replies["QPIGS"] = QPIGS.replace(" 00453 ", " 03200 ")
    if why == "text":
        line.framing = CollectorFraming.AT
    if why == "lost":
        unit.note(SUN, -1000.0)
        unit._answered_at = float("-inf")
        line.replies[ASKED] = None
    if line.replies[ASKED] is None:
        line.replies[ASKED] = Pi30Unanswered("silence")
    readings = [one_poll(line, unit).values for _ in range(60)]
    assert {r["pvPower"] for r in readings} == {3200}
    _state, result = sweep_inverter(None, strings, readings, NOW)
    assert result.checked is True
    assert result.alert_string_id == alert


def test_an_input_lost_at_night_posts_no_power_of_its_own():
    unit = unit_8200()
    unit.note(SUN, 0.0)
    unit._answered_at = float("-inf")
    line = Line(Pi30Unanswered("silence"))
    line.replies["QPIGS"] = QPIGS.replace(" 422.1 ", " 044.0 ").replace(" 00453 ", " 00000 ")
    values = one_poll(line, unit).values
    assert values["pvPower"] == values["pvPower1"] == 0
    assert "pvPower2" not in values and "pvVoltage2" not in values
