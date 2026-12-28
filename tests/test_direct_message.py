"""The message that carries a command over MQTT (svitgrid P-159), on messages
that the server's own code signed, and the list of accepted commands."""

from __future__ import annotations

import ast
import inspect
import json

import pytest

from custom_components.svitgrid import command_poller, const
from custom_components.svitgrid.direct_message import (
    CLOCK_AHEAD_MS,
    CLOCK_SET_MS,
    DIRECT_CHARGER_COMMANDS,
    DIRECT_COMMANDS,
    MESSAGE_MAX,
    POLL_ONLY_COMMANDS,
    MessageRefused,
    describe,
    open_message,
    parse_trust,
)

from .direct_support import DEVICE, NOW_MS, TOKEN, VECTORS, command_message, seal, stored_message

SERVER_TRUST = parse_trust(json.loads(VECTORS["TOKEN"]), "board-1")
TRUST = parse_trust(TOKEN, DEVICE)
POLL = {"id": "c1", "command": "poll_now", "payload": {}}


def _refusal(message: bytes | str, now_ms: int = NOW_MS, trust=SERVER_TRUST) -> str:
    raw = message.encode() if isinstance(message, str) else message
    with pytest.raises(MessageRefused) as err:
        open_message(raw, trust, now_ms)
    return err.value.reason


# ── the server's own messages ────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        # Verified, then refused by name: none of them is a command of this
        # integration.
        ("GOOD", "not_listed"),
        ("GOOD_LIST_DEVICES", "not_listed"),
        ("GOOD_LIST_INVERTERS", "not_listed"),
        ("NEXT_KEY", "not_listed"),
        ("UNLISTED", "not_listed"),
        ("UNLISTED_CHARGER", "not_listed"),
        ("CHARGER", "not_listed"),
        ("UNKNOWN_KEY", "unknown_key"),
        ("OTHER_BOARD", "wrong_board"),
        ("OTHER_STATION", "wrong_station"),
        ("LONG_ID", "bad_body"),
        ("NO_TIMES", "bad_body"),
        ("SIGNED_TEXT", "bad_body"),
        ("VALID_TOO_LONG", "valid_too_long"),
    ],
)
def test_the_servers_messages_are_refused_for_their_reason(name, reason):
    assert _refusal(VECTORS[name]) == reason


def test_the_servers_tap_opens_with_its_order_and_attempt():
    first = open_message(VECTORS["TAP"].encode(), SERVER_TRUST, NOW_MS)
    again = open_message(VECTORS["TAP_AGAIN"].encode(), SERVER_TRUST, NOW_MS)
    assert first.issued_at_ms == NOW_MS
    assert first.command["commandId"] == first.command["id"] == "tap-1"
    assert first.command["payload"] == {"on": False}
    one, two = describe(first.command), describe(again.command)
    assert one.numbered and one.order > 0 and one.attempt == 0
    assert two.attempt == 1 and two.order == one.order
    assert one.socket == "id:socket-1"


def test_the_servers_confirmation_opens():
    opened = open_message(VECTORS["STORED"].encode(), SERVER_TRUST, NOW_MS)
    assert opened.stored_id == "cmd-1" and opened.command is None


def test_the_time_window():
    tap = VECTORS["TAP"].encode()
    open_message(tap, SERVER_TRUST, NOW_MS + 30_000)
    assert _refusal(tap, NOW_MS + 30_001) == "expired"
    open_message(tap, SERVER_TRUST, NOW_MS - CLOCK_AHEAD_MS)
    assert _refusal(tap, NOW_MS - CLOCK_AHEAD_MS - 1) == "not_yet"
    assert _refusal(tap, CLOCK_SET_MS - 1) == "no_clock"


def test_every_changed_or_cut_message_is_refused():
    whole = VECTORS["TAP"].encode()
    for at in range(len(whole)):
        assert _refusal(whole[:at])
        changed = bytearray(whole)
        changed[at] ^= 1
        assert _refusal(bytes(changed))
    assert _refusal(whole + b" ") == "bad_signature"


def test_nothing_is_parsed_before_the_signature_holds(monkeypatch):
    message = VECTORS["TAP"].replace('"on":false', '"on":true').encode()
    monkeypatch.setattr(json, "loads", lambda *_a, **_k: pytest.fail("parsed"))
    assert _refusal(message) == "bad_signature"


def test_size_limit():
    fits = command_message({**POLL, "payload": {"x": ""}}, NOW_MS)
    pad = MESSAGE_MAX - len(fits) - 2  # the base64 of a signature can vary by some bytes
    assert _refusal(b"x" * (MESSAGE_MAX + 1)) == "too_big"
    open_message(
        command_message({**POLL, "payload": {"x": "a" * (pad - 8)}}, NOW_MS), TRUST, NOW_MS
    )
    big = command_message({**POLL, "payload": {"x": "a" * (pad + 20)}}, NOW_MS)
    assert _refusal(big, trust=TRUST) == "too_big"


