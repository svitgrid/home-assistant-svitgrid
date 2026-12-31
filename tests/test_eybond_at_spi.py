"""The protocol of an Anern SPI (svitgrid D-3743), from the fixture that the
phone reads too. The cases are those of its `spi_test.dart`."""

import json
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at.pi30_line import (
    BinaryFramingError,
    build_heartbeat,
    take_binary_frame,
)
from custom_components.svitgrid.eybond_at.spi import (
    SpiIdentity,
    SpiLine,
    SpiProtocolError,
    SpiQuery,
    decode_q1,
    decode_rb,
    decode_rh,
    decode_solar,
    identify,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "spi_frames.json").read_text())
UNITS, TRAP = FIXTURE["units"], FIXTURE["header_trap"]
ANERN, OTHER = UNITS
SOLAR = SpiQuery.SOLAR


def query_of(reply: dict) -> SpiQuery:
    return SOLAR if reply["command"] == "solar" else SpiQuery[reply["command"]]


def wires(unit: dict, command: str) -> list[bytes]:
    return [bytes.fromhex(r["reply"]) for r in unit["replies"] if r["command"] == command]


def wire(command: str, unit: dict = ANERN) -> bytes:
    return wires(unit, command)[0]


def tid_of(frame: bytes) -> int:
    tid = int.from_bytes(frame[:2], "big")
    return 0xF000 if tid == 0xAABB else tid


def body_of(query: SpiQuery, frame: bytes) -> bytes:
    line = SpiLine()
    line.ask(query, tid_of(frame))
    body = line.add(frame)
    assert body is not None
    return body


def first(command: str, unit: dict = ANERN) -> bytes:
    query = SOLAR if command == "solar" else SpiQuery[command]
    return body_of(query, wire(command, unit))


def changed(data: bytes, at: int, value: int) -> bytes:
    return data[:at] + bytes([value]) + data[at + 1 :]


def fails(code: str):
    return pytest.raises(SpiProtocolError, match=rf"^{code}\b")


@pytest.mark.parametrize(
    ("query", "tid", "sent"),
    [
        (SpiQuery.MP, 1, "000102ff0006ff044d50010d"),
        (SpiQuery.Q1, 2, "000202ff0006ff045131010d"),
        (SpiQuery.MD, 3, "000302ff0006ff044d44010d"),
        (SpiQuery.RH, 3, "000302ff0006ff045248010d"),
        (SpiQuery.F, 3, "000302ff0005ff0446010d"),
        (SpiQuery.RB, 3, "000302ff0006ff045242010d"),
        (SOLAR, 3, "5aa502000000000000000000000000000000000002"),
    ],
)
def test_the_requests_are_the_recorded_ones(query, tid, sent):
    assert SpiLine().ask(query, tid).hex() == sent


def test_there_is_no_request_that_writes():
    assert {q.command for q in SpiQuery} == {"MD", "F", "MP", "Q1", "RH", "RB", ""}


def test_a_request_never_has_the_number_that_a_solar_reply_starts_with():
    with pytest.raises(ValueError):
        SpiLine().ask(SpiQuery.Q1, 0xAABB)


def test_requests_go_one_at_a_time():
    line = SpiLine()
    line.ask(SpiQuery.Q1, 0xF000)
    with pytest.raises(RuntimeError):
        line.ask(SOLAR, 0xF001)
    line.cancel()
    line.ask(SOLAR, 0xF001)


def _decoded(query: SpiQuery, body: bytes) -> dict:
    if query is SpiQuery.Q1:
        s = decode_q1(body)
        return {
            "inputVolts": s.input_volts,
            "outputVolts": s.output_volts,
            "loadPercent": s.load_percent,
            "hertz": s.hertz,
            "blockVolts": s.block_volts,
            "temperature": s.temperature,
            "inverterOn": s.inverter_on,
            "fault": s.fault,
            "mainsPresent": s.mains_present,
            "mainsConnected": s.mains_connected,
            "batteryLow": s.battery_low,
            "hasSolar": s.has_solar,
            "errorCode": s.error_code,
        }
    if query is SpiQuery.RH:
        return {"currentTrusted": decode_rh(body)}
    if query is SpiQuery.RB:
        b = decode_rb(body, current_trusted=True)
        if b is None:
            return {"linkLost": True}
        return {
            "volts": b.volts,
            "soc": b.soc,
            "amps": b.amps,
            "watts": b.watts,
            "cellTemperature": b.cell_temperature,
        }
    if query is SOLAR:
        s = decode_solar(body)
        return {
            "volts": s.volts,
            "watts": s.watts,
            "batteryVolts": s.battery_volts,
            "temperature": s.temperature,
            "mode": s.mode,
            "todayKwh": s.today_kwh,
            "totalKwh": s.total_kwh,
            "fault": s.fault,
        }
    return {}


REPLIES = [(u["name"], r) for u in UNITS for r in u["replies"]]


@pytest.mark.parametrize(
    "reply", [r for _, r in REPLIES], ids=[f"{n}-{r['command']}" for n, r in REPLIES]
)
def test_each_recorded_reply(reply):
    query = query_of(reply)
    got = _decoded(query, body_of(query, bytes.fromhex(reply["reply"])))
    assert {k: got[k] for k in reply["expect"]} == reply["expect"]


def test_single_bytes_and_a_late_reply_change_nothing():
    q1, late, solar = wire("Q1"), wire("MP"), wire("solar")
    line = SpiLine()
    line.ask(SpiQuery.Q1, 2)
    got = [b for x in late + solar + q1 if (b := line.add(bytes([x]))) is not None]
    assert got == [first("Q1")]
    line.ask(SOLAR, 3)
    settings = bytes.fromhex(FIXTURE["solar_settings_reply"])
    assert line.add(late + settings + solar) == solar


