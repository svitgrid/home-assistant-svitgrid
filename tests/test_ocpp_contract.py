"""The OCPP relay contract, the integration's side (svitgrid D-3732).

Reads tests/fixtures/ocpp-relay-vectors.json, vendored from the monorepo by
scripts/sync-ocpp-relay-vectors.sh, as the API's ocpp-relay-contract.test.ts
and the board's test_ocpp_contract.c do, so the three hosts cannot drift.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from custom_components.svitgrid.ocpp import contract as c

VECTORS = json.loads(
    (Path(__file__).parent / "fixtures" / "ocpp-relay-vectors.json").read_text(encoding="utf-8")
)


def test_limits_match_the_vectors():
    lim = VECTORS["limits"]
    assert lim["maxChargers"] == c.MAX_CHARGERS
    assert lim["idMax"] == c.DEVICE_ID_MAX
    assert lim["chargePointIdMax"] == c.CHARGE_POINT_ID_MAX
    assert lim["passwordMin"] == c.PASSWORD_MIN
    assert lim["passwordMax"] == c.PASSWORD_MAX
    assert lim["frameMax"] == c.FRAME_MAX
    assert lim["eventsMax"] == c.EVENTS_MAX
    assert lim["closeReasonMax"] == c.CLOSE_REASON_MAX
    assert lim["uniqueIdMax"] == c.UNIQUE_ID_MAX
    assert lim["commandTimeoutS"] == c.COMMAND_TIMEOUT_S
    assert lim["port"] == c.PORT
    assert lim["pathPrefix"] == c.PATH_PREFIX
    assert VECTORS["command"] == c.COMMAND_TYPE


def test_the_allowed_actions_match_the_vectors():
    assert sorted(VECTORS["allowedActions"]) == sorted(c.CLOUD_ACTIONS)
    for action in VECTORS["allowedActions"]:
        assert c.cloud_action_allowed(action), action
    for action in VECTORS["refusedActions"]:
        assert not c.cloud_action_allowed(action), action


def test_the_auth_names_match_the_vectors():
    assert list(c.AUTH_NAMES) == VECTORS["authNames"]


@pytest.mark.parametrize("case", VECTORS["configEntries"], ids=lambda x: x["name"])
def test_config_entries_match_the_vectors(case):
    got = c.config_entry_parse(case["entry"])
    assert (got is not None) == case["valid"]
    if got is not None:
        e = case["entry"]
        assert got.device_id == e["id"]
        assert got.charge_point_id == e["chargePointId"]
        assert got.password == (e["password"] or "")
        assert got.pinned_ip == (e["pinnedIp"] or "")


def test_the_list_skips_bad_and_repeated_entries_and_keeps_four():
    def entry(dev, cp):
        return {"id": dev, "chargePointId": cp, "password": None, "pinnedIp": None}

    got = c.config_parse(
        [
            entry("a", "A"),
            entry("bad", "B/1"),
            entry("a2", "A"),
            entry("c", "C"),
            entry("d", "D"),
            entry("e", "E"),
            entry("f", "F"),
        ]
    )
    assert [x.charge_point_id for x in got] == ["A", "C", "D", "E"]
    assert got[0].device_id == "a"
    assert c.config_parse(None) == []
    assert c.config_parse({"id": "a"}) == []


def _build(e: dict) -> dict | None:
    kind = e.get("kind")
    at = e.get("at")
    if kind == "connect":
        return c.event_connect(at, e.get("chargePointId"), e.get("peerIp"), e.get("auth"))
    if kind == "frame":
        if e.get("dir") not in ("in", "out"):
            return None
        return c.event_frame(at, e.get("chargePointId"), e["dir"] == "in", e.get("frame"))
    if kind == "close":
        return c.event_close(
            at, e.get("chargePointId"), e.get("code"), e.get("reason"), e.get("by") == "board"
        )
    if kind == "dropped":
        return c.event_dropped(at, e.get("count"))
    return None


@pytest.mark.parametrize("case", VECTORS["uploads"], ids=lambda x: x["name"])
def test_uploads_match_the_vectors(case):
    if case.get("fromNewerBoard"):
        pytest.skip("a body only a newer board sends: the API's side of R-2")
    events = [_build(e) for e in case["body"]["events"]]
    body = None if any(e is None for e in events) else c.upload_body(events)
    if not case["valid"]:
        assert body is None
        return
    assert body == case["body"]
    # Byte for byte, as the board prints it: no spaces, UTF-8 kept.
    assert json.loads(c.dumps(body)) == case["body"]


@pytest.mark.parametrize("case", VECTORS["commands"], ids=lambda x: x["name"])
def test_commands_match_the_vectors(case):
    cmd = case["command"]
    parsed, err = c.command_parse(cmd)
    if case["expect"] != "ok":
        assert parsed is None
        assert err == case["expect"]
        return
    assert err is None
    assert parsed.charger_id == cmd["chargerId"]
    assert parsed.charge_point_id == cmd["ocpp"]["chargePointId"]
    assert parsed.action == cmd["ocpp"]["action"]
    canonical = c.signed_payload_canonical(cmd)
    assert canonical == case["signedPayloadCanonical"]
    assert hashlib.sha256(canonical.encode()).hexdigest() == case["signedPayloadSha256"]
    frame = c.build_call_frame(case["uniqueId"], parsed.action, parsed.payload)
    assert frame == case["frame"]
    # The frame the host sends passes its own allowlist.
    info, _ = c.frame_parse(frame)
    assert info.type == c.MSG_CALL and c.cloud_action_allowed(info.action)


def test_a_call_frame_never_passes_the_limit():
    assert c.build_call_frame("sg-1", "ChangeConfiguration", {"value": "a" * 4096}) is None
    # Counted in UTF-8 bytes: 2100 Cyrillic letters are 4200 bytes.
    assert c.build_call_frame("sg-1", "ChangeConfiguration", {"value": "Г" * 2100}) is None


@pytest.mark.parametrize("case", VECTORS["acks"], ids=lambda x: x["name"])
def test_acks_match_the_vectors(case):
    body = case["body"]
    if body["status"] == "ok":
        got = c.ack_answered(body.get("responseFrame"))
    else:
        got = c.ack_failed(body.get("error"))
    if not case["valid"]:
        assert got is None
    else:
        assert got == body


def test_a_full_batch_takes_no_more_events():
    e = c.event_dropped("2026-12-20T10:00:00Z", 1)
    assert c.upload_body([e] * c.EVENTS_MAX) is not None
    assert c.upload_body([e] * (c.EVENTS_MAX + 1)) is None
