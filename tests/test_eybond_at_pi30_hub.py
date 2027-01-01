"""A PI30 inverter behind a Wi-Fi stick, through the hub (svitgrid D-3743).

The hub runs with its production waits, on virtual time (`eybond_bench`).
"""

import asyncio

import pytest

from custom_components.svitgrid.eybond_at.modbus_rtu import crc16
from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming
from custom_components.svitgrid.eybond_at.session import (
    Pi30Garbled,
    Pi30NotSent,
    Pi30Refused,
    Pi30Unanswered,
    TransactionFailed,
)
from custom_components.svitgrid.eybond_at.setup import EYBOND_PROTOCOL, hub_config_from

from .eybond_bench import BROADCAST, SERIAL, AnenjiStick, Connection, Stick, run_bench
from .eybond_pi30_stick import PN, Pi30Stick, pi30_reply

pytestmark = pytest.mark.usefixtures("socket_enabled")

OURS = {"expected_collectors": 1, "expected_pns": (PN,)}
BOTH = {"expected_collectors": 2, "expected_pns": (PN,), "expected_serials": (SERIAL,)}
PAIRING = {"probe_pi30": True}
ANENJI_ONLY = {"expected_collectors": 1, "expected_serials": (SERIAL,)}

MODBUS_171 = "010300ab0001f5ea"
HEARTBEAT = "00010002ff01"


def found(bench, pn=PN):
    return lambda: bench.hub.session_for_pn(pn) is not None


def with_session(scenario, stick=None, **config):
    """Runs `scenario(bench, session)` once the stick is identified."""

    async def run(bench):
        await bench.until(found(bench))
        await scenario(bench, bench.hub.session_for_pn(PN))

    return run_bench([stick or Pi30Stick()], run, **(config or OURS))


AT = {"binary": False}


