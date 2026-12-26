"""Settings of an Anern through its Wi-Fi stick (svitgrid D-3743).

The production waits, on virtual time. The stick keeps what it is told.
"""

import asyncio
import json
from pathlib import Path

import pytest

from custom_components.svitgrid.executors import pi30_stick_executor as module
from custom_components.svitgrid.executors.pi30_stick_executor import (
    Pi30StickExecutor,
    SnapshotFailed,
)
from custom_components.svitgrid.eybond_at.pi30_settings import REFUSAL_CODES
from custom_components.svitgrid.eybond_at.session import LATE_MS, Pi30Unanswered

from .eybond_bench import run_bench
from .eybond_pi30_stick import PN, QPIRI_4200, AnernStick

pytestmark = pytest.mark.usefixtures("socket_enabled")

OURS = {"expected_collectors": 1, "expected_pns": (PN,)}
UNIT = ["QMN", "QPIRI", "QFLAG", "QID"]
OPTIONAL = ["QFLAG", "QMOD", "QMCHGCR", "QMUCHGCR", "QID"]
GARBLED = b"(ACK\x00\x00\r"
VECTORS = json.loads((Path(__file__).parent / "fixtures/anern_held_values.json").read_text())


def with_stick(scenario, stick=None, *, model="anern_evo_6200", **kw):
    """Runs `scenario(bench, stick, executor)` once the stick is identified."""
    stick = stick or AnernStick()

    async def run(bench):
        await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
        stick.asked.clear()
        await scenario(bench, stick, Pi30StickExecutor(hub=bench.hub, pn=PN, model_id=model, **kw))

    run_bench([stick], run, **OURS)
    return stick


def write_once(key, value, stick=None, **kw):
    """The result of one write, and how long it took."""
    out = {}

    async def run(bench, _stick, executor):
        began = bench.now
        out["result"] = await executor.write(key, value)
        out["took"] = bench.now - began

    stick = with_stick(run, stick, **kw)
    return out["result"], stick, out["took"]


def failed(result, code, held=None):
    assert (result["ok"], result["error"], result["held"]) == (False, code, held)
    assert code in REFUSAL_CODES | {"bus_busy"}, "a code that the app knows"


class TestAWrite:
    def test_it_reads_the_inverter_and_reads_back(self):
        seen = []
        result, stick, took = write_once("buzzer", 0, on_read_back=lambda *a: seen.append(a))
        assert result == {"ok": True, "key": "buzzer", "settings": {"buzzer": 0}, "held": 0}
        assert stick.asked == [*UNIT, "PDa", "QFLAG"]
        assert seen == [("QFLAG", "EkuvxyzDbja")]
        assert took < 3

    def test_every_shared_case_ends_as_it_says(self):
        for case in VECTORS["cases"]:
            unit = next(u for u in VECTORS["units"] if u["name"] == case["unit"])
            stick = AnernStick(
                qpiri=unit["qpiri"], qflag=unit["qflag"], binary=unit["framing"] == "binary"
            )
            result, _, _ = write_once(case["key"], case["value"], stick, model=unit["modelId"])
            if "refused" in case:
                assert (result["ok"], result["error"]) == (False, case["refused"]), case
            else:
                assert result["ok"], (case, result)
                assert result["settings"][case["key"]] == pytest.approx(case["value"])
            wire = "CSO" if "modbus" in case else case.get("wire")
            assert stick.setters == ([wire] if wire else []), case

    def test_a_held_value_sends_nothing(self):
        result, stick, _ = write_once("buzzer", 1)
        assert (result["ok"], result["skipped"]) == (True, "already_held")
        assert result["settings"] == {"buzzer": 1}
        assert stick.setters == []

    def test_a_refusal_of_the_planner_sends_nothing(self):
        result, stick, _ = write_once("backToGridVoltage", 41)
        failed(result, "pi30_out_of_range", 46)
        assert stick.setters == []

    def test_cso_goes_out_as_modbus_and_qpiri_confirms_it(self):
        result, stick, _ = write_once("chargerPriority", 0)
        assert result["settings"] == {"chargerPriority": 0}
        assert stick.asked == [*UNIT, "CSO", "QPIRI"]
        sent = [what for _, what in stick.bench.of("anern")]
        assert any(what.endswith("0506139900005ce5") for what in sent)

    def test_an_ack_is_not_a_success(self):
        stick = AnernStick()
        stick.on["PDa"] = lambda _c: "ACK"
        result, stick, _ = write_once("buzzer", 0, stick)
        failed(result, "pi30_not_kept", 1)
        assert stick.setters == ["PDa"]

    def test_a_modbus_answer_is_not_a_success_either(self):
        stick = AnernStick()
        held = " ".join(stick.fields)
        stick.on["QPIRI"] = lambda _c: held
        result, stick, _ = write_once("chargerPriority", 0, stick)
        assert result["error"] == "pi30_not_kept" and result["held"] is not None
        assert stick.setters == ["CSO"]

    def test_a_nak_is_refused_with_no_read_back(self):
        stick = AnernStick()
        stick.on["PDa"] = lambda _c: "NAK"
        result, stick, _ = write_once("buzzer", 0, stick)
        failed(result, "pi30_write_refused", 1)
        assert stick.asked == [*UNIT, "PDa"]


