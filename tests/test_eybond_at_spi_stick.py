"""An Anern SPI behind its Wi-Fi stick, through the hub (svitgrid D-3743).

The hub runs with its production waits, on virtual time (`eybond_bench`).
"""

import asyncio
import json
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming
from custom_components.svitgrid.eybond_at.session import Pi30Unanswered
from custom_components.svitgrid.eybond_at.spi import SpiQuery

from .eybond_bench import SERIAL, AnenjiStick, run_bench
from .eybond_pi30_stick import PN, SPI_PN, SPI_REPLIES, Pi30Stick, SpiStick

pytestmark = pytest.mark.usefixtures("socket_enabled")

FRAMES = json.loads((Path(__file__).parent / "fixtures" / "spi_frames.json").read_text())
OURS = {"expected_collectors": 1, "expected_pns": (SPI_PN,)}
EVO = {"expected_collectors": 1, "expected_pns": (PN,)}
PAIRING = {"probe_pi30": True}
REFUSED = b"NAK\r"
SEARCH = ["QPI", "MD", "F", "MP", "MP"]
MD = b"MD\x01\r".hex()
# S2-9127-..., which is no SPI of ours.
OTHER_PLATFORM = bytes.fromhex("53322d393132372d3236303130382d56372e33422020000d")


def here(bench, pn=SPI_PN):
    return bench.hub.spi_session_for_pn(pn)


def with_session(scenario, stick=None, **config):
    stick = stick or SpiStick()

    async def run(bench):
        await bench.until(lambda: here(bench) is not None)
        stick.asked.clear()
        await scenario(bench, here(bench))

    return run_bench([stick], run, **(config or OURS))


class TestIdentification:
    @pytest.mark.parametrize("config", [OURS, PAIRING], ids=["harvest", "pairing"])
    @pytest.mark.parametrize("greets", [True, False], ids=["greets", "silent"])
    @pytest.mark.parametrize("qpi", [None, REFUSED], ids=["QPI silent", "QPI refused"])
    def test_a_stick_with_an_spi_is_named(self, qpi, greets, config):
        stick = SpiStick(qpi=qpi, greets=greets)

        async def run(bench):
            assert await bench.until(lambda: here(bench) is not None) < 45
            session = here(bench)
            assert session.framing is CollectorFraming.BINARY
            assert session.spi_identity.firmware == "S2-8127-260108-V7.3B"
            assert session.spi_identity.battery_volts == 48
            assert (session.route_id, session.identifying) == (SPI_PN, False)
            # No caller that speaks another protocol may be given it.
            assert bench.hub.session_for_pn(SPI_PN) is None
            assert bench.hub.pi30_sessions == []
            assert bench.hub.session_for(SPI_PN) is None

        run_bench([stick], run, **config)
        assert [c for c in stick.asked if c != "heartbeat"] == SEARCH

    @pytest.mark.parametrize(
        ("replies", "reason"),
        [
            ({"MD": OTHER_PLATFORM}, "MD, F and MP name no known SPI"),
            ({"F": None}, "an SPI that did not name itself"),
            ({"MP": SPI_REPLIES["MP"][:-1]}, "an SPI that did not name itself: length"),
        ],
        ids=["another platform", "no F", "a cut MP"],
    )
    def test_one_that_cannot_be_named_is_closed_with_a_reason(self, replies, reason, caplog):
        stick = SpiStick()
        stick.redials = False
        stick.replies |= replies

        async def run(bench):
            await bench.until(lambda: reason in caplog.text, 60)
            await bench.until(lambda: bench.closings, 1)
            assert here(bench) is None
            assert [r.no_pn for r in bench.hub.refused_since(0)] == [False]

        run_bench([stick], run, **OURS)

    def test_settings_that_change_between_two_reads_name_nothing(self, caplog):
        stick = SpiStick()
        stick.redials = False
        stick.break_next.add("MP")

        async def run(bench):
            await bench.until(lambda: "unstable" in caplog.text, 60)
            assert here(bench) is None

        run_bench([stick], run, **OURS)

    def test_a_stick_that_does_not_tell_its_pn(self):
        stick = SpiStick(pn="")
        stick.redials = False

        async def run(bench):
            await bench.until(lambda: any("did not tell its PN" in c for c in bench.closings), 60)
            assert [r.no_pn for r in bench.hub.refused_since(0)] == [True]

        run_bench([stick], run, **OURS)

    def test_it_is_not_taken_for_a_missing_stick(self):
        """Another call would make it redial."""

        async def run(bench):
            await bench.until(lambda: here(bench) is not None)
            session, calls = here(bench), len(bench.of("announce"))
            await asyncio.sleep(120)
            assert here(bench) is session
            assert len(bench.of("announce")) == calls

        assert run_bench([SpiStick()], run, **OURS).sticks[0].dials == 1

    def test_a_pairing_search_does_not_ask_it_for_the_ratings_of_a_pi30(self):
        async def scenario(bench, _session):
            await bench.hub.ask_ratings(set())

        assert with_session(scenario, **PAIRING).sticks[0].asked == []