class TestIdentification:
    def test_a_greeting_stick_is_known_in_seconds(self):
        async def run(bench):
            assert await bench.until(found(bench)) < 3
            session = bench.hub.session_for_pn(PN)
            assert session.framing is CollectorFraming.BINARY
            assert (session.collector_pn, session.pi30_qmn) == (PN, "VMII-NXPW5KW")
            assert session.route_id == PN
            assert session.identity is None and session.serial is None
            assert bench.hub.session_for(PN) is None, "no SMG caller may be given it"

        bench = run_bench([Pi30Stick()], run, **OURS)
        assert bench.sticks[0].asked == ["QPI", "QMN"]

    def test_a_silent_binary_stick_is_asked_after_modbus(self):
        async def run(bench):
            await bench.until(found(bench))

        bench = run_bench([Pi30Stick(greets=False)], run, **OURS)
        sent = [what for _, what in bench.of("anern")]
        assert sent[:2] == ["dials", MODBUS_171]
        assert sent[2].endswith(HEARTBEAT)
        assert bench.sticks[0].asked == ["heartbeat", "QPI", "QMN"]

    def test_a_refused_identity_is_asked_again_on_the_same_connection(self):
        async def run(bench):
            assert await bench.until(found(bench)) < 30

        stick = Pi30Stick(greets=False)
        stick.refusals["QPI"] = 2
        bench = run_bench([stick], run, **OURS)
        assert stick.asked == ["heartbeat", "QPI", "QPI", "QPI", "QMN"]
        assert bench.sticks[0].dials == 1

    def test_an_identity_refused_three_times_ends_the_connection(self):
        async def run(bench):
            await asyncio.sleep(15)
            assert not found(bench)()

        stick = Pi30Stick()
        stick.refusals["QPI"] = 1000
        run_bench([stick], run, **OURS)
        assert stick.asked[:3] == ["QPI"] * 3
        assert stick.asked.count("QPI") == 3 * stick.dials

    def test_a_stick_on_at_text_is_asked_bare(self):
        async def run(bench):
            await bench.until(found(bench))
            assert bench.hub.session_for_pn(PN).framing is CollectorFraming.AT

        bench = run_bench([Pi30Stick(**AT)], run, **OURS)
        assert bench.sticks[0].asked == ["QMN", "QPI", "AT+DTUPN?"]
        sent = [what for _, what in bench.of("anern")]
        assert sent[1] == MODBUS_171 and sent[2].endswith(HEARTBEAT)

    @pytest.mark.parametrize("config", [OURS, PAIRING], ids=["harvest", "pairing"])
    @pytest.mark.parametrize("binary", [True, False])
    def test_a_silent_stick_that_redials_on_every_announce(self, binary, config):
        async def run(bench):
            # 0.5 s to dial, 20 s, 3 s, then three or four slow answers.
            assert await bench.until(found(bench)) < 36
            await asyncio.sleep(60)
            assert found(bench)()

        stick = Pi30Stick(greets=False, binary=binary, delay=2.5)
        assert run_bench([stick], run, **config).sticks[0].dials == 1

    def test_the_hold_of_an_anenji_is_too_short_for_it(self):
        """The positive control of the test above: the bench can fail it."""

        async def run(bench):
            await asyncio.sleep(120)
            assert not found(bench)()

        run_bench([Pi30Stick(greets=False)], run, **OURS, pi30_hold_s=15.0)

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            (lambda s: s.replies.update(QPI="PI16"), "not a PI30 inverter: QPI answered PI16"),
            (lambda s: s.replies.update(QPI=None), "did not answer QPI"),
            (lambda s: setattr(s, "pn", ""), "did not tell its PN"),
        ],
        ids=["PI16", "no QPI", "no PN"],
    )
    @pytest.mark.parametrize("kind", [{}, AT], ids=["binary", "at"])
    def test_what_cannot_be_named_is_closed_with_a_reason(self, kind, change, reason, caplog):
        stick = Pi30Stick(**kind)
        stick.redials = False
        change(stick)

        async def run(bench):
            await bench.until(lambda: reason in caplog.text, 60)
            await bench.until(lambda: bench.closings, 1)
            assert bench.hub.session_for_pn(PN) is None

        run_bench([stick], run, **OURS)

    def test_at_that_does_not_know_dtupn_has_no_pn(self):
        async def run(bench):
            await bench.until(lambda: any("did not tell its PN" in c for c in bench.closings), 60)

        run_bench([Pi30Stick(pn="R001", **AT)], run, **OURS)

    def test_one_that_answers_nothing_is_let_go(self, caplog):
        stick = AnenjiStick(silent=True)
        stick.redials = False

        async def run(bench):
            at = await bench.until(lambda: bench.closings, 60)
            assert 26 < at < 28
            assert "answered neither Modbus nor PI30" in caplog.text

        run_bench([stick], run, **OURS)

    def test_a_missing_qmn_does_not_refuse_a_binary_stick(self):
        stick = Pi30Stick()
        stick.replies["QMN"] = "NAK"
        with_session(lambda _b, s: asyncio.sleep(0, s.pi30_qmn is None), stick)

    def test_a_greeting_cut_in_two_is_still_a_greeting(self):
        class Cut(Pi30Stick):
            def greet(self, connection):
                whole = self._frame(1, 1, self.pn.encode())
                connection.send(whole[:5], 0.2)
                connection.send(whole[5:], 0.4)

        async def run(bench):
            assert await bench.until(found(bench)) < 3

        run_bench([Cut()], run, **OURS)

    def test_the_picker_can_see_that_one_is_still_being_identified(self):
        async def run(bench):
            assert not bench.hub.identifying
            await asyncio.sleep(10)
            assert bench.hub.identifying
            await bench.until(found(bench))
            await asyncio.sleep(0.1)
            assert not bench.hub.identifying
            assert [s.collector_pn for s in bench.hub.pi30_sessions] == [PN]

        run_bench([Pi30Stick(greets=False)], run, **PAIRING)


