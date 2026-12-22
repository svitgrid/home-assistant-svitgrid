"""Codec, frame and crypto tests: port of `codec_test.dart` (packages/tuya_local)."""

from __future__ import annotations

import json

import pytest

from custom_components.svitgrid.tuya import (
    TuyaCmd,
    TuyaCodec,
    TuyaCryptoError,
    TuyaKeyRefusedError,
    TuyaRequest,
    TuyaVersion,
)
from custom_components.svitgrid.tuya.crypto import (
    aes_ecb_decrypt,
    aes_ecb_encrypt,
    aes_gcm_decrypt,
    aes_gcm_encrypt,
    crc32,
)
from custom_components.svitgrid.tuya.frame import decode_frame, encode_55aa, find_frame_prefix

from .vectors import VECTORS, ascii_bytes

DEV_ID = VECTORS["dev_id"]
LOCAL_KEY = ascii_bytes(VECTORS["local_key"])
SESSION_KEY = ascii_bytes(VECTORS["session_key"])
IV = ascii_bytes(VECTORS["iv"])
T = VECTORS["t"]


def test_crc32_matches_the_standard_check_value():
    assert crc32(b"123456789") == 0xCBF43926


def test_aes_gcm_round_trip_and_tag_check():
    ct = aes_gcm_encrypt(LOCAL_KEY, IV, b"hello", b"aad")
    assert aes_gcm_decrypt(LOCAL_KEY, IV, ct, b"aad") == b"hello"
    with pytest.raises(TuyaCryptoError):
        aes_gcm_decrypt(SESSION_KEY, IV, ct, b"aad")


def test_aes_ecb_round_trip_and_padding_check():
    ct = aes_ecb_encrypt(LOCAL_KEY, b"hello")
    assert len(ct) == 16
    assert aes_ecb_decrypt(LOCAL_KEY, ct) == b"hello"
    with pytest.raises(TuyaCryptoError):
        aes_ecb_decrypt(LOCAL_KEY, b"short")


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
@pytest.mark.parametrize("name", ["query", "control", "heartbeat"])
def test_client_frames_match_tinytuya(version, name):
    case = VECTORS["client"][version][name]
    v = TuyaVersion(version)
    codec = TuyaCodec(version=v, local_key=LOCAL_KEY, random=lambda n: IV[:n])
    if v != TuyaVersion.V33:
        codec.session_key = SESSION_KEY
    if name == "query":
        req = TuyaRequest.query(v, DEV_ID, t=T)
    elif name == "control":
        req = TuyaRequest.control(v, DEV_ID, {"1": True}, t=T)
    else:
        req = TuyaRequest.heartbeat(DEV_ID)
    assert req.cmd == case["cmd"]
    assert req.payload.decode() == case["json"]
    assert codec.encode(req.cmd, req.payload, seq=1).hex() == case["frame"]


@pytest.mark.parametrize("name", ["v33_status", "v34_status", "v35_status"])
def test_device_frames_decode_like_tinytuya(name):
    case = VECTORS["device"][name]
    v = TuyaVersion(f"{name[1]}.{name[2]}")
    codec = TuyaCodec(version=v, local_key=LOCAL_KEY)
    if v != TuyaVersion.V33:
        codec.session_key = SESSION_KEY
    msgs = codec.feed(bytes.fromhex(case["frame"]))
    assert len(msgs) == 1
    assert msgs[0].cmd == TuyaCmd.STATUS
    assert msgs[0].retcode == 0
    assert msgs[0].json == json.loads(case["json"])
    assert msgs[0].dps == {"1": True, "19": 125}


def test_a_frame_split_across_reads_decodes_once_complete():
    data = bytes.fromhex(VECTORS["device"]["v35_status"]["frame"])
    codec = TuyaCodec(version=TuyaVersion.V35, local_key=LOCAL_KEY)
    codec.session_key = SESSION_KEY
    assert codec.feed(b"\xde\xad" + data[:20]) == []
    assert len(codec.feed(data[20:])) == 1


def test_a_frame_under_the_wrong_key_raises_a_key_error():
    data = bytes.fromhex(VECTORS["device"]["v35_status"]["frame"])
    codec = TuyaCodec(version=TuyaVersion.V35, local_key=LOCAL_KEY)
    codec.session_key = LOCAL_KEY
    with pytest.raises(TuyaKeyRefusedError):
        codec.feed(data)


