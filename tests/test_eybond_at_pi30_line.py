"""PI30 framing, held to the files the phone and the ED board are held to.

`scripts/sync-pi30-fixtures.sh` copies them (svitgrid D-3743).
"""

import json
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at.pi30_line import (
    FC_FORWARD,
    FC_HEARTBEAT,
    BinaryFramingError,
    Heartbeat,
    Pi30NakError,
    Pi30ProtocolError,
    build_forward,
    build_heartbeat,
    crc_xmodem,
    frame_request,
    heartbeat_verdict,
    parse_response,
    printable,
    take_binary_frame,
)

FIXTURES = Path(__file__).parent / "fixtures"
VECTORS = json.loads((FIXTURES / "pi30-framing-vectors.json").read_text())
CAPTURES = json.loads((FIXTURES / "eybond_binary_pi30_captures.json").read_text())
HEARTBEATS = [bytes.fromhex(e["hex"]) for e in CAPTURES["entries"] if e["what"] == "heartbeat"]


class TestPi30Text:
    def test_the_crc_matches_the_published_check_value(self):
        assert crc_xmodem(VECTORS["crcCheck"]["input"].encode()) == VECTORS["crcCheck"]["crc"]

    @pytest.mark.parametrize("vector", VECTORS["requests"], ids=lambda v: v["command"])
    def test_a_request_is_framed_as_the_reference(self, vector):
        assert frame_request(vector["command"]).hex() == vector["frameHex"]

    @pytest.mark.parametrize("vector", VECTORS["responses"], ids=lambda v: v["note"])
    def test_a_reply_decodes_as_the_reference(self, vector):
        raw = bytes.fromhex(vector["frameHex"])
        if vector["isError"]:
            with pytest.raises(Pi30NakError):
                parse_response(raw)
        else:
            assert parse_response(raw) == vector["payload"]

    @pytest.mark.parametrize("payload", CAPTURES["pi30_payloads"], ids=lambda p: p["kind"])
    def test_a_published_reply_passes_the_checksum(self, payload):
        assert parse_response(bytes.fromhex(payload["hex"])) in ("B", "PI30")

    @pytest.mark.parametrize(
        "raw",
        [b"", b"(\r", b"PI30\r", b"(PI31\x9a\x0b\r", bytes.fromhex("284e414b73740d")],
        ids=["empty", "short", "no bracket", "wrong checksum", "NAK with a wrong checksum"],
    )
    def test_a_damaged_reply_is_never_a_refusal(self, raw):
        with pytest.raises(Pi30ProtocolError) as err:
            parse_response(raw)
        assert not isinstance(err.value, Pi30NakError)

    def test_a_command_with_a_line_end_is_refused(self):
        with pytest.raises(ValueError):
            frame_request("QPI\rPOP00")


class TestBinaryHeader:
    @pytest.mark.parametrize("entry", CAPTURES["entries"], ids=lambda e: e["what"])
    def test_every_public_frame_is_one_whole_frame(self, entry):
        raw = bytes.fromhex(entry["hex"])
        frame, rest = take_binary_frame(raw + b"\x00")
        assert rest == b"\x00"
        assert frame.payload == raw[8:]
        assert (frame.tid, frame.function) == (int.from_bytes(raw[:2], "big"), raw[7])
        assert take_binary_frame(raw[:-1]) == (None, raw[:-1])

    def test_a_forward_is_built_as_the_public_one(self):
        public = next(e for e in CAPTURES["entries"] if e["what"] == "forward_request")
        raw = bytes.fromhex(public["hex"])
        assert build_forward(0x000B, raw[8:]) == raw
        assert raw[7] == FC_FORWARD

    def test_our_heartbeat_is_the_header_alone(self):
        # As the phone sends it. No real stick has answered one yet.
        assert build_heartbeat(1).hex() == "000100010002ff01"

    @pytest.mark.parametrize("header", ["000109940001ff04", "0001099401fbff04"])
    def test_a_length_no_frame_can_have_is_a_desync(self, header):
        with pytest.raises(BinaryFramingError):
            take_binary_frame(bytes.fromhex(header))


class TestIsItAHeartbeat:
    @pytest.mark.parametrize("raw", HEARTBEATS, ids=lambda r: r.hex()[:8])
    def test_a_public_heartbeat_is_one(self, raw):
        assert heartbeat_verdict(raw) is Heartbeat.YES
        assert heartbeat_verdict(raw[:7]) is Heartbeat.NEED_MORE

    def test_other_bytes_are_not(self):
        assert heartbeat_verdict(bytes.fromhex("000b09940009ff04")) is Heartbeat.NO
        assert heartbeat_verdict(b"\xff" * 8) is Heartbeat.NO

    @pytest.mark.parametrize("raw", ["010302ffff0000", "0183020000"])
    def test_a_damaged_answer_to_the_first_read_is_not_waited_on(self, raw):
        assert heartbeat_verdict(bytes.fromhex(raw)) is Heartbeat.NO

    def test_the_pn_is_its_text(self):
        assert HEARTBEATS[0][8:] == b"E50000200000000001"
        assert FC_HEARTBEAT == HEARTBEATS[0][7]


def test_printable_text_is_kept_whole_or_not_at_all():
    assert printable(" VMII-NXPW5KW \r") == "VMII-NXPW5KW"
    assert printable("") is None
    assert printable("PI\x0030") is None
    assert printable("x" * 33) is None
    assert printable("x" * 33, 64) == "x" * 33