class TestWhenPi30IsTried:
    def _pi30_bytes(self, bench, name):
        return [w for _, w in bench.of(name) if w.endswith(HEARTBEAT) or w == "514d4ebb640d"]

    def test_never_for_a_station_with_anenji_only(self):
        async def run(bench):
            await asyncio.sleep(90)
            assert bench.hub.pi30_sessions == []

        bench = run_bench([Pi30Stick()], run, **ANENJI_ONLY)
        assert any("framing error" in c for c in bench.closings)

    @pytest.mark.parametrize("anern_here", [True, False])
    def test_a_silent_anenji_is_asked_only_while_the_anern_is_missing(self, anern_here):
        anenji = AnenjiStick(address="10.0.0.8", silent=True)
        anenji.redials = False
        anern = Pi30Stick()
        anern.redials = False
        anern.powerless = not anern_here

        async def run(bench):
            await asyncio.sleep(60)

        bench = run_bench([anenji, anern], run, **BOTH)
        assert bool(self._pi30_bytes(bench, "anenji")) is not anern_here

    def test_an_anenji_that_answered_once_is_handled_as_ever(self):
        def tape(**config):
            anenji = AnenjiStick()
            answer = anenji.received

            def answers_once(connection, data):
                if data.hex() == MODBUS_171:
                    answer(connection, data)

            anenji.received = answers_once
            whole = run_bench([anenji], lambda _bench: asyncio.sleep(90), **config).tape
            # The Anern that is missing is looked for at every other host.
            hosts = [e for e in whole if e[1] == "announce" and e[2] != BROADCAST]
            assert anenji.address not in {to for _, _, to in hosts}
            return [e for e in whole if e not in hosts]

        assert tape(**BOTH) == tape(**ANENJI_ONLY)

    @pytest.mark.parametrize("config", [BOTH, ANENJI_ONLY], ids=["both", "anenji only"])
    @pytest.mark.parametrize("cut_to", [1, 2, 4])
    def test_an_anenji_whose_first_answer_is_cut_stays_connected(self, cut_to, config):
        anenji = AnenjiStick()
        anenji.redials, anenji.cut_to = False, cut_to

        async def run(bench):
            await asyncio.sleep(15)
            assert bench.closings == []

        run_bench([anenji], run, **config)

    def test_the_start_of_a_greeting_and_no_more_is_closed(self):
        class Cut(Pi30Stick):
            def greet(self, connection):
                connection.send(b"\x00\x01\x01")

        async def run(bench):
            assert await bench.until(lambda: bench.closings) < 6
            assert "began a binary greeting" in bench.closings[0]

        run_bench([Cut()], run, **OURS)

    def test_a_running_hub_looks_for_one_while_pairing(self):
        stick = Pi30Stick()

        async def run(bench):
            with bench.hub.search(pi30=True):
                stick.dial()
                await bench.until(found(bench))
            stick.dial()
            await asyncio.sleep(5)
            assert not found(bench)()

        anenji = AnenjiStick(address="10.0.0.8")
        run_bench([anenji, stick], run, **ANENJI_ONLY)

    @pytest.mark.parametrize("stick", [Pi30Stick, AnenjiStick], ids=["anern", "anenji"])
    def test_a_station_with_everybody_here_calls_a_new_one(self, stick):
        new = stick(
            "new", "10.0.0.7", **({"serial": "99000000000001"} if stick is AnenjiStick else {})
        )
        healthy = AnenjiStick(address="10.0.0.8")

        def is_found(hub):
            return hub.session_for_pn(PN) if stick is Pi30Stick else hub.session_for(new.serial)

        async def run(bench):
            new.powerless = True
            await asyncio.sleep(60)
            assert healthy.dials == 1
            new.powerless = False
            with bench.hub.search(pi30=stick is Pi30Stick):
                started = bench.now
                assert await bench.until(lambda: is_found(bench.hub)) - started < 5
                await asyncio.sleep(40)
            await asyncio.sleep(60)
            # Found by the first call, so no other one went out.
            assert (healthy.dials, new.dials) == (2, 1)

        run_bench([healthy, new], run, **ANENJI_ONLY)

    @pytest.mark.parametrize("pi30", [True, False])
    def test_a_healthy_one_redials_three_times_at_most(self, pi30):
        healthy = AnenjiStick()

        async def run(bench):
            await asyncio.sleep(60)
            with bench.hub.search(pi30=pi30):
                await asyncio.sleep(12)
                assert healthy.dials <= 3
                await asyncio.sleep(120)
            await asyncio.sleep(120)

        run_bench([healthy], run, **ANENJI_ONLY)
        assert healthy.dials == 4

    def test_hosts_named_one_by_one_are_searched_without_the_healthy_one(self):
        healthy, new = AnenjiStick(address="10.0.0.8"), Pi30Stick()

        async def run(bench):
            new.powerless = True
            await asyncio.sleep(60)
            new.powerless = False
            with bench.hub.search(pi30=True):
                await bench.until(found(bench))

        nat = {"announce_target": "10.0.0.8,10.0.0.9", "advertised_ip": "10.0.0.2"}
        run_bench([healthy, new], run, **ANENJI_ONLY, **nat)
        assert healthy.dials == 1

    def test_the_ratings_are_read_for_a_pairing_flow_only(self):
        for binary, config, asked in ((True, PAIRING, 1), (False, PAIRING, 0), (True, OURS, 0)):
            stick = Pi30Stick(binary=binary)
            stick.replies["QPIRI"] = "230.0 27.0"

            async def run(bench, expected="230.0 27.0" if asked else None):
                await bench.until(found(bench))
                assert bench.hub.session_for_pn(PN).pi30_qpiri == expected

            run_bench([stick], run, **config)
            assert stick.asked.count("QPIRI") == asked

    def test_a_refused_stick_is_remembered_for_the_flow(self):
        nameless, strange, mute = (
            Pi30Stick(pn="", greets=False),
            Pi30Stick(),
            AnenjiStick(silent=True),
        )
        strange.replies["QPI"] = "PI16"

        for stick, config, no_pn in (
            (nameless, PAIRING, True),
            (strange, PAIRING, False),
            (mute, PAIRING, False),
        ):

            async def run(bench, stick=stick, no_pn=no_pn):
                await bench.until(lambda: bench.hub.refused_since(0))
                refused = bench.hub.refused_since(0)[0]
                assert (refused.address, refused.no_pn) == (stick.address, no_pn)
                assert bench.hub.refused_since(bench.hub.now + 1) == []

            run_bench([stick], run, **config)

    def test_the_stored_pn_is_what_makes_a_station_look(self):
        config = hub_config_from(
            [
                {"protocol": EYBOND_PROTOCOL, "inverter_serial": SERIAL},
                {"protocol": EYBOND_PROTOCOL, "collector_pn": PN},
            ]
        )
        assert (config.expected_serials, config.expected_pns) == ((SERIAL,), (PN,))
        assert config.probe_pi30 is False