@pytest.mark.parametrize(
    "body",
    [
        "[]",
        "null",
        "[" * 1500,
        '{"type":"command","issuedAtMs":NaN,"expiresAtMs":NaN}',
    ],
)
def test_a_signed_body_of_another_shape_is_refused(body):
    assert _refusal(seal(body), trust=TRUST) == "bad_body"


def test_odd_values_in_a_signed_body_are_refused():
    def reason(**over):
        return _refusal(command_message(POLL, NOW_MS, **over), trust=TRUST)

    assert reason(issuedAtMs=True) == "bad_body"
    assert reason(type="other") == "bad_body"
    assert reason(command="poll_now") == "bad_body"
    assert reason(command={"command": "poll_now"}) == "bad_body"
    assert _refusal(stored_message("", NOW_MS), trust=TRUST) == "bad_body"
    assert _refusal(stored_message("x" * 41, NOW_MS), trust=TRUST) == "bad_body"


# ── the keys ─────────────────────────────────────────────────────────


def test_trust_names_the_two_topics():
    assert TRUST.commands_topic == "devices/device-1/commands"
    assert TRUST.results_topic == "devices/device-1/results"
    assert len(SERVER_TRUST.keys) == 2


@pytest.mark.parametrize(
    "direct",
    [
        None,
        [],
        {},
        {"stationId": "s"},
        {"stationId": "", "keys": TOKEN["keys"]},
        {"stationId": "s", "keys": []},
        {"stationId": "s", "keys": [None, {}, {"publicKeyHex": 5}, {"publicKeyHex": "04zz"}]},
        {"stationId": "s", "keys": [{"publicKeyHex": "04" + "11" * 64}]},  # not on the curve
    ],
)
def test_absent_or_damaged_keys_close_direct_commands(direct):
    assert parse_trust(direct, DEVICE) is None


@pytest.mark.parametrize("device_id", [None, "", 5, "a/b", "+", "#"])
def test_a_device_id_that_is_no_topic_level_closes_direct_commands(device_id):
    assert parse_trust(TOKEN, device_id) is None


# ── one command ──────────────────────────────────────────────────────


def test_describe():
    assert describe({"id": "a"}) is None
    assert describe({"command": "poll_now"}) is None
    assert describe("x") is None
    plain = describe(POLL)
    assert not plain.numbered and (plain.order, plain.attempt, plain.socket) == (0, 0, "")
    odd = describe({**POLL, "order": True, "attempt": "1"})
    assert not odd.numbered
    assert describe({**POLL, "attempt": 0}).numbered
    charger = describe({"commandId": "c", "type": "evse_ocpp", "smartDeviceId": "s"})
    assert charger.charger and charger.listed and charger.socket == ""
    tap = {"id": "t", "command": "set_state", "zigbeeAddr": "0x1"}
    assert describe({**tap, "zigbeeEndpoint": 1}).socket != describe(tap).socket


# ── the list against the dispatch ────────────────────────────────────


def _dispatched_names() -> set[str]:
    """Every command name that `process_command` compares `cmd_type` with."""
    names: set[str] = set()
    tree = ast.parse(inspect.getsource(command_poller.process_command))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or getattr(node.left, "id", "") != "cmd_type":
            continue
        for right in node.comparators:
            value = eval(  # noqa: S307 - our own source
                compile(ast.Expression(right), "dispatch", "eval"), vars(command_poller)
            )
            if value is not None:
                names |= {value} if isinstance(value, str) else set(value)
    return names


def test_every_dispatched_command_is_direct_or_on_the_poll():
    dispatched = _dispatched_names()
    assert "poll_now" in dispatched and "set_battery_charge" in dispatched
    assert dispatched == DIRECT_COMMANDS | POLL_ONLY_COMMANDS
    assert not DIRECT_COMMANDS & POLL_ONLY_COMMANDS
    assert dispatched >= const.INTERNAL_COMMANDS | const.DISPATCHABLE_COMMANDS
    assert {command_poller.OCPP_COMMAND_TYPE} == DIRECT_CHARGER_COMMANDS


@pytest.mark.parametrize("name", sorted(POLL_ONLY_COMMANDS))
def test_a_poll_only_command_is_refused(name):
    message = command_message({"id": "c", "command": name, "payload": {}}, NOW_MS)
    assert _refusal(message, trust=TRUST) == "not_listed"


def test_a_direct_command_never_reloads_the_integration():
    """The arms of the direct commands call nothing that reloads the entry."""
    tree = ast.parse(inspect.getsource(command_poller.process_command))
    reloading = ("async_reload", "apply_", "update_entry")
    for arm in [n for n in ast.walk(tree) if isinstance(n, ast.If)]:
        source = ast.unparse(arm)
        if not ast.unparse(arm.test).startswith("cmd_type") or not any(
            word in source for word in reloading
        ):
            continue
        # An arm can test more than the name, as `remove_inverter` does.
        names = {n.id for n in ast.walk(arm.test) if isinstance(n, ast.Name) and n.id.isupper()}
        assert names and all(getattr(command_poller, n) in POLL_ONLY_COMMANDS for n in names)