def test_a_6699_frame_on_a_33_connection_is_a_key_error():
    data = bytes.fromhex(VECTORS["device"]["v35_status"]["frame"])
    codec = TuyaCodec(version=TuyaVersion.V33, local_key=LOCAL_KEY)
    with pytest.raises(TuyaKeyRefusedError):
        codec.feed(data)


def test_two_frames_in_one_read_both_decode():
    data = bytes.fromhex(VECTORS["device"]["v34_status"]["frame"])
    codec = TuyaCodec(version=TuyaVersion.V34, local_key=LOCAL_KEY)
    codec.session_key = SESSION_KEY
    assert len(codec.feed(data + data)) == 2


def test_find_frame_prefix_and_crc_frame_round_trip():
    frame = encode_55aa(seq=7, cmd=9, payload=b"abc", retcode=0)
    assert find_frame_prefix(b"xy" + frame) == 2
    decoded, length = decode_frame(frame, has_retcode=True)
    assert (decoded.seq, decoded.cmd, decoded.retcode, decoded.payload) == (7, 9, 0, b"abc")
    assert length == len(frame)
    assert decode_frame(frame[:-1], has_retcode=True) is None


@pytest.mark.parametrize("version", ["3.4", "3.5"])
def test_session_key_negotiation_matches_tinytuya(version):
    n = VECTORS["negotiation"][version]
    codec = TuyaCodec(version=TuyaVersion(version), local_key=LOCAL_KEY, random=lambda k: IV[:k])
    local_nonce = ascii_bytes(VECTORS["local_nonce"])
    assert codec.negotiation_start(local_nonce, seq=1).hex() == n["start"]
    (resp,) = codec.feed(bytes.fromhex(n["resp"]))
    assert codec.negotiation_finish(resp, seq=2).hex() == n["finish"]
    assert codec.session_key.hex() == n["session_key"]


@pytest.mark.parametrize("version", ["3.4", "3.5"])
def test_device_side_agrees_on_the_session_key(version):
    v = TuyaVersion(version)
    client = TuyaCodec(version=v, local_key=LOCAL_KEY)
    device = TuyaCodec(version=v, local_key=LOCAL_KEY, device_side=True)
    start = client.negotiation_start(b"0123456789abcdef")
    resp = device.negotiation_respond(device.feed(start)[0], b"abcdefghijklmnop")
    finish = client.negotiation_finish(client.feed(resp)[0])
    device.negotiation_complete(device.feed(finish)[0])
    assert device.session_key == client.session_key
    assert client.session_key.hex() == VECTORS["negotiation"][version]["session_key"]


@pytest.mark.parametrize("version", ["3.4", "3.5"])
def test_wrong_local_key_is_refused_in_negotiation(version):
    v = TuyaVersion(version)
    client = TuyaCodec(version=v, local_key=LOCAL_KEY)
    device = TuyaCodec(version=v, local_key=SESSION_KEY, device_side=True)
    # The device cannot check the client's frame under its own key.
    with pytest.raises(TuyaKeyRefusedError):
        device.feed(client.negotiation_start(b"0123456789abcdef"))


@pytest.mark.parametrize("version", ["3.4", "3.5"])
def test_a_device_that_proves_another_key_is_refused(version):
    v = TuyaVersion(version)
    client = TuyaCodec(version=v, local_key=LOCAL_KEY)
    device = TuyaCodec(version=v, local_key=LOCAL_KEY, device_side=True)
    device.feed(client.negotiation_start(b"0123456789abcdef"))
    forged = device.encode(TuyaCmd.SESS_KEY_NEG_RESP, b"abcdefghijklmnop" + bytes(32))
    with pytest.raises(TuyaKeyRefusedError):
        client.negotiation_finish(client.feed(forged)[0])


def test_codec_repr_holds_no_key():
    codec = TuyaCodec(version=TuyaVersion.V34, local_key=b"k" * 16)
    codec.session_key = b"s" * 16
    assert "kkkk" not in repr(codec)
    assert "ssss" not in repr(codec)