class TestTheLogOfOneThatIsNotOurs:
    CALLED = {"expected_collectors": 1, "expected_serials": (SERIAL,)}

    @staticmethod
    def warned(caplog, address):
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelname == "WARNING" and f"collector {address}" in r.getMessage()
        ]

    def test_each_device_is_named_once(self, caplog, monkeypatch):
        """A search for an Anenji calls every stick, again and again."""

        async def yields(_connection):
            await asyncio.sleep(0)  # as a real socket does

        monkeypatch.setattr(Connection, "wait_closed", yields)

        class GreetsLate(Pi30Stick):
            """Its greeting comes when the first question is out already."""

            def greet(self, connection):
                greet = super().greet
                asyncio.get_running_loop().call_later(
                    0.2, lambda: self.connection is connection and greet(connection)
                )

        sticks = [GreetsLate(), GreetsLate("other", "10.0.0.8")]

        async def scenario(bench):
            await asyncio.sleep(120)
            assert all(s.dials > 2 for s in sticks)
            assert len(bench.hub.refused_since(0)) > 4, "the search still hears of each"

        run_bench(sticks, scenario, **self.CALLED)
        assert len(self.warned(caplog, "10.0.0.9")) == 1
        assert len(self.warned(caplog, "10.0.0.8")) == 1

    def test_one_that_was_identified_since_is_named_again(self, caplog):
        stick = Pi30Stick()

        async def scenario(bench):
            stick.replies["QPI"] = "PI18"
            await bench.until(lambda: self.warned(caplog, "10.0.0.9"), 60)
            stick.replies["QPI"] = "PI30"
            await bench.until(found(bench), 120)
            stick.replies["QPI"] = "PI18"
            stick.dial()
            await bench.until(lambda: len(self.warned(caplog, "10.0.0.9")) == 2, 120)

        run_bench([stick], scenario, **OURS)


class TestBesideAnAnenji:
    @pytest.mark.parametrize("address", ["10.0.0.8", "10.0.0.9"], ids=["own", "shared"])
    @pytest.mark.parametrize("kind", [{}, {"greets": False}, AT], ids=["greets", "silent", "at"])
    def test_each_command_reaches_its_own_stick(self, address, kind):
        async def run(bench):
            hub = bench.hub
            await bench.until(lambda: found(bench)() and hub.session_for(SERIAL), 90)
            for _ in range(5):
                qpi, registers = await asyncio.gather(
                    hub.session_for_pn(PN).pi30_command("QPI"),
                    hub.session_for(SERIAL).read_registers(171, 1),
                )
                assert (qpi, registers) == ("PI30", [0x7803])
            dials = [s.dials for s in bench.sticks]
            await asyncio.sleep(120)
            assert [s.dials for s in bench.sticks] == dials, "announced to nobody missing"

        run_bench([AnenjiStick(address=address), Pi30Stick(**kind)], run, **BOTH)

    @pytest.mark.parametrize(
        ("kind", "count"),
        [
            ({"greets": False}, 2),
            ({"greets": False}, 5),
            ({**AT, "delay": 2.5}, 2),
            ({**AT, "delay": 2.5}, 4),
        ],
    )
    def test_silent_sticks_behind_one_address_all_get_their_turn(self, kind, count):
        pns = tuple(f"E5000020000000000{i}" for i in range(count))

        async def run(bench):
            await bench.until(lambda: all(bench.hub.session_for_pn(pn) for pn in pns), 90)

        sticks = [Pi30Stick(pn, pn=pn, **kind) for pn in pns]
        run_bench(sticks, run, expected_collectors=count, expected_pns=pns)
        assert [s.dials for s in sticks] == [1] * count