class TestTheChargeCurrent:
    @pytest.mark.parametrize(
        ("value", "setters", "error"),
        [(70, ["MCHGC070", "MNCHGC0070"], None), (80, ["MCHGC080"], "pi30_write_refused")],
    )
    def test_a_refused_one_goes_out_the_other_way_if_it_is_listed(self, value, setters, error):
        stick = AnernStick()
        stick.on["MCHGC"] = lambda _c: "NAK"
        result, stick, _ = write_once("maxChargeCurrent", value, stick)
        assert result.get("error") == error
        assert stick.setters == setters

    def test_a_damaged_reply_is_read_back_and_never_sent_the_other_way(self):
        stick = AnernStick()
        stick.on["MCHGC"] = lambda _c: GARBLED
        result, stick, _ = write_once("maxChargeCurrent", 70, stick)
        failed(result, "pi30_write_refused", 60)
        assert stick.setters == ["MCHGC070"]


class TestASetterWithNoGoodAnswer:
    @pytest.mark.parametrize("answer", [None, GARBLED])
    def test_it_landed(self, answer):
        stick = AnernStick()
        stick.on["PDa"] = lambda c: (stick.apply(c), answer)[1]
        result, stick, _ = write_once("buzzer", 0, stick)
        assert result["ok"] and result["settings"] == {"buzzer": 0}
        assert stick.setters == ["PDa"]

    def test_a_silent_one_that_did_not_land_is_unknown(self):
        """It can still land: only the phone's owner may send it again."""
        stick = AnernStick()
        stick.on["PDa"] = lambda _c: None
        result, stick, took = write_once("buzzer", 0, stick)
        failed(result, "pi30_write_unconfirmed")
        assert stick.setters == ["PDa"]
        assert took < 12

    def test_its_late_ack_is_not_taken_for_the_read_back(self):
        stick = AnernStick()

        def late(command):
            stick.apply(command)
            return None

        stick.on["PDa"] = late
        real, seen = stick.answer, []

        def answer(command):
            # The late ACK of the setter comes in place of the first read-back.
            if command == "QFLAG" and stick.setters and not seen:
                seen.append(command)
                return "ACK"
            return real(command)

        stick.answer = answer
        result, _, _ = write_once("buzzer", 0, stick)
        assert seen and result["ok"]

    def test_the_next_setter_waits_until_its_late_ack_cannot_come(self):
        stick = AnernStick()
        stick.on["PDa"] = lambda _c: None
        out = {}

        async def run(bench, stick, executor):
            await executor.write("buzzer", 0)
            session = bench.hub.session_for_pn(PN)
            out["late"] = session.late_s
            began = bench.now
            assert (await executor.write("backlight", 0))["ok"]
            out["took"] = bench.now - began

        with_stick(run, stick)
        assert stick.setters == ["PDa", "PDx"]
        # The setter was silent for 3 s, and the read-backs took 3 s of the 8.
        assert out["late"] > 3 and out["took"] >= out["late"]

    def test_a_silent_reading_in_the_middle_holds_the_setter_back_too(self):
        stick = AnernStick()
        stick.on["QPIGS"] = lambda _c: None
        out = {}

        async def run(bench, stick, executor):
            session = bench.hub.session_for_pn(PN)
            stick.on["QID"] = lambda _c: (
                out.setdefault("reading", asyncio.ensure_future(session.pi30_command("QPIGS")))
                and "96332309100452"
            )
            stick.on["PDa"] = lambda c: (out.update(late=session.late_s), stick.apply(c))[1]
            assert (await executor.write("buzzer", 0))["ok"]
            with pytest.raises(Pi30Unanswered):
                await out["reading"]

        with_stick(run, stick)
        assert stick.asked == [*UNIT, "QPIGS", "PDa", "QFLAG"]
        assert out["late"] == 0

    @pytest.mark.parametrize("binary", [True, False])
    def test_a_lost_connection_is_unknown_and_never_tried_again(self, binary):
        stick = AnernStick(binary=binary)
        stick.on["PDa"] = lambda _c: stick.dial()
        result, stick, took = write_once("buzzer", 0, stick)
        failed(result, "pi30_write_unconfirmed")
        assert stick.setters == ["PDa"]
        assert took < 12

    def test_another_inverter_that_comes_back_is_not_asked(self):
        """It holds the value, which says nothing about the one written to."""
        stick = AnernStick()

        def swapped(_command):
            stick.fields = QPIRI_4200.split()
            stick.flags = "EkuvxyzDabj"
            stick.dial()

        stick.on["PDa"] = swapped
        result, stick, _ = write_once("buzzer", 0, stick)
        failed(result, "pi30_write_unconfirmed")

    def test_nor_is_another_model_on_the_same_connection(self):
        stick = AnernStick()

        def swapped(command):
            stick.fields = QPIRI_4200.split()
            return stick.apply(command)

        stick.on["POP"] = swapped
        result, stick, _ = write_once("outputPriority", 2, stick)
        failed(result, "pi30_write_unconfirmed")
        assert stick.setters == ["POP02"]


