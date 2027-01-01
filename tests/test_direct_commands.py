"""Direct commands from the message to the answer (svitgrid P-159), with the
real poller, its checks and the real list of started commands."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid import command_poller
from custom_components.svitgrid import direct_commands as module
from custom_components.svitgrid.api_client import CommandAckFailed
from custom_components.svitgrid.command_ledger import CommandLedger, LedgerFile
from custom_components.svitgrid.command_poller import run_loop
from custom_components.svitgrid.direct_commands import DirectCommands
from custom_components.svitgrid.ocpp.host import OcppHost
from custom_components.svitgrid.signing import (
    generate_keypair,
    payload_sha256,
    serialize_private_key,
    sign_payload,
    verify_payload,
)

from .direct_support import DEVICE, TOKEN, command_message, stored_message

ADMIN_PRIV, ADMIN_PUB = generate_keypair()
OUR_PRIV, OUR_PUB = generate_keypair()


async def _forever(*_):
    await asyncio.sleep(3600)


def _until(minutes=5) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _signed(command: dict, sed: dict, priv=ADMIN_PRIV) -> dict:
    return {
        **command,
        "signedEventData": sed,
        "signature": sign_payload(sed, priv),
        "signingKeyId": "admin",
    }


def tap(command_id="tap", *, on=True, order=1, **over) -> dict:
    sed = {
        "command": "set_state",
        "authorizedCommands": ["set_state"],
        "inverterId": "inv-1",
        "validUntil": over.pop("until", None) or _until(),
        "payload": {"on": on},
    }
    command = {
        "id": command_id,
        "command": "set_state",
        "payload": {"on": on},
        "on": on,
        "smartDeviceId": "sock-1",
        "tuyaDeviceId": "bf1",
        "order": order,
        **over,
    }
    return _signed(command, sed)


def write(command_id="write", **over) -> dict:
    sed = {
        "command": "set_battery_charge",
        "authorizedCommands": ["set_battery_charge"],
        "inverterId": "inv-1",
        "validUntil": _until(),
    }
    command = {
        "id": command_id,
        "command": "set_battery_charge",
        "payload": {"inverterId": "inv-1"},
        "order": 1,
        **over,
    }
    return _signed(command, sed)


class Rig:
    """One Home Assistant: the disk outlives `start`, as after a restart."""

    def __init__(self, tmp_path):
        self.path = str(tmp_path / "started.json")
        self.allowed = True
        self.connected = True
        self.published: list[dict] = []
        self.polls: asyncio.Queue = asyncio.Queue()
        self.tuya = AsyncMock()
        self.tuya.execute_set_state.side_effect = self._switch
        self.executor = MagicMock()
        self.executor.dispatch = AsyncMock(return_value={"done": 1})
        self.writes: list[tuple[str, bool]] = []
        self.api = MagicMock()
        self.api.poll_commands = AsyncMock(side_effect=self._poll)
        self.api.get_trusted_keys = AsyncMock(return_value=[])
        self.api.ack_command = AsyncMock(return_value=None)
        self.api.ack_charger_command = AsyncMock(return_value=200)
        self.storing = 0
        self.ledger = None
        self.direct: DirectCommands | None = None
        self.poller: asyncio.Task | None = None
        self.ocpp = None

    async def _switch(self, socket, on, _ip):
        self.writes.append((socket, on))
        return {"on": on}

    async def _poll(self, **_):
        commands = await self.polls.get()
        # As api_client.poll_commands does.
        for command in commands:
            command.setdefault("commandId", command.get("id"))
        return {"commands": commands, "pollIntervalMs": 0, "envelopeEnforce": True}

    async def _execute(self, func, *args):
        self.storing += 1
        try:
            return await asyncio.get_running_loop().run_in_executor(None, func, *args)
        finally:
            self.storing -= 1

    async def _allowed(self):
        return self.allowed

    def _publish(self, topic, text):
        assert topic == f"devices/{DEVICE}/results"
        assert len(text.encode()) <= 4096
        if self.connected:
            self.published.append(json.loads(text))
        return self.connected

    async def start(self, *, same_process=False, first_poll=True):
        if not same_process or self.ledger is None:
            self.ledger = CommandLedger(LedgerFile(self.path), self._execute)
        self.direct = DirectCommands(
            ledger=self.ledger, api_client=self.api, api_key="k", allowed=self._allowed
        )
        if self.ocpp is not None:
            self.ocpp._post_ack = lambda i, b: self.direct.route.ack_charger_command("k", i, b)
        hass = SimpleNamespace(is_stopping=False, data={})
        self.poller = asyncio.create_task(
            run_loop(
                hass=hass,
                api_client=self.api,
                keystore=None,
                entry_data={
                    "api_key": "k",
                    "public_key_hex": OUR_PUB,
                    "private_key_pem": serialize_private_key(OUR_PRIV),
                    "signing_key_id": "our",
                    "trusted_keys": [{"keyId": "admin", "publicKeyHex": ADMIN_PUB}],
                    "edge_device_id": DEVICE,
                },
                interval_s=0,
                executors_by_inverter={"inv-1": self.executor},
                tuya_host=self.tuya,
                ocpp_host=self.ocpp,
                direct=self.direct,
            )
        )
        trust = await self.direct.admit(TOKEN, DEVICE)
        assert trust is not None
        self.direct.open(trust, self._publish)
        if first_poll:
            await self.poll()

    async def stop(self):
        self.poller.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.poller
        await self.direct.stop()

    async def poll(self, *commands):
        self.polls.put_nowait(list(commands))
        await self.settle()

    async def send(self, command, **over):
        self.direct.receive(command_message(command, self.now(), **over))
        await self.settle()

    async def confirm(self, command_id):
        self.direct.receive(stored_message(command_id, self.now()))
        await self.settle()

    @staticmethod
    def now() -> int:
        return int(datetime.now(UTC).timestamp() * 1000)

    async def settle(self):
        """Wait for 12 quiet turns in a row; a slow disk write starts the count again."""
        quiet = 0
        while quiet < 12:
            await asyncio.sleep(0.005)
            quiet = 0 if self.storing else quiet + 1

    def stages(self, command_id):
        return [m["stage"] for m in self.published if m["commandId"] == command_id]

    def done(self, command_id):
        return [m for m in self.published if m["commandId"] == command_id and m["stage"] == "done"]

    def acked(self):
        return [c.kwargs["body"] for c in self.api.ack_command.await_args_list]


@pytest.fixture
async def rig(tmp_path):
    rig = Rig(tmp_path)
    await rig.start()
    yield rig
    await rig.stop()


def assert_signed(message: dict) -> None:
    """As enforceHaSignedAck rebuilds the signed payload."""
    fields = ("success", "executorTime", "executorVersion", "result", "rejected", "reason")
    signed = {"commandId": message["commandId"], **{k: message[k] for k in fields if k in message}}
    assert message["signingKeyId"] == "our"
    assert verify_payload(signed, message["signature"], OUR_PUB)


# ── one command ──────────────────────────────────────────────────────


async def test_a_direct_command_runs_once_and_answers_over_mqtt(rig):
    await rig.send(tap())
    assert rig.writes == [("sock-1", True)]
    assert rig.stages("tap") == ["received", "done"]
    (done,) = rig.done("tap")
    assert done["success"] is True and done["result"] == {"on": True}
    assert_signed(done)
    rig.api.ack_command.assert_not_awaited()


async def test_the_answer_over_mqtt_is_the_one_of_http(rig):
    """Body for body, except the time and what depends on it."""
    await rig.send(write("a"))
    await rig.poll(write("b"))
    (done,) = rig.done("a")
    (acked,) = rig.acked()
    assert set(done) - {"commandId", "stage"} == set(acked)
    assert done["result"] == acked["result"] == {"done": 1}


async def test_no_confirmation_sends_the_same_ack_over_http(rig, monkeypatch):
    monkeypatch.setattr(module, "CONFIRM_WAIT_S", 0.02)
    await rig.send(tap())
    (acked,) = rig.acked()
    (done,) = rig.done("tap")
    assert {**acked, "commandId": "tap", "stage": "done"} == done


async def test_a_confirmation_stops_the_answer_over_http(rig, monkeypatch):
    monkeypatch.setattr(module, "CONFIRM_WAIT_S", 0.15)
    await rig.send(tap())
    await rig.confirm("tap")
    await asyncio.sleep(0.2)
    rig.api.ack_command.assert_not_awaited()
    assert rig.ledger.find("tap").settled


async def test_an_answer_that_is_too_long_goes_over_http(rig):
    rig.executor.dispatch.return_value = {"text": "ї" * 2100}
    await rig.send(write())
    assert rig.stages("write") == ["received"]
    assert rig.acked()[0]["result"]["text"] == "ї" * 2100


async def test_an_answer_without_a_connection_goes_over_http(rig):
    rig.connected = False
    await rig.send(tap())
    assert rig.writes == [("sock-1", True)] and len(rig.acked()) == 1


async def test_http_tries_again_after_an_error_but_not_after_a_refusal(rig, monkeypatch):
    monkeypatch.setattr(module, "HTTP_AGAIN_S", (0.01, 0.01, 0.01))
    rig.api.ack_command.side_effect = [CommandAckFailed("x", 503), OSError("down"), None]
    await rig.poll(tap("a", attempt=0))
    assert rig.api.ack_command.await_count == 3 and rig.ledger.find("a").settled
    rig.api.ack_command.side_effect = CommandAckFailed("x", 404)
    await rig.poll(tap("b", order=2))
    assert rig.api.ack_command.await_count == 4 and rig.ledger.find("b").settled


# ── at most once ─────────────────────────────────────────────────────


async def test_repeats_over_both_ways_give_one_write(rig):
    message = command_message(tap(), rig.now())
    for _ in range(3):
        rig.direct.receive(message)
    await rig.settle()
    await rig.poll(tap())
    await rig.send(tap())
    assert rig.writes == [("sock-1", True)]
    assert len(rig.acked()) == 1  # the poll's repeat got the kept answer
    assert rig.acked()[0]["signature"] == rig.done("tap")[0]["signature"]


async def test_a_polled_command_then_its_message(rig):
    await rig.poll(tap())
    await rig.send(tap())
    assert rig.writes == [("sock-1", True)]
    assert rig.stages("tap") == ["done"]


async def test_a_repeat_while_it_runs_says_received(rig):
    gate = asyncio.Event()

    async def _slow(*_):
        await gate.wait()
        return {}

    rig.executor.dispatch.side_effect = _slow
    await rig.send(write())
    await rig.send(write())
    await rig.poll(write())
    assert rig.stages("write") == ["received", "received"]
    gate.set()
    await rig.settle()
    assert rig.executor.dispatch.await_count == 1
    assert rig.stages("write") == ["received", "received", "done"]


async def test_a_higher_attempt_runs_again(rig):
    await rig.send(tap())
    await rig.send(tap(attempt=1))
    await rig.poll(tap(attempt=1))
    assert len(rig.writes) == 2


async def test_a_restart_in_the_middle_is_answered_and_not_run_again(rig):
    rig.executor.dispatch.side_effect = _forever
    await rig.send(write())
    await rig.poll()
    await rig.stop()
    rig.executor.dispatch.reset_mock()
    await rig.start()
    (body,) = rig.acked()
    assert body["success"] is False and body["result"] == {"error": "restarted_before_answer"}
    assert_signed({**body, "commandId": "write"})
    await rig.send(write())
    await rig.poll(write())
    rig.executor.dispatch.assert_not_awaited()
    assert rig.done("write")[0]["result"] == {"error": "restarted_before_answer"}


async def test_a_reload_in_the_middle_is_the_same(rig):
    rig.executor.dispatch.side_effect = _forever
    await rig.poll(write())
    await rig.stop()
    await rig.start(same_process=True)
    await rig.poll(write())
    assert rig.executor.dispatch.await_count == 1
    assert rig.acked()[0]["result"] == {"error": "restarted_before_answer"}


async def test_a_reload_before_the_confirmation_sends_the_real_answer(rig):
    await rig.send(tap())
    await rig.stop()
    await rig.start(same_process=True)
    assert rig.acked()[0]["success"] is True
    assert rig.writes == [("sock-1", True)]


async def test_a_run_that_raises_is_answered_and_not_repeated(rig):
    trigger = MagicMock(side_effect=RuntimeError("boom"))
    bad = {"id": "bad", "command": "poll_now", "payload": {}, "order": 3}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("custom_components.svitgrid.command_poller.find_triggers", trigger)
        await rig.send(bad)
        await rig.poll(bad)
    assert trigger.call_count == 1
    (done,) = rig.done("bad")
    assert done["success"] is False and done["reason"] == "executor_error: boom"
    assert_signed(done)


async def test_a_polled_command_of_an_older_server_runs_as_before(rig):
    old = {k: v for k, v in tap().items() if k != "order"}
    await rig.poll(old)
    await rig.poll(old)
    assert len(rig.writes) == 2
    assert rig.ledger.find("tap") is None


async def test_a_direct_command_without_order_still_runs_once(rig):
    old = {k: v for k, v in tap().items() if k != "order"}
    await rig.send(old)
    await rig.send(old)
    await rig.poll(old)
    assert len(rig.writes) == 1


# ── storing fails ────────────────────────────────────────────────────


async def test_when_storing_fails_only_the_poll_runs_the_command(rig, monkeypatch):
    monkeypatch.setattr(LedgerFile, "save", MagicMock(side_effect=OSError("full")))
    await rig.send(tap())
    assert rig.writes == [] and rig.published == []
    await rig.poll(tap())
    assert rig.writes == [("sock-1", True)] and rig.acked()[0]["success"] is True


async def test_the_start_is_stored_before_received(rig, monkeypatch):
    seen = []
    real = LedgerFile.save

    def _save(self, number, records):
        seen.append((list(rig.published), list(rig.writes)))
        real(self, number, records)

    monkeypatch.setattr(LedgerFile, "save", _save)
    await rig.send(tap())
    assert seen[0] == ([], [])


# ── order ────────────────────────────────────────────────────────────


async def test_an_older_tap_does_not_follow_a_newer_one(rig):
    await rig.send(tap("off", on=False, order=8))
    await rig.send(tap("on", on=True, order=7))
    await rig.poll(tap("on2", on=True, order=6))
    assert rig.writes == [("sock-1", False)]
    assert rig.stages("on") == ["received", "done"]
    (done,) = rig.done("on")
    assert done["success"] is False and done["reason"] == "superseded"
    assert_signed(done)
    assert rig.acked()[0]["reason"] == "superseded"


async def test_a_tap_that_waited_behind_another_command_is_overtaken(rig):
    gate = asyncio.Event()

    async def _slow(*_):
        await gate.wait()
        return {}

    rig.executor.dispatch.side_effect = _slow
    await rig.send(write())
    await rig.send(tap("on", on=True, order=7))
    await rig.send(tap("off", on=False, order=8))
    gate.set()
    await rig.settle()
    assert rig.writes == [("sock-1", False)]
    assert rig.done("on")[0]["reason"] == "superseded"


async def test_commands_run_in_the_order_they_came(rig):
    for i in range(5):
        rig.direct.receive(command_message(tap(f"t{i}", on=i % 2 == 0, order=i + 1), rig.now()))
    await rig.settle()
    # Each may be overtaken, but nothing runs after a newer one.
    assert rig.writes[-1] == ("sock-1", True)
    assert rig.done("t4")[0]["success"] is True


# ── the checks still run ─────────────────────────────────────────────


async def test_a_command_with_an_unknown_key_stays_runnable(rig):
    stranger, _ = generate_keypair()
    sed = tap()["signedEventData"]
    forged = {**tap(), "signature": sign_payload(sed, stranger)}
    await rig.send(forged)
    unknown = {**tap(), "signingKeyId": "someone"}
    await rig.send(unknown)
    unsigned = {k: v for k, v in tap().items() if k != "signature"}
    await rig.send(unsigned)
    assert rig.writes == [] and rig.done("tap") == [] and rig.ledger.find("tap") is None
    await rig.poll(tap())
    assert rig.writes == [("sock-1", True)]


async def test_an_envelope_that_waits_for_a_clock_stays_runnable(rig, monkeypatch):
    poller = "custom_components.svitgrid.command_poller."
    with monkeypatch.context() as patch:
        patch.setattr(poller + "envelope_verdict", lambda *_: (module_retry(), None))
        await rig.send(tap())
    assert rig.writes == [] and rig.ledger.find("tap") is None
    await rig.poll(tap())
    assert len(rig.writes) == 1


def module_retry():
    from custom_components.svitgrid.envelope_check import ACTION_RETRY_LATER

    return ACTION_RETRY_LATER


async def test_the_envelope_is_checked_as_on_the_poll(rig):
    other = write()["signedEventData"]
    refused = _signed(tap(), other)
    await rig.send(refused)
    assert rig.writes == []
    (done,) = rig.done("tap")
    assert done["rejected"] is True and done["reason"] == "envelope_command_not_authorized"
    assert done["envelopeCheck"]["failed"] == ["command_not_authorized"]
    # Out of date is reported and runs, by both ways alike.
    await rig.send(tap("old", order=2, until=_until(-5)))
    await rig.poll(tap("old2", order=3, until=_until(-5)))
    assert rig.done("old")[0]["envelopeCheck"]["failed"] == ["envelope_expired"]
    assert rig.acked()[0]["envelopeCheck"]["failed"] == ["envelope_expired"]


async def test_a_tap_that_waited_too_long_does_not_run(rig):
    await rig.send(tap(expiresInMs=5_000), issuedAtMs=rig.now() - 6_000)
    assert rig.writes == []
    (done,) = rig.done("tap")
    assert done["reason"] == "expired_on_device" and done["result"]["heldMs"] >= 6_000
    await rig.send(tap("fresh", order=2, expiresInMs=5_000))
    assert len(rig.writes) == 1


# ── refused without an answer ────────────────────────────────────────


async def test_an_island_set_up_while_connected_refuses(rig):
    rig.allowed = False
    await rig.send(tap())
    assert rig.published == [] and rig.writes == [] and rig.ledger.find("tap") is None
    assert await rig.direct.admit(TOKEN, DEVICE) is None


async def test_nothing_runs_before_the_first_poll_or_after_the_poller_stopped(tmp_path):
    rig = Rig(tmp_path)
    await rig.start(first_poll=False)
    await rig.send(tap())
    assert rig.published == []
    await rig.poll()
    rig.poller.cancel()
    await rig.settle()
    await rig.send(tap())
    assert rig.published == [] and rig.writes == []
    await rig.stop()


@pytest.mark.parametrize("name", ["enable_island", "add_trusted_key", "set_cloud_endpoint"])
async def test_a_poll_only_command_has_no_effect_directly(rig, name):
    await rig.send({"id": "x", "command": name, "payload": {}, "order": 1})
    assert rig.published == [] and rig.acked() == []


async def test_too_many_waiting_messages_go_to_the_poll(rig, monkeypatch):
    monkeypatch.setattr(module, "WAITING_MAX", 2)
    for i in range(3):
        rig.direct.receive(command_message(tap(f"t{i}", order=i + 1), rig.now()))
    await rig.settle()
    assert rig.stages("t2") == [] and rig.stages("t1")
    await rig.send(tap("t3", order=9))
    assert rig.stages("t3")


# ── chargers ─────────────────────────────────────────────────────────


def _charge(command_id="ch", **over) -> dict:
    ocpp = {"chargePointId": "cp1", "action": "RemoteStartTransaction", "payload": {"idTag": "a"}}
    sed = {
        "command": "evse_ocpp",
        "deviceId": DEVICE,
        "payloadSha256": payload_sha256({"chargerId": "charger-1", "ocpp": ocpp}),
        "validUntil": _until(),
    }
    command = {"commandId": command_id, "type": "evse_ocpp", "chargerId": "charger-1"}
    return _signed({**command, "ocpp": ocpp, "order": 4, **over}, sed)


async def _charger_rig(tmp_path) -> tuple[Rig, AsyncMock]:
    rig = Rig(tmp_path)
    host = OcppHost(post_relay=AsyncMock(return_value=200), post_ack=AsyncMock())
    host._loop = AsyncMock()
    rig.ocpp = host
    socket = AsyncMock()
    entry = SimpleNamespace(charge_point_id="cp1", device_id="charger-1", confirmed=True)
    slot = SimpleNamespace(entry=entry, conn=SimpleNamespace(ws=socket, auth="ok"), session=None)
    host._slots = [slot]
    await rig.start()
    return rig, socket


async def test_a_charger_command_is_answered_when_the_charger_answers(tmp_path):
    rig, socket = await _charger_rig(tmp_path)
    await rig.send(_charge())
    await rig.send(_charge())
    assert socket.send_str.await_count == 1
    assert rig.stages("ch") == ["received", "received"]
    uid = json.loads(socket.send_str.await_args.args[0])[1]
    conn = rig.ocpp._slots[0].conn
    await rig.ocpp._on_frame("cp1", conn, json.dumps([3, uid, {"status": "Accepted"}]))
    await rig.settle()
    (done,) = rig.done("ch")
    assert "Accepted" in done["responseFrame"] and "signature" not in done
    await rig.poll(_charge())
    assert socket.send_str.await_count == 1
    rig.api.ack_charger_command.assert_awaited_once()
    rig.api.ack_command.assert_not_awaited()
    await rig.stop()


async def test_a_charger_command_cut_by_a_restart(tmp_path):
    rig, socket = await _charger_rig(tmp_path)
    await rig.send(_charge())
    await rig.stop()
    await rig.start()
    await rig.poll(_charge())
    assert socket.send_str.await_count == 1
    body = rig.api.ack_charger_command.await_args.args[2]
    assert body["status"] == "failed" and body["error"] == "restarted_before_answer"
    await rig.stop()


# ── a command that ends beside the loop ──────────────────────────────


class Stick:
    """An executor that waits for its Wi-Fi stick, then writes."""

    waits_for_stick = True

    def __init__(self):
        self.back = asyncio.Event()
        self.writes = 0

    async def dispatch_rule(self, _id, _name, _payload):
        await self.back.wait()
        self.writes += 1
        return True, {"done": 1}


@pytest.fixture
def stick(monkeypatch, rig):
    stick = Stick()
    monkeypatch.setattr(
        command_poller,
        "_anern_rule_executor",
        lambda name, *_: stick if name == "set_battery_charge" else None,
    )
    return stick


@pytest.mark.parametrize("way", ["send", "poll"])
async def test_a_write_that_waits_for_its_stick_is_answered_once_it_ends(rig, stick, way):
    """An answer before the write ends would say "failed". The server could
    then send the command again, and the inverter would be written twice."""
    await getattr(rig, way)(write())
    assert rig.ledger.find("write").running
    assert rig.done("write") == [] and rig.acked() == []
    await rig.send(write())
    await rig.poll(write())
    stick.back.set()
    await rig.settle()
    assert stick.writes == 1
    (answer,) = rig.done("write") or rig.acked()
    assert answer["success"] is True and answer["result"] == {"done": 1}


async def test_a_waiting_write_does_not_hold_up_a_tap(rig, stick):
    await rig.send(write())
    await rig.send(tap())
    assert rig.writes == [("sock-1", True)] and stick.writes == 0


async def test_a_waiting_write_that_a_reload_cut_is_answered_and_not_repeated(rig, stick):
    await rig.send(write())
    await rig.stop()
    await rig.start(same_process=True)
    stick.back.set()
    await rig.poll(write())
    assert stick.writes == 0
    assert {a["result"]["error"] for a in rig.acked()} == {"restarted_before_answer"}


async def test_work_beside_the_loop_that_ends_without_an_answer_is_answered(
    rig, stick, monkeypatch
):
    async def silent(**_):
        await stick.back.wait()

    monkeypatch.setattr(command_poller, "_run_on_executor", silent)
    await rig.send(write())
    assert rig.done("write") == []
    stick.back.set()
    await rig.settle()
    (done,) = rig.done("write")
    assert done["success"] is False and done["reason"] == "executor_error: no answer"