def announces(bench, since=0.0):
    return [at for at, _ in bench.of("announce") if at >= since]


def longest_gap(bench, since, until):
    times = [since, *announces(bench, since), until]
    return max(b - a for a, b in zip(times, times[1:], strict=False))


class Fragment(Stick):
    """Answers every read with `piece`, and AT text as an Anenji does."""

    def __init__(self, name, address, piece):
        super().__init__(name, address)
        self.redials, self.piece = False, piece

    def received(self, connection, data):
        at = data.startswith(b"AT+")
        connection.send(data[:-3] + b":\r\n" if at else self.piece)


class TestAStrangerDoesNotSilenceTheAnnounce:
    @pytest.mark.parametrize("piece", [b"\x01\x03", b"\x00"], ids=["0103", "00"])
    def test_one_that_answers_in_fragments_and_stays(self, piece):
        anern = Pi30Stick()

        async def run(bench):
            await bench.until(found(bench))
            bench.sticks[1].dial()
            await asyncio.sleep(60)
            anern.powerless = True
            anern.connection.hang_up()
            await asyncio.sleep(1800)
            # The usual gap for a stick that is long gone is 60 s.
            assert longest_gap(bench, 61, bench.now) <= 66

        run_bench([anern, Fragment("stranger", "10.0.0.7", piece)], run, **OURS)

    @pytest.mark.parametrize("mute_redials", [False, True])
    def test_one_that_refuses_and_one_that_is_mute(self, mute_redials):
        class Refuses(AnenjiStick):
            def received(self, connection, data):
                if data.hex() == MODBUS_171 or data.startswith(b"AT+"):
                    super().received(connection, data)
                else:
                    body = b"\x01\x83\x02"
                    connection.send(body + crc16(body).to_bytes(2, "little"))

        refuses = Refuses("refuses", "10.0.0.7")
        refuses.redials = False
        mute = AnenjiStick("mute", "10.0.0.6", silent=True)

        async def run(bench):
            for _ in range(90):
                await asyncio.sleep(20)
                if mute_redials:
                    mute.dial()
            assert longest_gap(bench, 0, bench.now) <= 40

        run_bench([refuses, mute], run, **OURS)

    def test_one_that_is_identified_again_and_again(self):
        """Each identification renews the hold, and a mute one keeps it."""
        flapping = AnenjiStick("flapping", "10.0.0.7", serial="99000000000001")
        mute = AnenjiStick("mute", "10.0.0.6", silent=True)

        async def run(bench):
            async def flap():
                while True:
                    await asyncio.sleep(10)
                    flapping.dial()

            async def redial():
                while True:
                    await asyncio.sleep(25)
                    mute.dial()

            tasks = [asyncio.create_task(flap()), asyncio.create_task(redial())]
            await asyncio.sleep(1800)
            assert longest_gap(bench, 0, bench.now) <= 105
            for task in tasks:
                task.cancel()

        run_bench([flapping, mute], run, **OURS)