class TestTheLateReplyOutlivesTheConnection:
    """The stick can bring the ACK of a setter to its next connection."""

    @pytest.mark.parametrize("binary", [True, False])
    def test_a_redial(self, binary):
        stick = AnernStick(binary=binary)
        at = {}

        def silent(_command):
            at["first"] = stick.bench.now
            stick.dial()

        def answers(command):
            at["next"] = stick.bench.now
            return stick.apply(command)

        stick.on |= {"PDa": silent, "PDx": answers}

        async def run(_bench, stick, executor):
            failed(await executor.write("buzzer", 0), "pi30_write_unconfirmed")
            assert (await executor.write("backlight", 0))["ok"]

        with_stick(run, stick)
        assert stick.setters == ["PDa", "PDx"]
        assert at["next"] - at["first"] >= LATE_MS / 1000

    def test_a_hub_that_stops_and_the_one_after_it(self):
        """A reload of the entry in the middle of a write."""
        stick = AnernStick()
        stick.on["PDa"] = lambda _c: None

        async def run(bench, stick, executor):
            write = asyncio.ensure_future(executor.write("buzzer", 0))
            await bench.until(lambda: stick.setters)
            began = bench.now
            await bench.hub.stop()
            failed(await write, "pi30_write_unconfirmed")
            assert bench.now - began < 5
            bench.hub = bench.another_hub()
            await bench.hub.start()
            await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
            again = Pi30StickExecutor(hub=bench.hub, pn=PN, model_id="anern_evo_6200")
            assert (await again.write("backlight", 0))["ok"]
            assert bench.now - began >= LATE_MS / 1000

        assert with_stick(run, stick).setters == ["PDa", "PDx"]


