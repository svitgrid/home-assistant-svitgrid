"""A PI30 inverter behind a Wi-Fi stick, through the hub (svitgrid D-3743).

The hub runs with its production waits, on virtual time (`eybond_bench`).
"""

import asyncio

import pytest

from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming
from custom_components.svitgrid.eybond_at.session import (
    Pi30Garbled,
    Pi30NotSent,
    Pi30Refused,
    Pi30Unanswered,
    TransactionFailed,
)
from custom_components.svitgrid.eybond_at.setup import EYBOND_PROTOCOL, hub_config_from

from .eybond_bench import SERIAL, AnenjiStick, run_bench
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
            return run_bench([anenji], lambda _bench: asyncio.sleep(90), **config).tape

        assert tape(**BOTH) == tape(**ANENJI_ONLY)

    def test_the_start_of_a_greeting_and_no_more_is_closed(self):
        class Cut(Pi30Stick):
            def greet(self, connection):
                connection.send(b"\x00\x01\x01")

        async def run(bench):
            assert await bench.until(lambda: bench.closings) < 6
            assert "neither Modbus nor PI30" in bench.closings[0]

        run_bench([Cut()], run, **OURS)

    def test_a_running_hub_looks_for_one_while_pairing(self):
        stick = Pi30Stick()

        async def run(bench):
            with bench.hub.pairing_pi30():
                stick.dial()
                await bench.until(found(bench))
            stick.dial()
            await asyncio.sleep(5)
            assert not found(bench)()

        anenji = AnenjiStick(address="10.0.0.8")
        run_bench([anenji, stick], run, **ANENJI_ONLY)

    def test_the_stored_pn_is_what_makes_a_station_look(self):
        config = hub_config_from(
            [
                {"protocol": EYBOND_PROTOCOL, "inverter_serial": SERIAL},
                {"protocol": EYBOND_PROTOCOL, "collector_pn": PN},
            ]
        )
        assert (config.expected_serials, config.expected_pns) == ((SERIAL,), (PN,))
        assert config.probe_pi30 is False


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

    @pytest.mark.parametrize("count", [2, 4])
    @pytest.mark.parametrize("kind", [{"greets": False}, {**AT, "delay": 2.5}])
    def test_silent_sticks_behind_one_address_all_get_their_turn(self, kind, count):
        pns = tuple(f"E5000020000000000{i}" for i in range(count))

        async def run(bench):
            await bench.until(lambda: all(bench.hub.session_for_pn(pn) for pn in pns), 90)

        sticks = [Pi30Stick(pn, pn=pn, **kind) for pn in pns]
        run_bench(sticks, run, expected_collectors=count, expected_pns=pns)
        assert [s.dials for s in sticks] == [1] * count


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