class TestTheHealthyOneIsSpared:
    """Every announce makes each stick that hears it redial."""

    async def _five_minutes(self, bench):
        await asyncio.sleep(300)

    def test_an_anenji_while_the_anern_was_never_seen(self):
        anenji, anern = AnenjiStick(address="10.0.0.8"), Pi30Stick()
        anern.powerless = True
        run_bench([anenji, anern], self._five_minutes, **BOTH)
        # Every 3 s for the first 30 s, then once a minute. It was 100.
        assert anenji.dials <= 18

    def test_the_anern_still_comes_within_a_minute(self):
        anenji, anern = AnenjiStick(address="10.0.0.8"), Pi30Stick()
        anern.powerless = True

        async def run(bench):
            await asyncio.sleep(200)
            anern.powerless = False
            assert await bench.until(found(bench)) < 265

        run_bench([anenji, anern], run, **BOTH)

    def test_hosts_named_one_by_one_are_called_without_the_healthy_one(self):
        anenji, anern = AnenjiStick(address="10.0.0.8"), Pi30Stick()
        anern.powerless = True

        async def run(bench):
            await asyncio.sleep(100)
            before = anenji.dials
            await bench.until(lambda: anenji.dials > before)
            await asyncio.sleep(2)
            anern.powerless = False
            at = bench.now
            assert await bench.until(found(bench)) - at < 20
            assert anenji.dials == before + 1

        run_bench([anenji, anern], run, **BOTH, announce_target="10.0.0.8,10.0.0.9")

    def test_behind_a_router_nobody_can_be_left_out(self):
        """The healthy one dials from the gateway, so its host is not known."""
        anenji, anern = AnenjiStick(address="172.17.0.1"), Pi30Stick()
        anenji.lan, anern.powerless = "10.0.0.8", True
        nat = {"announce_target": "10.0.0.8,10.0.0.9", "advertised_ip": "10.0.0.2"}
        run_bench([anenji, anern], self._five_minutes, **BOTH, **nat)
        assert anenji.dials <= 18

    def test_a_silent_anern_while_the_anenji_was_never_seen(self):
        anenji, anern = AnenjiStick(address="10.0.0.8"), Pi30Stick(greets=False)
        anenji.powerless = True
        run_bench([anenji, anern], self._five_minutes, **BOTH)
        assert anern.dials <= 7

    def test_a_pairing_flow_does_not_wait_for_the_slow_pace(self):
        anenji, anern = AnenjiStick(address="10.0.0.8"), Pi30Stick()
        anern.powerless = True

        async def run(bench):
            await asyncio.sleep(120)
            with bench.hub.search(pi30=True):
                since = bench.now
                await asyncio.sleep(12)
                calls = [at - since for at in announces(bench, since)]
                assert calls[0] < 1 and len(calls) >= 2

        run_bench([anenji, anern], run, **BOTH)

    def test_an_anenji_while_another_one_was_never_seen(self):
        """svitgrid D-4229."""
        here, away = AnenjiStick(), AnenjiStick("away", "10.0.0.8", serial="99000000000001")
        away.powerless = True
        config = {"expected_collectors": 2, "expected_serials": (SERIAL, away.serial)}
        run_bench([here, away], self._five_minutes, **config)
        assert here.dials <= 18