class TestTheLineBeforeTheSetter:
    def test_one_silence_is_asked_again(self):
        stick = AnernStick()
        silences = [None]
        stick.on["QPIRI"] = lambda _c: silences.pop() if silences else " ".join(stick.fields)
        began = []
        stick.on["QMN"] = lambda _c: (began.append(stick.bench.now), stick.replies["QMN"])[1]
        result, stick, _ = write_once("buzzer", 0, stick)
        assert result["ok"] and stick.setters == ["PDa"]
        assert began[-1] - began[-2] > 8, "not before the late reply can no longer come"

    @pytest.mark.parametrize("command", ["QMN", "QPIRI"])
    @pytest.mark.parametrize(
        ("answer", "code"), [(None, "pi30_stick_offline"), (GARBLED, "pi30_not_read")]
    )
    def test_a_unit_that_cannot_be_read(self, command, answer, code):
        stick = AnernStick()
        stick.on[command] = lambda _c: answer
        result, stick, took = write_once("buzzer", 0, stick)
        failed(result, code)
        assert stick.setters == [] and took < 60

    def test_the_connection_goes_before_the_setter(self):
        stick = AnernStick()
        dialled = []

        def once(_command):
            if not dialled:
                dialled.append(stick.dial())
            return stick.flags

        stick.on["QFLAG"] = once
        result, stick, _ = write_once("buzzer", 0, stick)
        assert result["ok"] and stick.setters == ["PDa"]

    @pytest.mark.parametrize(
        "change",
        [
            lambda s: s.replies.update(QMN="VMIII-6200"),
            lambda s: s.replies.update(QMN="NAK"),
            lambda s: s.fields.__setitem__(slice(None), QPIRI_4200.split()),
        ],
    )
    def test_another_inverter(self, change):
        stick = AnernStick()

        async def run(_bench, stick, executor):
            change(stick)
            failed(await executor.write("buzzer", 0), "pi30_identity_changed")

        assert with_stick(run, stick).setters == []

    def test_the_same_model_with_another_qid(self):
        async def run(_bench, stick, executor):
            assert (await executor.write("buzzer", 0))["ok"]
            stick.replies["QID"] = "96332309100999"
            failed(await executor.write("buzzer", 1), "pi30_identity_changed")
            # The page moves to it with the next snapshot.
            await executor.read_snapshot()
            assert (await executor.write("buzzer", 1))["ok"]

        assert with_stick(run).setters == ["PDa", "PEa"]

    def test_a_qid_that_came_damaged_once_is_still_learned(self):
        stick = AnernStick()
        damaged = [GARBLED]
        stick.on["QID"] = lambda _c: damaged.pop() if damaged else stick.replies["QID"]

        async def run(_bench, stick, executor):
            assert (await executor.write("buzzer", 0))["ok"]
            stick.replies["QID"] = "96332309100999"
            failed(await executor.write("buzzer", 1), "pi30_identity_changed")

        assert with_stick(run, stick).setters == ["PDa"]

    def test_an_inverter_with_no_qid(self):
        stick = AnernStick(qid=None)

        async def run(_bench, stick, executor):
            assert (await executor.write("buzzer", 0))["ok"]
            assert (await executor.write("buzzer", 1))["ok"]

        assert with_stick(run, stick).asked.count("QID") == 1

    def test_unread_flags_block_a_flag_and_nothing_else(self):
        stick = AnernStick(qflag=None)
        failed(write_once("buzzer", 0, stick)[0], "pi30_not_read")
        stick = AnernStick(qflag=None)
        assert write_once("outputPriority", 2, stick)[0]["ok"]

    @pytest.mark.parametrize("answer", [None, GARBLED])
    def test_on_at_text_an_optional_query_costs_one_connection(self, answer):
        stick = AnernStick(binary=False)
        stick.on["QFLAG"] = lambda _c: answer
        result, stick, took = write_once("outputPriority", 2, stick)
        assert result["ok"] and stick.setters == ["POP02"]
        assert stick.asked.count("QFLAG") == 1
        assert took < 45