def test_heartbeats_go_to_the_caller_whether_or_not_something_is_asked():
    beat, others = build_heartbeat(2), []
    line = SpiLine(others.append)
    assert line.add(wire("solar") + beat) is None
    line.ask(SpiQuery.Q1, 2)
    assert line.add(beat + wire("Q1") + beat) is not None
    assert [f.function for f in others] == [1, 1, 1]


@pytest.mark.parametrize("trap", TRAP, ids=[t["what"] for t in TRAP])
def test_a_solar_reply_that_looks_like_a_header(trap):
    frame = bytes.fromhex(trap["reply"])
    # The trap is real: the header parser takes these bytes, or gives up.
    if trap["volts"] < 50:
        assert frame[7] == 4 and take_binary_frame(frame)[0] is not None
    else:
        with pytest.raises(BinaryFramingError):
            take_binary_frame(frame)
    for pieces in ([frame], [frame[:3], frame[3:8], frame[8:]]):
        line = SpiLine()
        line.ask(SOLAR, 0xF000)
        (body,) = [b for p in pieces if (b := line.add(p)) is not None]
        solar = decode_solar(body)
        assert (solar.watts, solar.volts) == (trap["watts"], trap["volts"])
    line = SpiLine()
    line.ask(SpiQuery.Q1, 2)
    assert line.add(frame + wire("Q1")) is not None, "a late one is skipped"


@pytest.mark.parametrize(
    "odd", FIXTURE["odd_replies_to_the_solar_request"], ids=lambda o: o["what"]
)
def test_the_odd_replies_to_the_solar_request(odd):
    line, data = SpiLine(), bytes.fromhex(odd["reply"])
    line.ask(SOLAR, 0xF000)
    if odd["error"]:
        with fails(odd["error"]):
            line.add(data)
    else:
        assert line.add(data) is None
        line.cancel()
    line.ask(SOLAR, 0xF001)
    assert line.add(wire("solar")) is not None, "the next request starts clean"


def test_a_refusal_inside_the_header():
    line = SpiLine()
    line.ask(SpiQuery.RB, 2)
    with fails("nak"):
        line.add(bytes.fromhex("000202ff0006ff044e414b0d"))


@pytest.mark.parametrize("command", ["Q1", "RH", "RB", "solar"])
def test_a_changed_byte_is_seen(command):
    frame = wire(command)
    query = SOLAR if command == "solar" else SpiQuery[command]
    for i in range(4 if query is SOLAR else 8, len(frame)):
        line = SpiLine()
        line.ask(query, tid_of(frame))
        with pytest.raises(SpiProtocolError):
            line.add(changed(frame, i, frame[i] ^ 0x01))


def test_a_reply_of_another_length_and_a_stream_out_of_step():
    line = SpiLine()
    line.ask(SpiQuery.Q1, 1)
    with fails("length"):
        line.add(wire("MP"))
    line.ask(SpiQuery.Q1, 1)
    with fails("shape"):
        line.add(b"\xff" * 8)


def test_text_that_is_no_number():
    for at, value in ((0, 0x41), (37, 0x32)):
        with fails("shape"):
            decode_q1(changed(first("Q1"), at, value))


def test_no_load_on_battery_is_no_measurement():
    q1 = first("Q1")
    assert decode_q1(q1).load_percent is None
    assert decode_q1(changed(q1, 40, 0x30)).load_percent == 0


def test_a_current_that_the_unit_does_not_vouch_for_is_left_out():
    b = decode_rb(first("RB"), current_trusted=False)
    assert (b.amps, b.watts, b.volts, b.soc) == (None, None, 53.4, 81)
    assert decode_rh(changed(first("RH"), 8, 0)) is False


def test_an_empty_pack_is_not_a_lost_bms():
    rb = first("RB")
    assert decode_rb(changed(rb, 2, 0), current_trusted=True).soc == 0
    with fails("shape"):
        decode_rb(changed(rb, 2, 101), current_trusted=True)


@pytest.mark.parametrize("case", FIXTURE["battery_temperature"], ids=lambda c: c["what"])
def test_a_temperature_that_no_battery_has_is_not_measured(case):
    body = body_of(SpiQuery.RB, bytes.fromhex(case["reply"]))
    b = decode_rb(body, current_trusted=True)
    assert b.cell_temperature == case["cellTemperature"]
    assert (b.volts, b.soc, b.amps) == (53.4, 81, 3.3)


class TestIdentity:
    md, f, mp = first("MD"), first("F"), first("MP")

    def test_is_the_recorded_unit(self):
        model = ANERN["model"]
        found = identify(self.md, self.f, self.mp, self.mp)
        assert found == SpiIdentity(
            firmware=model["firmware"],
            rated_volts=model["ratedVolts"],
            rated_amps=model["ratedAmps"],
            battery_volts=model["batteryVolts"],
            blocks=model["blocks"],
        )
        assert found.rated_volt_amps == model["ratedVoltAmps"]

    def test_needs_all_three_replies_to_agree(self):
        assert identify(changed(self.md, 3, 0x39), self.f, self.mp, self.mp) is None
        for blocks in (8, 0):  # eight are 96 V, and F says 48 V
            mp = changed(self.mp, 35, blocks)
            assert identify(self.md, self.f, mp, mp) is None

    def test_needs_the_settings_twice_because_they_have_no_checksum(self):
        with fails("unstable"):
            identify(self.md, self.f, self.mp, changed(self.mp, 35, 8))

    def test_the_other_unit_is_of_the_same_platform(self):
        assert first("MD", OTHER).startswith(b"S2-8127-")
        assert first("MP", OTHER)[35] == 4
        assert wires(OTHER, "F") == []