class TestNobodyElseIsAsked:
    def asked_md(self, stick, config, seconds=90):
        async def run(_bench):
            await asyncio.sleep(seconds)

        bench = run_bench([stick], run, **config)
        return [what for _, what in bench.of(stick.name) if MD in what]

    def test_the_bench_sees_the_question(self):
        assert self.asked_md(SpiStick(), OURS)

    @pytest.mark.parametrize("config", [EVO, PAIRING], ids=["harvest", "pairing"])
    @pytest.mark.parametrize("greets", [True, False])
    def test_an_evo_that_answers(self, greets, config):
        assert self.asked_md(Pi30Stick(greets=greets), config) == []

    @pytest.mark.parametrize("silent", [True, False])
    @pytest.mark.parametrize(
        "config", [{"expected_collectors": 1, "expected_serials": (SERIAL,)}, PAIRING]
    )
    def test_an_anenji(self, config, silent):
        assert self.asked_md(AnenjiStick(silent=silent), config) == []

    def test_an_inverter_that_answers_qpi_with_another_name(self):
        stick = Pi30Stick()
        stick.replies["QPI"] = "PI16"
        assert self.asked_md(stick, EVO) == []

    def test_a_silent_inverter_on_at_text(self):
        stick = Pi30Stick(binary=False)
        stick.replies["QPI"] = None
        assert self.asked_md(stick, EVO) == []

    def test_an_evo_that_loses_one_question_is_found_all_the_same(self):
        stick = Pi30Stick()
        answers = iter([None])
        stick.answer = lambda c: next(answers, "PI30") if c == "QPI" else stick.replies.get(c)

        async def run(bench):
            await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
            assert here(bench, PN) is None

        run_bench([stick], run, **EVO)


class TestTheConnection:
    def test_heartbeats_keep_it_open(self):
        async def scenario(bench, session):
            await asyncio.sleep(120)
            assert here(bench) is session

        assert "heartbeat" in with_session(scenario).sticks[0].asked

    def test_a_slow_stick_dials_once(self):
        """Each announce makes it redial, so the hub calls none while it asks."""

        async def run(bench):
            await bench.until(lambda: here(bench) is not None, 60)
            await asyncio.sleep(120)

        stick = SpiStick(delay=2.5)
        run_bench([stick], run, expected_collectors=1, expected_pns=(SPI_PN,))
        assert stick.dials == 1

    def test_one_that_lost_its_power_is_let_go_and_found_again(self):
        async def scenario(bench, session):
            bench.sticks[0].lose_power()
            await bench.until(lambda: here(bench) is None, 150)
            bench.sticks[0].return_from_power_loss()
            await bench.until(lambda: here(bench) not in (None, session), 60)

        with_session(scenario)

    def test_a_late_reply_does_not_answer_the_next_question(self):
        async def scenario(bench, session):
            stick = bench.sticks[0]
            stick.delay = 4
            with pytest.raises(Pi30Unanswered):
                await session.spi_ask(SpiQuery.RB, 2)
            stick.delay = 0.2
            for _ in range(5):
                reply = await session.spi_ask(SpiQuery.Q1)
                assert reply.startswith(b"238.0")
                await asyncio.sleep(1)
            assert here(bench) is session

        with_session(scenario)

    def test_no_request_has_the_number_of_a_solar_reply(self):
        async def scenario(_bench, session):
            session._tid = 0xAABA
            await session.spi_ask(SpiQuery.Q1)
            assert session._tid == 0xAABC

        with_session(scenario)