class TestAStickThatIsAway:
    def test_never_here(self):
        async def run(bench):
            executor = Pi30StickExecutor(hub=bench.hub, pn=PN, model_id="anern_evo_6200")
            failed(await executor.write("buzzer", 0), "pi30_stick_offline")
            assert bench.now == pytest.approx(40, abs=0.5), "counted from the start"
            failed(await executor.write("buzzer", 0), "pi30_stick_offline")
            assert bench.now == pytest.approx(40, abs=0.5)

        run_bench([], run, **OURS)

    @pytest.mark.parametrize(("gone_s", "waits_s"), [(5, 35), (39, 1), (60, 0)])
    def test_the_wait_is_counted_from_the_loss(self, gone_s, waits_s):
        async def run(bench, stick, executor):
            stick.powerless = True
            stick.connection.hang_up()
            await asyncio.sleep(gone_s)
            began = bench.now
            failed(await executor.write("buzzer", 0), "pi30_stick_offline")
            assert bench.now - began == pytest.approx(waits_s, abs=0.5)

        with_stick(run)

    def test_it_comes_back(self):
        async def run(bench, stick, executor):
            stick.powerless = True
            stick.connection.hang_up()
            asyncio.get_running_loop().call_later(20, stick.return_from_power_loss)
            result = await executor.write("buzzer", 0)
            assert result["ok"]
            assert 20 < bench.now < 35

        assert with_stick(run).setters == ["PDa"]

    def test_it_lost_its_power_and_left_a_dead_connection(self):
        async def run(_bench, stick, executor):
            stick.lose_power()
            asyncio.get_running_loop().call_later(25, stick.return_from_power_loss)
            assert (await executor.write("buzzer", 0))["ok"]

        assert with_stick(run).setters == ["PDa"]

    @pytest.mark.parametrize("asked_first", [True, False])
    def test_a_write_that_queued_waits_less_for_the_stick(self, asked_first):
        """Both waits come out of one budget, or the app gives up first."""

        async def run(bench, stick, executor):
            def leave(_command=None):
                stick.powerless = True
                stick.connection.hang_up()

            if asked_first:
                stick.on["QMN"] = leave
            else:
                asyncio.get_running_loop().call_later(38, leave)
            await executor._lock.acquire()
            asyncio.get_running_loop().call_later(40, executor._lock.release)
            began = bench.now
            failed(await executor.write("buzzer", 0), "pi30_stick_offline")
            assert bench.now - began == pytest.approx(45, abs=1)

        with_stick(run)

    @pytest.mark.parametrize("binary", [True, False])
    def test_the_app_never_gives_up_first(self, binary):
        """The worst that is left of the app's 100 s."""

        async def run(bench, stick, executor):
            stick.lose_power()
            began = bench.now
            first = asyncio.ensure_future(executor.write("buzzer", 0))
            await asyncio.sleep(0)
            second = await executor.write("backlight", 0)
            assert second["error"] in ("pi30_stick_offline", "bus_busy")
            assert (await first)["error"] == "pi30_stick_offline"
            assert bench.now - began < 95

        with_stick(run, AnernStick(binary=binary, delay=2.5))


class TestTakingTurns:
    def test_two_writes(self):
        async def run(_bench, _stick, executor):
            results = await asyncio.gather(
                executor.write("buzzer", 0), executor.write("backlight", 0)
            )
            assert all(r["ok"] for r in results)

        stick = with_stick(run)
        assert stick.asked == [*UNIT, "PDa", "QFLAG", *UNIT, "PDx", "QFLAG"]

    def test_a_write_that_never_gets_its_turn(self):
        async def run(bench, stick, executor):
            await executor._lock.acquire()
            failed(await executor.write("buzzer", 0), "bus_busy")

        assert "QMN" not in with_stick(run).asked

    def test_no_setter_leaves_without_the_time_to_confirm_it(self, monkeypatch):
        monkeypatch.setattr(module, "WRITE_S", 12.0)
        result, stick, _ = write_once("buzzer", 0)
        failed(result, "bus_busy")
        assert stick.asked == UNIT

    def test_a_snapshot_makes_way(self):
        stick = AnernStick(delay=1)

        async def run(_bench, stick, executor):
            snapshot = asyncio.ensure_future(executor.read_snapshot())
            await asyncio.sleep(2.5)
            assert (await executor.write("buzzer", 0))["ok"]
            with pytest.raises(SnapshotFailed, match="a write came first"):
                await snapshot

        with_stick(run, stick)
        assert stick.asked[:7] == ["QMN", "QPIRI", "QFLAG", *UNIT]