class TestCommands:
    def test_the_text_of_the_reply(self):
        stick = Pi30Stick()
        stick.replies["QMOD"] = "B"

        async def run(_bench, session):
            assert await session.pi30_command("QMOD") == "B"

        with_session(run, stick)

    @pytest.mark.parametrize("kind", [{}, AT], ids=["binary", "at"])
    def test_a_nak_is_a_refusal_and_keeps_the_connection(self, kind):
        async def run(_bench, session):
            with pytest.raises(Pi30Refused):
                await session.pi30_command("PBT99")
            assert session.connected
            assert await session.pi30_command("QPI") == "PI30"

        with_session(run, Pi30Stick(**kind))

    @pytest.mark.parametrize("kind", [{}, AT], ids=["binary", "at"])
    def test_a_damaged_reply(self, kind):
        """No id tells two bare replies apart, so there the connection ends."""
        stick = Pi30Stick(**kind)
        stick.replies["QMOD"] = b"(B\x00\x00\r"

        async def run(_bench, session):
            with pytest.raises(Pi30Garbled):
                await session.pi30_command("QMOD")
            assert session.connected is stick.binary

        with_session(run, stick)

    def test_a_late_binary_reply_is_not_the_next_answer(self):
        stick = Pi30Stick()
        stick.replies.update(QMOD="B")

        async def run(_bench, session):
            stick.delay = 4.0
            with pytest.raises(Pi30Unanswered):
                await session.pi30_command("QMOD")
            stick.delay = 1.5
            assert await session.pi30_command("QPI") == "PI30"
            assert session.connected

        with_session(run, stick)

    def test_an_unanswered_bare_command_ends_the_connection(self):
        stick = Pi30Stick(**AT)
        stick.replies["QMOD"] = None

        async def run(_bench, session):
            with pytest.raises(Pi30Unanswered):
                await session.pi30_command("QMOD")
            assert not session.connected

        with_session(run, stick)

    def test_so_does_a_bare_command_whose_caller_left(self):
        stick = Pi30Stick(**AT)

        async def run(_bench, session):
            task = asyncio.create_task(session.pi30_command("QPI"))
            await asyncio.sleep(0.15)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not session.connected

        with_session(run, stick)

    def test_a_caller_that_left_the_queue_harms_nobody(self):
        async def run(_bench, session):
            first = asyncio.create_task(session.pi30_command("QPI"))
            await asyncio.sleep(0.15)
            second = asyncio.create_task(session.pi30_command("QMN"))
            await asyncio.sleep(0)
            second.cancel()
            assert await first == "PI30"
            assert session.connected
            assert await session.pi30_command("QPI") == "PI30"

        with_session(run, Pi30Stick(**AT))

    def test_a_caller_can_tell_unsent_from_unanswered(self):
        """A setter may be tried again only when it never left."""
        stick = Pi30Stick()

        async def run(_bench, session):
            stick.delay = 1.0
            sent = asyncio.create_task(session.pi30_command("PBT02"))
            await asyncio.sleep(0.15)
            queued = asyncio.create_task(session.pi30_command("PBT03"))
            await asyncio.sleep(0.15)
            stick.connection.hang_up()
            with pytest.raises(Pi30Unanswered):
                await sent
            with pytest.raises(Pi30NotSent):
                await queued
            assert stick.asked.count("PBT02") == 1 and "PBT03" not in stick.asked

        with_session(run, stick)

    def test_a_command_keeps_to_its_own_connection(self):
        stick = Pi30Stick()

        async def run(bench, session):
            stick.dial()
            await bench.until(lambda: bench.hub.session_for_pn(PN) not in (None, session))
            with pytest.raises(Pi30NotSent):
                await session.pi30_command("QPI")

        with_session(run, stick)

    def test_a_modbus_frame_goes_through_a_binary_stick_only(self):
        frame = bytes.fromhex("050613990002dd24")

        class Echo(Pi30Stick):
            def _reply(self, request):
                return request if request == frame else super()._reply(request)

        async def binary(_bench, session):
            assert await session.forward_rtu(frame) == frame

        async def at(_bench, session):
            with pytest.raises(Pi30NotSent):
                await session.forward_rtu(frame)
            assert session.connected

        with_session(binary, Echo())
        with_session(at, Pi30Stick(**AT))

    def test_an_smg_read_never_goes_to_a_binary_stick(self):
        async def run(bench, session):
            before = len(bench.of("anern"))
            with pytest.raises(TransactionFailed):
                await session.read_registers(171, 1)
            assert len(bench.of("anern")) == before

        with_session(run)

    def test_a_header_that_promises_more_than_comes_ends_the_connection(self):
        """Every later reply would be read as the rest of that frame."""
        stick = Pi30Stick()

        async def run(_bench, session):
            stick.connection.send(bytes.fromhex("0009099401f0ff04"))
            await asyncio.sleep(1)
            with pytest.raises(Pi30Unanswered):
                await session.pi30_command("QPI")
            assert not session.connected

        with_session(run, stick)

    def test_the_vendor_relay_leaves_a_pi30_stick_alone(self):
        async def run(bench, session):
            assert await session.feed_upstream(bytes.fromhex(MODBUS_171)) is False
            await bench.hub._upstream_loop(session)

        with_session(run)