class TestASnapshot:
    def read(self, stick=None, times=1, pause_s=0, **kw):
        bodies = []

        async def run(_bench, stick, executor):
            for _ in range(times):
                stick.asked.clear()
                try:
                    bodies.append(await executor.read_snapshot())
                except SnapshotFailed as err:
                    bodies.append(str(err))
                await asyncio.sleep(pause_s)

        return bodies, with_stick(run, stick, **kw)

    def test_the_body_is_the_one_of_the_api(self):
        (body,), stick = self.read()
        assert body == {
            "protocol": "pi30",
            "qpiri": " ".join(stick.fields),
            "qflag": "EakuvxyzDbj",
            "qmod": "B",
            "qmchgcr": "010 020 060 070",
            "qmuchgcr": "002 010",
            "framing": "binary",
            "collectorPn": PN,
        }
        assert stick.asked == ["QMN", "QPIRI", *OPTIONAL]

    def test_a_damaged_or_refused_part_is_left_out(self):
        stick = AnernStick(qflag="Eak", binary=False)
        stick.replies |= {"QMOD": "NAK", "QMCHGCR": "ACK"}
        (body,), _ = self.read(stick)
        assert set(body) == {"protocol", "qpiri", "qmuchgcr", "framing", "collectorPn"}
        assert body["framing"] == "at"

    @pytest.mark.parametrize(
        "change",
        [
            lambda s: s.replies.update(QMN="VMIII-6200"),
            lambda s: s.fields.__setitem__(slice(None), QPIRI_4200.split()),
            lambda s: s.fields.pop(),
            lambda s: s.on.update(QPIRI=lambda _c: None),
        ],
    )
    def test_nothing_partial_and_nothing_of_another_inverter(self, change):
        stick = AnernStick()
        stick.fields = stick.fields[:25]
        change(stick)
        (body,), _ = self.read(stick)
        assert isinstance(body, str)

    def test_a_query_that_stays_silent_is_left_out_for_an_hour(self):
        stick = AnernStick()
        asked = []
        stick.on["QMOD"] = lambda _c: asked.append(round(stick.bench.now / 60))
        bodies, _ = self.read(stick, times=16, pause_s=300)
        assert all("qmod" not in b and "qflag" in b for b in bodies)
        assert len(asked) == 3 and asked[2] - asked[1] >= 60

    def test_on_at_text_a_silent_query_costs_one_connection(self):
        stick = AnernStick(binary=False)
        stick.on["QMOD"] = lambda _c: None
        (body,), stick = self.read(stick)
        assert "qmod" not in body and "qflag" in body
        assert stick.dials == 2

    def test_another_inverter_that_comes_back_in_the_middle(self):
        """Half of the settings would be those of the first."""
        stick = AnernStick(binary=False)

        async def run(_bench, stick, executor):
            await executor.read_snapshot()

            def swapped(_command):
                stick.replies["QID"] = "96332309100999"

            stick.on["QMOD"] = swapped
            with pytest.raises(SnapshotFailed, match="another inverter"):
                await executor.read_snapshot()

        with_stick(run, stick)

    def test_no_stick(self):
        async def run(bench):
            executor = Pi30StickExecutor(hub=bench.hub, pn=PN, model_id="anern_evo_6200")
            with pytest.raises(SnapshotFailed):
                await executor.read_snapshot()

        run_bench([], run, **OURS)


class TestDispatch:
    def test_only_a_setting_of_the_owner(self):
        async def run(_bench, _stick, executor):
            payload = {"inverterId": "i", "setting": "buzzer", "value": 0}
            assert (await executor.dispatch("set_inverter_setting", payload))["ok"]
            for command in (
                "set_battery_charge", "set_work_mode", "apply_priority_profile",
                "set_pi30_thresholds", "read_inverter_settings",
            ):  # fmt: skip
                with pytest.raises(NotImplementedError):
                    await executor.dispatch(command, {})

        assert with_stick(run).setters == ["PDa"]