class TestALongConnection:
    @pytest.mark.parametrize("kind", [{}, AT], ids=["binary", "at"])
    def test_the_heartbeat_fits_the_framing(self, kind):
        stick = Pi30Stick(**kind)

        async def run(_bench, session):
            stick.asked.clear()
            await asyncio.sleep(65)
            assert stick.asked == ["AT+HTBT?" if kind else "heartbeat"] * 3
            assert session.connected

        with_session(run, stick)

    @pytest.mark.parametrize("polled", [False, True])
    def test_a_stick_that_lost_its_power_is_let_go_and_called_back(self, polled):
        stick = Pi30Stick()

        async def run(bench, session):
            async def poll():
                while session.connected:
                    try:
                        await session.pi30_command("QPIGS")
                    except TransactionFailed:
                        await asyncio.sleep(0)

            pollers = [asyncio.create_task(poll()) for _ in range(2 if polled else 0)]
            stick.lose_power()
            lost_at = bench.now
            # A heartbeat waits behind two polls of 3 s when the line is busy.
            assert 60 <= await bench.until(lambda: not session.connected) - lost_at < 85
            assert "sent nothing for a minute" in bench.closings[-1]
            stick.powerless, stick.connection = False, None
            await bench.until(found(bench), 15)
            await asyncio.gather(*pollers)

        with_session(run, stick)

    def test_a_stick_whose_inverter_is_off_is_left_alone(self):
        stick = Pi30Stick()

        async def run(_bench, session):
            stick.replies = dict.fromkeys(("QPIGS", "QPI"))
            for _ in range(100):
                with pytest.raises(Pi30Unanswered):
                    await session.pi30_command("QPIGS")
            assert session.connected and stick.dials == 1

        with_session(run, stick)

    @pytest.mark.parametrize("greets", [True, False])
    def test_one_that_is_back_before_it_was_missed_takes_its_place(self, greets):
        stick = Pi30Stick(greets=greets)

        async def run(bench, session):
            stick.lose_power()
            await asyncio.sleep(5)
            stick.return_from_power_loss()
            at = bench.now
            await bench.until(lambda: bench.hub.session_for_pn(PN) not in (None, session))
            assert bench.now - at < (3 if greets else 36)
            assert not session.connected

        with_session(run, stick)

    def test_the_pn_of_a_connection_does_not_change(self):
        stick = Pi30Stick()

        async def run(_bench, session):
            stick.pn = "E50000200000000002"
            await asyncio.sleep(30)
            assert "heartbeat" in stick.asked
            assert session.collector_pn == PN

        with_session(run, stick)


def test_the_bench_frames_a_reply_as_the_public_one():
    assert pi30_reply("PI30").hex() == "28504933309a0b0d"


class TestALateReply:
    """A real stick may put the id of the newest request on it."""

    def test_a_command_can_wait_until_none_can_come(self):
        stick = Pi30Stick()
        stick.replies["QPIGS"] = None

        async def run(bench, session):
            assert session.late_s == 0
            with pytest.raises(Pi30Unanswered):
                await session.pi30_command("QPIGS")
            assert session.late_s == 8
            silent_at = bench.now
            await session.pi30_command("QMN")
            assert bench.now - silent_at < 1, "a reading does not wait"
            await session.pi30_command("QMN", after_late=True)
            assert 8 <= bench.now - silent_at < 9
            assert session.late_s == 0

        with_session(run, stick)

    def test_a_cancelled_command_counts_as_unanswered(self):
        stick = Pi30Stick()
        stick.replies["QPIGS"] = None

        async def run(_bench, session):
            task = asyncio.create_task(session.pi30_command("QPIGS"))
            await asyncio.sleep(1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert session.late_s == 8

        with_session(run, stick)

    @pytest.mark.parametrize("busy", ["line", "late"])
    def test_a_command_that_got_no_turn_never_left(self, busy):
        stick = Pi30Stick()
        stick.replies["QPIGS"] = None

        async def run(bench, session):
            reading = asyncio.create_task(session.pi30_command("QPIGS"))
            await asyncio.sleep(0.1 if busy == "line" else 3.5)
            asked_at = bench.now
            with pytest.raises(Pi30NotSent):
                await session.pi30_command("PEa", turn_s=2, after_late=True)
            assert bench.now - asked_at < 2.1
            await asyncio.gather(reading, return_exceptions=True)
            assert "PEa" not in stick.asked
            assert await session.pi30_command("QMN") == "VMII-NXPW5KW", "the turn was given back"

        with_session(run, stick)


class TestHowLongAStickIsAway:
    def test_here_lost_and_never_here(self):
        stick = Pi30Stick()
        stick.redials = False

        async def run(bench, session):
            assert bench.hub.away_for(PN) is None
            assert bench.hub.away_for("E5000099") == pytest.approx(bench.now)
            await asyncio.sleep(100)
            assert bench.hub.away_for("E5000099") == pytest.approx(bench.now), "since the start"
            assert bench.another_hub().away_for(PN) is None, "a hub that never started"
            await session.close("a silence")
            assert bench.hub.away_for(PN) == 0
            stick.powerless = True
            await asyncio.sleep(10)
            assert bench.hub.away_for(PN) == pytest.approx(10, abs=0.5)

        with_session(run, stick)
