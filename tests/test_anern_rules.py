"""Rules and events on an Anern EVO, around the vectors (svitgrid D-3743).

`test_anern_rule_vectors.py` replays the contract. Here: who may send a rule,
what a restart and a broken file leave of the owner's values, the turns of the
writers, and what the contract leaves to the host.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.svitgrid import command_poller, pi30_holds
from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.executors import pi30_rule_executor
from custom_components.svitgrid.executors.edge_box import EdgeBoxExecutor
from custom_components.svitgrid.executors.pi30_rule_executor import (
    CHECK_S,
    Pi30RuleExecutor,
    run_deadline_loop,
    wall_clock_ms,
)
from custom_components.svitgrid.eybond_at.pi30_rules import (
    FAMILY_BY_NAME,
    RULE_COMMANDS,
    Hold,
    Row,
    answer_of,
    plan_set,
    read_set,
)
from custom_components.svitgrid.eybond_at.pi30_settings import UnitView
from custom_components.svitgrid.harvest.event_scheduler_loop import _dispatch_all
from custom_components.svitgrid.http_views import SvitgridCommandsView
from custom_components.svitgrid.pi30_holds import Pi30HoldStore, pi30_hold_store
from custom_components.svitgrid.signing import generate_keypair, sign_payload

from . import test_commands_endpoint as endpoint
from .eybond_bench import run_bench
from .eybond_pi30_stick import PN, AnernStick
from .test_anern_rule_vectors import INVERTER, store_at
from .test_executors import test_edge_box as board

pytestmark = pytest.mark.usefixtures("socket_enabled")

MODEL = "anern_evo_6200"
OURS = {"expected_collectors": 1, "expected_pns": (PN,)}
CURRENT, PRIORITY, VOLTS = "max_charge_current", "priority_profile", "pi30_thresholds"
NOW = 1_798_048_800_000
HOUR = 3_600_000


class Clock:
    def __init__(self, now_ms=NOW):
        self.now_ms = now_ms

    def __call__(self):
        return self.now_ms


def current(amps, *, until=NOW + HOUR, **more):
    return (
        "set_battery_charge_current",
        {
            "inverterId": INVERTER,
            "setting": "maxChargeCurrent",
            "batteryChargeCurrentA": amps,
            "revertAtMs": until,
            **more,
        },
    )


def current_back(cmd_id, amps=60, expected=80):
    return (
        "restore_battery_charge_current",
        {
            "inverterId": INVERTER,
            "setting": "maxChargeCurrent",
            "batteryChargeCurrentA": amps,
            "expectedBatteryChargeCurrentA": expected,
            "cmdId": cmd_id,
        },
    )


def profile(name="battery_first", *, until=NOW + HOUR):
    payload = {"inverterId": INVERTER, "profile": name, "revertAt": until // 1000}
    return "apply_priority_profile", payload


def volts(to_grid, to_battery, *, until=NOW + HOUR):
    values = {"backToGridVoltage": to_grid, "backToBatteryVoltage": to_battery}
    return "set_pi30_thresholds", {"inverterId": INVERTER, **values, "revertAtMs": until}


def station(tmp_path, scenario, stick=None):
    """`scenario(bench, stick, start)`; `start()` is a start of Home Assistant."""
    stick = stick or AnernStick()
    clock = Clock()

    def make(bench, holds=None, **kw):
        return Pi30RuleExecutor(
            hub=bench.hub,
            pn=PN,
            model_id=MODEL,
            inverter_id=INVERTER,
            holds=holds or store_at(tmp_path / "holds.db"),
            now_ms=clock,
            **kw,
        )

    async def run(bench):
        await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
        stick.asked.clear()
        await scenario(bench, stick, lambda **kw: make(bench, **kw), clock)

    run_bench([stick], run, **OURS)
    return stick


async def saved(tmp_path, family=CURRENT):
    return await store_at(tmp_path / "holds.db").state(INVERTER, family)


# ── who may send a rule ────────────────────────────────────────────────────


class FakeRules(Pi30RuleExecutor):
    """The real executor, but for the inverter behind it."""

    def __init__(self, answer=(True, {"settings": {}})):
        super().__init__(
            hub=None,
            pn=PN,
            model_id=MODEL,
            inverter_id="i",
            holds=Pi30HoldStore(""),
            now_ms=lambda: NOW,
        )
        self.answer, self.ran = answer, []

    waits_for_stick = False

    async def dispatch_rule(self, cmd_id, command, payload):
        self.ran.append((cmd_id, command, payload))
        return self.answer

    async def write(self, key, value):
        raise AssertionError("the owner's write came over the wrong way")


async def from_the_cloud(executor, name, payload=None, *, api=None, **signed):
    api = api or AsyncMock()
    await take_from_the_cloud(api, executor, name, payload, **signed)
    await asyncio.gather(*command_poller._BESIDE_THE_LOOP)
    return api.ack_command.call_args.kwargs["body"]


async def take_from_the_cloud(
    api, executor, name, payload=None, *, signed_for="i", signed_name=None, cmd_id="c"
):
    admin, admin_public = generate_keypair()
    ours, _ = generate_keypair()
    payload = payload or {"inverterId": "i"}
    event = {
        "command": signed_name or name,
        "commandId": cmd_id,
        "inverterId": signed_for,
        "payload": payload,
    }
    await process_command(
        command={
            "commandId": cmd_id,
            "command": name,
            "payload": payload,
            "signature": sign_payload(event, admin),
            "signingKeyId": "admin",
            "signedEventData": event,
        },
        api_client=api,
        api_key="k",
        trusted_public_keys_hex={"admin": admin_public},
        our_private_key=ours,
        our_signing_key_id="ours",
        executor_version="0.40.0",
        keystore=AsyncMock(),
        executors_by_inverter={payload["inverterId"]: executor},
        envelope_enforce=False,
    )


@pytest.mark.parametrize("name", sorted(RULE_COMMANDS))
async def test_the_cloud_queue_takes_a_signed_rule(name):
    executor = FakeRules()
    ack = await from_the_cloud(executor, name)
    assert executor.ran == [("c", name, {"inverterId": "i"})]
    assert ack["success"] is True and ack["result"] == {"settings": {}}


async def test_a_failed_rule_is_no_success_and_keeps_its_answer():
    answer = {"error": "pi30_order", "settings": {"backToGridVoltage": 46}}
    ack = await from_the_cloud(FakeRules((False, answer)), "set_pi30_thresholds")
    assert ack["success"] is False and ack["result"] == answer
    assert not ack.get("rejected")


@pytest.mark.parametrize(
    "name",
    [
        "set_inverter_setting",
        "read_inverter_settings",
        "set_battery_charge",
        "set_work_mode",
        "set_smg_soc_thresholds",
        "set_srne_schedule",
    ],
)
async def test_the_cloud_queue_takes_nothing_else(name):
    executor = FakeRules()
    ack = await from_the_cloud(executor, name)
    assert executor.ran == [] and ack["rejected"] and not ack["success"]


@pytest.mark.parametrize("name", sorted(RULE_COMMANDS))
async def test_a_rule_signed_for_something_else_is_refused_at_every_level(name):
    executor = FakeRules()
    assert (await from_the_cloud(executor, name, signed_for="another"))["rejected"]
    assert (await from_the_cloud(executor, name, signed_name="set_battery_charge"))["rejected"]
    assert executor.ran == []


@pytest.mark.parametrize("name", ["set_pi30_thresholds", "restore_pi30_thresholds"])
async def test_the_voltages_of_other_inverters_are_refused_as_before(name):
    other = AsyncMock()
    on_board = EdgeBoxExecutor(None, "EC-1", "i", inverter={"modelId": MODEL})
    for executor in (other, on_board):
        ack = await from_the_cloud(executor, name)
        assert ack["rejected"] and ack["reason"] == "unsupported"
    other.dispatch.assert_not_awaited()


@pytest.mark.parametrize("name", sorted(RULE_COMMANDS))
async def test_the_home_network_and_an_island_take_no_rule(hass, name):
    executor = FakeRules()
    private_key, public_hex = generate_keypair()
    endpoint._install_keystore(hass, trusted_public_keys_hex={"admin": public_hex})
    endpoint._install_executor(hass, endpoint.INVERTER_ID, executor)
    payload = {"inverterId": endpoint.INVERTER_ID}
    body = endpoint._make_signed_body(private_key, "admin", name, payload, command_id="c")
    request = endpoint._FakeRequest(hass, island_key_header=endpoint.ISLAND_KEY, body=body)
    assert (await SvitgridCommandsView().post(request)).status == 422
    failure, _results = await _dispatch_all(executor, [(name, payload)], board.SIGNING)
    assert failure.reason == "unsupported_field"
    assert executor.ran == []


# ── a restart, a reload and a stick that is away ───────────────────────────


@pytest.mark.parametrize("binary", [True, False])
def test_the_deadline_gives_back_after_a_restart_without_the_cloud(tmp_path, binary):
    async def scenario(_bench, stick, start, clock):
        ok, answer = await start().dispatch_rule("cmd-1", *current(80))
        assert ok and answer == {
            "settings": {"maxChargeCurrent": 80},
            "prev": {"maxChargeCurrent": 60},
        }
        after = start()
        assert await after.check_deadline(CURRENT) is None
        clock.now_ms += HOUR
        assert (await after.check_deadline(CURRENT))["settings"] == {"maxChargeCurrent": 60}
        assert await saved(tmp_path) == (None, ("cmd-1",))
        # The cloud's own restore comes later, and is no news.
        assert await start().dispatch_rule("cmd-9", *current_back("cmd-1")) == (
            True,
            {"skipped": "superseded"},
        )

    stick = station(tmp_path, scenario, AnernStick(binary=binary))
    assert stick.setters == ["MCHGC080", "MCHGC060"]


def test_a_stick_that_is_away_keeps_the_record(tmp_path):
    told = []

    async def on_deadline(command, parts):
        told.append((command, parts.get("error")))

    async def scenario(bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *profile())
        executor = start(on_deadline=on_deadline)
        stick.powerless = True
        stick.connection.hang_up()
        await bench.until(lambda: bench.hub.session_for_pn(PN) is None)
        clock.now_ms += HOUR
        for _ in range(3):
            began = bench.now
            await executor.check_deadlines()
            assert bench.now - began < 1, "the next minute is another chance"
        assert told == [("restore_priority_profile", "pi30_stick_offline")]
        hold, _ = await saved(tmp_path, PRIORITY)
        assert hold.reached and set(hold.rows) == {"outputPriority", "chargerPriority"}
        clock.now_ms -= HOUR  # the clock is set back: it is due all the same
        stick.return_from_power_loss()
        await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
        await executor.check_deadlines()
        assert told[1:] == [("restore_priority_profile", None)]

    stick = station(tmp_path, scenario)
    assert stick.setters == ["POP02", "PCP02", "POP01", "PCP01"]


def test_a_deadline_that_is_refused_waits_five_minutes(tmp_path):
    async def scenario(bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        stick.on["MCHGC"] = lambda _c: "NAK"
        stick.replies["QMCHGCR"] = "010 020"
        clock.now_ms += HOUR
        hass = SimpleNamespace(is_stopping=False)
        loop = asyncio.ensure_future(run_deadline_loop(hass, [start()]))
        await asyncio.sleep(9.5 * CHECK_S)
        assert stick.setters.count("MCHGC060") == 2
        await asyncio.sleep(2 * 3600)
        # 13 in the first hour, and then one an hour.
        assert stick.setters.count("MCHGC060") in (13, 14, 15)
        loop.cancel()

    station(tmp_path, scenario)


def test_the_clock_of_a_new_box_is_none(monkeypatch):
    monkeypatch.setattr("time.time", lambda: 1000.0)
    assert wall_clock_ms() is None
    monkeypatch.setattr("time.time", lambda: NOW / 1000)
    assert wall_clock_ms() == NOW


# ── one writer at a time ───────────────────────────────────────────────────


def test_a_rule_the_owner_and_the_deadline_take_turns(tmp_path):
    async def scenario(_bench, stick, start, clock):
        executor = start()
        await executor.dispatch_rule("cmd-1", *current(80, until=NOW + 1000))
        clock.now_ms += 2000
        stick.asked.clear()
        rule, manual, due, snapshot = await asyncio.gather(
            executor.dispatch_rule("cmd-2", *profile()),
            executor.write("backToGridVoltage", 47),
            executor.check_deadline(CURRENT),
            executor.read_snapshot(),
        )
        assert rule[0] and manual["ok"] and due["ok"] and snapshot["protocol"] == "pi30"
        # Each writer reads the unit first, so its setters follow its own read.
        blocks = "|".join(c for c in stick.asked if c != "heartbeat").split("QMN")[1:]
        setters = [[c for c in b.split("|") if c[:1] in ("P", "M")] for b in blocks]
        assert setters == [["POP02", "PCP02"], ["PBCV47.0"], ["MCHGC060"], []]

    station(tmp_path, scenario)


def test_a_rule_waits_for_a_write_that_is_stuck_and_gives_up(tmp_path):
    async def scenario(_bench, stick, start, _clock):
        executor = start()
        await executor._lock.acquire()
        assert await executor.dispatch_rule("cmd-1", *current(80)) == (
            False,
            {"error": "bus_busy"},
        )
        assert set(stick.asked) <= {"heartbeat"}

    station(tmp_path, scenario)


# ── a file that fails ──────────────────────────────────────────────────────


class BrokenDisk(Pi30HoldStore):
    """Fails the reads or the writes that a test names."""

    def __init__(self, path):
        super().__init__(str(path), store_at(path)._hass)
        self.fails = lambda work: False

    async def _run(self, work):
        real, fails = pi30_holds._connect, self.fails(work)

        def connect(path):
            if fails:
                raise sqlite3.OperationalError("disk I/O error")
            return real(path)

        pi30_holds._connect = connect
        try:
            return await super()._run(work)
        finally:
            pi30_holds._connect = real


def test_no_rule_runs_while_the_file_cannot_be_used(tmp_path, caplog):
    async def scenario(_bench, stick, start, clock):
        disk = BrokenDisk(tmp_path / "holds.db")
        disk.fails = lambda _work: True
        executor = start(holds=disk)
        for _ in range(3):
            assert await executor.dispatch_rule("cmd-1", *current(80)) == (
                False,
                {"error": "bus_busy"},
            )
        assert stick.setters == []
        await executor.check_deadlines()

    station(tmp_path, scenario)
    assert caplog.text.count("cannot be used") == 1


def test_a_value_that_cannot_be_saved_is_not_replaced(tmp_path):
    async def scenario(_bench, stick, start, _clock):
        disk = BrokenDisk(tmp_path / "holds.db")
        executor = start(holds=disk)
        await disk.state(INVERTER, PRIORITY)
        disk.fails = lambda _work: True
        ok, answer = await executor.dispatch_rule("cmd-1", *profile())
        assert (ok, answer) == (False, {"error": "bus_busy"})
        assert stick.setters == []
        disk.fails = lambda _work: False
        assert (await executor.dispatch_rule("cmd-1", *profile()))[0], "nothing is over"

    station(tmp_path, scenario)


def test_a_disk_that_fills_up_between_two_setters_loses_no_value(tmp_path):
    async def scenario(_bench, stick, start, clock):
        disk = BrokenDisk(tmp_path / "holds.db")
        executor = start(holds=disk)

        def full_from_now(_c):
            disk.fails = lambda _work: True
            return stick.apply("POP02")

        stick.on["POP02"] = full_from_now
        ok, answer = await executor.dispatch_rule("cmd-1", *profile())
        assert (ok, answer["error"], answer.get("prev")) == (
            False,
            "bus_busy",
            {"protocol": "pi30_vmii", "outputPriority": 1, "chargerPriority": 1},
        )
        assert stick.setters == ["POP02"]
        # On the disk: the row that was saved before the setter.
        hold, _ = await saved(tmp_path, PRIORITY)
        assert hold.rows == {"outputPriority": Row(1, (2,))}
        # A restart now gives the value back.
        clock.now_ms += HOUR
        assert (await start().check_deadline(PRIORITY))["settings"]["outputPriority"] == 1

    station(tmp_path, scenario)


def test_what_the_file_missed_is_saved_later(tmp_path):
    async def scenario(_bench, stick, start, _clock):
        disk = BrokenDisk(tmp_path / "holds.db")
        executor = start(holds=disk)
        await executor.dispatch_rule("cmd-1", *current(80))
        disk.fails = lambda _work: True
        assert (await executor.dispatch_rule("cmd-9", *current_back("cmd-1")))[0]
        assert (await saved(tmp_path))[0] is not None
        # This run knows that it is over, and the next minute saves it.
        assert await executor.check_deadline(CURRENT) is None
        disk.fails = lambda _work: False
        await executor.check_deadlines()
        assert await saved(tmp_path) == (None, ("cmd-1",))

    station(tmp_path, scenario)


async def test_a_damaged_file_is_moved_aside_with_an_error(tmp_path, caplog):
    path = tmp_path / "holds.db"
    path.write_bytes(b"not a database, and long enough to be read as one" * 40)
    store = Pi30HoldStore(str(path))
    assert await store.state(INVERTER, CURRENT) == (None, ())
    hold = Hold("cmd-1", NOW, {"maxChargeCurrent": Row(60, (80,))})
    await store.save(INVERTER, CURRENT, hold, ())
    assert (await Pi30HoldStore(str(path)).state(INVERTER, CURRENT))[0] == hold
    assert len(list(tmp_path.glob("holds.db.damaged-*"))) == 1
    assert [r.levelno for r in caplog.records if "was damaged" in r.message] == [logging.ERROR]


async def test_a_damaged_record_is_named_in_the_log(tmp_path, caplog):
    path = tmp_path / "holds.db"
    hold = Hold("cmd-1", NOW, {"maxChargeCurrent": Row(60, (80,))})
    await Pi30HoldStore(str(path)).save(INVERTER, CURRENT, hold, ("cmd-0",))
    await Pi30HoldStore(str(path)).save("other", CURRENT, hold, ())
    with sqlite3.connect(path) as conn:
        broken = json.dumps({"cmdId": "cmd-1", "values": {"maxChargeCurrent": {"prior": None}}})
        conn.execute("UPDATE holds SET record = ? WHERE inverter_id = ?", (broken, INVERTER))
    store = Pi30HoldStore(str(path))
    assert await store.state(INVERTER, CURRENT) == (None, ())
    assert (await store.state("other", CURRENT))[0] == hold
    assert "is damaged" in caplog.text and broken in caplog.text
    await store.save(INVERTER, CURRENT, hold, ())
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM damaged").fetchall() == [(INVERTER, CURRENT, broken)]


async def test_a_reload_keeps_the_store(hass):
    assert pi30_hold_store(hass) is pi30_hold_store(hass)


# ── the owner's write ──────────────────────────────────────────────────────


def test_a_choice_in_the_app_while_the_file_is_away_is_kept(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        disk = BrokenDisk(tmp_path / "holds.db")
        disk.fails = lambda _work: True
        executor = start(holds=disk)
        result = await executor.write("maxChargeCurrent", 80)
        assert result["ok"] and "windowCmdId" not in result
        disk.fails = lambda _work: False
        disk._retry_at = 0
        clock.now_ms += HOUR
        parts = await executor.check_deadline(CURRENT)
        assert parts["skipped"] == "already_held", "80 A is the owner's now"

    stick = station(tmp_path, scenario)
    assert stick.setters == ["MCHGC080"]


def test_a_choice_on_another_unit_leaves_the_record_of_the_old_one(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        stick.replies["QID"] = "11111111111111"
        executor = start()
        result = await executor.write("maxChargeCurrent", 70)
        assert result["ok"] and "windowCmdId" not in result
        clock.now_ms += HOUR
        parts = await executor.check_deadline(CURRENT)
        assert parts["error"] == "pi30_identity_changed"
        assert await saved(tmp_path) == (None, ("cmd-1",))

    stick = station(tmp_path, scenario)
    assert stick.setters == ["MCHGC080", "MCHGC070"]


ZERO_QID, OTHER_QID, REAL_QID = "0" * 14, "11111111111111", "96332309100452"
# During a hold of cmd-1. None is the deadline.
DURING_A_HOLD = {
    "deadline": None,
    "restore": ("cmd-9", *current_back("cmd-1")),
    "set": ("cmd-2", *current(70)),
}


async def in_a_hold(executor, clock, command):
    if command is not None:
        return await executor.run_rule(*command)
    clock.now_ms += HOUR
    return await executor.check_deadline(CURRENT)


@pytest.mark.parametrize("command", DURING_A_HOLD.values(), ids=DURING_A_HOLD)
def test_max_charge_current_zero_qid_is_not_read_and_keeps_the_hold(tmp_path, command):
    """An inverter that is still starting can give it with a good QPIRI."""

    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        stick.replies["QID"] = ZERO_QID
        parts = await in_a_hold(start(), clock, command)
        assert parts == {"ok": False, "error": "pi30_not_read"}
        hold, ended = await saved(tmp_path)
        assert (hold.cmd_id, hold.qid, ended) == ("cmd-1", REAL_QID, ())
        assert hold.rows["maxChargeCurrent"].prior == 60
        assert stick.setters == ["MCHGC080"]
        stick.replies["QID"] = REAL_QID
        assert (await in_a_hold(start(), clock, command))["ok"]

    station(tmp_path, scenario)


@pytest.mark.parametrize("name", ["deadline", "restore"])
def test_max_charge_current_other_qid_still_ends_the_hold(tmp_path, name):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        stick.replies["QID"] = OTHER_QID
        parts = await in_a_hold(start(), clock, DURING_A_HOLD[name])
        assert parts["error"] == "pi30_identity_changed"
        assert await saved(tmp_path) == (None, ("cmd-1",))

    assert station(tmp_path, scenario).setters == ["MCHGC080"]


@pytest.mark.parametrize("from_file", [False, True])
def test_max_charge_current_set_zero_qid_does_not_name_the_unit(tmp_path, from_file):
    """Else the real QID would later look like another inverter. `from_file`: an
    earlier version saved the zeros."""

    async def scenario(_bench, stick, start, clock):
        stick.replies["QID"] = ZERO_QID
        await start().dispatch_rule("cmd-1", *current(80))
        if from_file:
            hold, ended = await saved(tmp_path)
            store = store_at(tmp_path / "holds.db")
            await store.save(INVERTER, CURRENT, replace(hold, qid=ZERO_QID), ended)
        assert (await saved(tmp_path))[0].qid is None
        stick.replies["QID"] = REAL_QID
        clock.now_ms += HOUR
        assert (await start().check_deadline(CURRENT))["ok"]

    assert station(tmp_path, scenario).setters == ["MCHGC080", "MCHGC060"]


def test_a_choice_after_a_zero_qid_still_moves_the_saved_value(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        stick.replies["QID"] = ZERO_QID
        executor = start()
        assert (await executor.write("maxChargeCurrent", 70))["windowCmdId"] == "cmd-1"
        stick.replies["QID"] = REAL_QID
        assert (await executor.write("buzzer", 0))["ok"], "the real QID is not another one"
        stick.replies["QID"] = ZERO_QID
        result = await executor.write("buzzer", 1)
        assert result["error"] == "pi30_not_read"
        stick.replies["QID"] = REAL_QID
        clock.now_ms += HOUR
        await executor.check_deadline(CURRENT)

    assert "MCHGC060" not in station(tmp_path, scenario).setters


def test_a_write_of_another_setting_says_nothing_about_a_hold(tmp_path):
    async def scenario(_bench, _stick, start, _clock):
        executor = start()
        await executor.dispatch_rule("cmd-1", *current(80))
        before = await saved(tmp_path)
        for key, value in (("buzzer", 0), ("maxAcChargeCurrent", 40), ("outputPriority", 2)):
            assert "windowCmdId" not in await executor.write(key, value)
        assert await saved(tmp_path) == before

    station(tmp_path, scenario)


def test_of_two_voltages_that_do_not_fit_the_later_choice_stays():
    hold = Hold(
        "cmd-1",
        NOW + HOUR,
        {
            "backToGridVoltage": Row(50, (46,), owner=True),
            "backToBatteryVoltage": Row(54, (52,)),
        },
    )
    fields = AnernStick().fields
    fields[8], fields[22] = "46.0", "49.0"  # 49 V was picked on the screen
    unit = UnitView.of(" ".join(fields), None, None)
    command = read_set(FAMILY_BY_NAME[VOLTS], volts(47, 54)[1], NOW, read_told=False)
    plan = plan_set(MODEL, command, hold, unit)
    assert plan.rows == {
        "backToGridVoltage": Row(50, (46,), owner=False),
        "backToBatteryVoltage": Row(49, (), owner=True),
    }


# ── what the vectors leave open ────────────────────────────────────────────


def test_a_stick_that_leaves_between_two_setters(tmp_path):
    async def scenario(bench, stick, start, clock):
        executor = start()
        reads = []

        def read(_c):
            reads.append(1)
            if len(reads) == 2:  # the read-back of the first setter
                asyncio.get_running_loop().call_later(0.21, stick.connection.hang_up)
            return " ".join(stick.fields)

        stick.redials = False
        stick.on["QPIRI"] = read
        ok, answer = await executor.dispatch_rule("cmd-1", *profile())
        assert not ok and answer["error"] in ("pi30_stick_offline", "pi30_write_unconfirmed")
        hold, ended = await saved(tmp_path, PRIORITY)
        assert hold.rows["outputPriority"] == Row(1, (2,)) and ended == ()

    station(tmp_path, scenario)


def test_a_nak_to_the_model_is_not_another_unit(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        for query in ("QMN", "QPIRI"):
            stick.on[query] = lambda _c: "NAK"
            clock.now_ms += HOUR
            executor = start()
            assert (await executor.check_deadline(CURRENT))["error"] == "pi30_not_read"
            assert (await saved(tmp_path))[0] is not None, "the owner's value stays on record"
            del stick.on[query]

    station(tmp_path, scenario)


def test_no_restore_writes_solar_only_or_full(tmp_path):
    """The owner picked it in the app, and the event's value on the screen."""

    async def scenario(_bench, stick, start, clock):
        store = store_at(tmp_path / "holds.db")
        row = {"chargerPriority": Row(0, (2,), owner=True)}
        await store.save(INVERTER, PRIORITY, Hold("cmd-1", NOW + HOUR, row), ())
        row = {"backToBatteryVoltage": Row(0, (56,), owner=True)}
        await store.save(INVERTER, VOLTS, Hold("cmd-2", NOW + HOUR, row), ())
        stick.fields[17], stick.fields[22] = "2", "56.0"
        clock.now_ms += HOUR
        executor = start()
        for family in (PRIORITY, VOLTS):
            assert (await executor.check_deadline(family))["skipped"] == "superseded"

    assert station(tmp_path, scenario).setters == []


@pytest.mark.parametrize("held", ["0", "3"])
@pytest.mark.parametrize("name", ["battery_first", "grid_charge"])
def test_no_profile_replaces_solar_as_the_charger(tmp_path, held, name):
    """Some units read 3 for solar first. Nobody knows a way back to it."""

    async def scenario(_bench, _stick, start, _clock):
        ok, answer = await start().dispatch_rule("cmd-1", *profile(name))
        assert (ok, answer["error"]) == (False, "pi30_cso_unavailable")
        assert (answer["key"], answer["held"]) == ("chargerPriority", int(held))
        assert await saved(tmp_path, PRIORITY) == (None, ())

    stick = AnernStick()
    stick.fields[17] = held
    assert station(tmp_path, scenario, stick).setters == []


@pytest.mark.parametrize("by_the_cloud", [False, True])
def test_a_saved_3_is_not_written_back_and_is_named(tmp_path, by_the_cloud):
    """A record of a version that let a profile replace it."""

    async def scenario(_bench, stick, start, clock):
        rows = {"outputPriority": Row(1, (2,)), "chargerPriority": Row(3, (2,))}
        store = store_at(tmp_path / "holds.db")
        await store.save(INVERTER, PRIORITY, Hold("cmd-1", NOW + HOUR, rows), ())
        stick.fields[16], stick.fields[17] = "2", "2"
        clock.now_ms += HOUR
        if by_the_cloud:
            prev = {"protocol": "pi30_vmii", "outputPriority": 1, "chargerPriority": 3}
            payload = {"inverterId": INVERTER, "profile": "battery_first", "prev": prev}
            ok, parts = await start().dispatch_rule(
                "cmd-9", "restore_priority_profile", payload | {"cmdId": "cmd-1"}
            )
            assert ok
        else:
            parts = await start().check_deadline(PRIORITY)
        assert parts["left"] == {"chargerPriority": 2}
        assert parts["settings"] == {"outputPriority": 1, "chargerPriority": 2}
        assert await saved(tmp_path, PRIORITY) == (None, ("cmd-1",))

    assert station(tmp_path, scenario).setters == ["POP01"]


def test_a_restore_that_lands_on_a_third_value_is_tried_again(tmp_path):
    async def scenario(_bench, stick, start, clock):
        executor = start()
        await executor.dispatch_rule("cmd-1", *current(80))
        stick.on["MCHGC060"] = lambda _c: stick.apply("MCHGC070")
        ok, answer = await executor.dispatch_rule("cmd-9", *current_back("cmd-1"))
        assert (ok, answer["error"], answer["held"]) == (False, "pi30_not_kept", 70)
        assert (await saved(tmp_path))[0].rows == {"maxChargeCurrent": Row(60, (70,))}
        del stick.on["MCHGC060"]
        assert (await executor.dispatch_rule("cmd-9", *current_back("cmd-1")))[0]

    stick = station(tmp_path, scenario)
    assert stick.setters == ["MCHGC080", "MCHGC060", "MCHGC060"]


def test_a_unit_that_answers_slowly_gets_both_setters_and_the_way_back(tmp_path):
    async def scenario(bench, stick, start, _clock):
        stick.delay = 1.4
        stick.on["PCP02"] = lambda _c: "NAK"
        ok, answer = await start().dispatch_rule("cmd-1", *profile())
        assert (ok, answer["error"]) == (False, "pi30_write_refused")
        assert await saved(tmp_path, PRIORITY) == (None, ("cmd-1",))

    stick = station(tmp_path, scenario)
    assert stick.setters == ["POP02", "PCP02", "POP01"]


def test_a_payload_is_judged_before_the_inverter_is_asked(tmp_path):
    name, good = volts(48, 56)
    bad = [
        good | {"backToGridVoltage": "48"},
        good | {"backToGridVoltage": True},
        good | {"revertAtMs": float("nan")},
        {k: v for k, v in good.items() if k != "backToBatteryVoltage"},
        good | {"prev": {"backToGridVoltage": 46}, "cmdId": "x"},
    ]

    async def scenario(_bench, stick, start, _clock):
        executor = start()
        for payload in bad:
            assert await executor.dispatch_rule("c", name, payload) == (
                False,
                {"error": "bad_payload"},
            )
        smg = {"inverterId": INVERTER, "batteryChargeCurrentA": 80, "revertAtMs": NOW + HOUR}
        assert (await executor.run_rule("c", "set_battery_charge_current", smg))["error"] == (
            "bad_payload"
        )
        assert stick.asked == []

    station(tmp_path, scenario)


# ── the form of an answer ──────────────────────────────────────────────────


def test_each_family_answers_in_its_own_form():
    pair, old = (
        {"outputPriority": 2, "chargerPriority": 2},
        {"outputPriority": 1, "chargerPriority": 1},
    )
    name = "pi30_vmii"
    done = answer_of("apply_priority_profile", {"ok": True, "settings": pair, "prev": old})
    assert (done["protocol"], done["applied"], done["alreadyActive"]) == (name, pair, False)
    assert done["prev"] == {"protocol": name, **old}
    held = {"ok": True, "settings": pair, "prev": old, "skipped": "already_held"}
    assert answer_of("apply_priority_profile", held)["alreadyActive"] is True
    back = answer_of("restore_priority_profile", {"ok": True, "settings": old})
    assert (back["protocol"], back["restored"]) == (name, old)
    over = answer_of("restore_priority_profile", {"ok": True, "skipped": "superseded"})
    assert over == {"protocol": name, "restored": None, "skipped": "superseded"}

    v, w = {"backToGridVoltage": 48}, {"backToGridVoltage": 46}
    done = answer_of("set_pi30_thresholds", {"ok": True, "settings": v, "prev": w})
    assert (done["protocol"], done["prev"], done["applied"]) == ("pi30", w, v)
    over = {"ok": True, "skipped": "superseded", "settings": v}
    assert answer_of("restore_pi30_thresholds", over) == {"skipped": "superseded", "settings": v}
    error = {"ok": False, "error": "pi30_order", "partial": True}
    assert answer_of("set_pi30_thresholds", error) == {"error": "pi30_order", "partial": True}


# ── from the cloud queue to the stick ──────────────────────────────────────


def grid_current(amps):
    keys = {"inverterId": INVERTER, "setting": "maxAcChargeCurrent", "currentA": amps}
    return "set_grid_charge_current", keys | {"revertAtMs": NOW + HOUR}


@pytest.mark.parametrize("binary", [True, False])
@pytest.mark.parametrize(
    ("event", "back", "wire"),
    [
        (
            profile(),
            ("restore_priority_profile", {"prev": {"outputPriority": 1, "chargerPriority": 1}}),
            ["POP02", "PCP02", "POP01", "PCP01"],
        ),
        (
            volts(48, 56),
            (
                "restore_pi30_thresholds",
                {"backToGridVoltage": 46, "backToBatteryVoltage": 54},
            ),
            ["PBCV48.0", "PBDV56.0", "PBDV54.0", "PBCV46.0"],
        ),
        (current(80), current_back("c-set"), ["MCHGC080", "MCHGC060"]),
        (
            grid_current(50),
            (
                "restore_grid_charge_current",
                {"setting": "maxAcChargeCurrent", "currentA": 30, "expectedCurrentA": 50},
            ),
            ["MUCHGC050", "MUCHGC030"],
        ),
    ],
    ids=["profile", "voltages", "battery current", "grid current"],
)
def test_a_signed_rule_goes_from_the_queue_to_the_stick(tmp_path, event, back, wire, binary):
    async def scenario(_bench, stick, start, _clock):
        executor = start()
        before = [f.lstrip("0") for f in stick.fields]
        for cmd_id, (name, payload) in (("c-set", event), ("c-back", back)):
            payload = {"inverterId": INVERTER, "cmdId": "c-set"} | payload
            if name == event[0]:
                del payload["cmdId"]
            ack = await from_the_cloud(executor, name, payload, signed_for=INVERTER, cmd_id=cmd_id)
            assert ack["success"] is True and not ack.get("rejected"), ack
            assert "error" not in ack["result"]
        assert [f.lstrip("0") for f in stick.fields] == before

    assert station(tmp_path, scenario, AnernStick(binary=binary)).setters == wire


# ── a stick that has not connected yet ─────────────────────────────────────


def right_after_a_reload(tmp_path, scenario, stick):
    """`scenario(bench, executor)` begins with the hub, before the stick is here."""

    async def run(bench):
        executor = Pi30RuleExecutor(
            hub=bench.hub,
            pn=PN,
            model_id=MODEL,
            inverter_id=INVERTER,
            holds=store_at(tmp_path / "holds.db"),
            now_ms=lambda: NOW + int(bench.now * 1000),
        )
        assert bench.hub.session_for_pn(PN) is None
        await scenario(bench, executor)

    run_bench([stick], run, **OURS)
    return stick


def test_a_restore_right_after_a_reload_waits_for_the_stick(tmp_path):
    async def event(_bench, _stick, start, _clock):
        assert (await start().dispatch_rule("c-set", *profile()))[0]

    before = station(tmp_path, event)
    after = AnernStick()
    after.fields = before.fields

    async def scenario(_bench, executor):
        name = "restore_priority_profile"
        payload = {
            "inverterId": INVERTER,
            "cmdId": "c-set",
            "prev": {"outputPriority": 1, "chargerPriority": 1},
        }
        ack = await from_the_cloud(executor, name, payload, signed_for=INVERTER)
        assert ack["success"] is True, ack

    assert right_after_a_reload(tmp_path, scenario, after).setters == ["POP01", "PCP01"]


def test_a_stick_that_does_not_come_fails_the_command_as_before(tmp_path):
    stick = AnernStick()
    stick.powerless = True

    async def scenario(bench, executor):
        ok, answer = await executor.dispatch_rule("c-1", *profile())
        assert (ok, answer["error"]) == (False, "pi30_stick_offline")
        assert bench.now == pytest.approx(40, abs=1), "counted from the start"
        began = bench.now
        ok, answer = await executor.dispatch_rule("c-2", *profile())
        assert (ok, answer["error"]) == (False, "pi30_stick_offline")
        assert bench.now - began < 1

    right_after_a_reload(tmp_path, scenario, stick)


def test_commands_that_wait_for_the_stick_hold_up_no_other_and_keep_their_order(tmp_path):
    stick = AnernStick()

    async def scenario(bench, executor):
        api = AsyncMock()

        async def take(cmd_id, name, payload):
            await take_from_the_cloud(
                api, executor, name, payload, signed_for=INVERTER, cmd_id=cmd_id
            )

        await take("c-1", *current(80))
        await take("c-2", *current_back("c-1"))
        other = FakeRules()
        await take_from_the_cloud(api, other, "restore_priority_profile", cmd_id="c-3")
        assert bench.now == 0
        assert [c.kwargs["command_id"] for c in api.ack_command.await_args_list] == ["c-3"]
        await asyncio.gather(*command_poller._BESIDE_THE_LOOP)
        answers = {
            c.kwargs["command_id"]: c.kwargs["body"]["success"]
            for c in api.ack_command.await_args_list
        }
        assert answers == {"c-3": True, "c-1": True, "c-2": True}

    assert right_after_a_reload(tmp_path, scenario, stick).setters == ["MCHGC080", "MCHGC060"]


def test_an_event_that_ends_while_its_set_waits_is_not_begun(tmp_path):
    stick = AnernStick()
    stick.powerless = True

    async def scenario(bench, executor):
        async def ends_at(seconds):
            return await executor.dispatch_rule("c-1", *current(80, until=NOW + seconds * 1000))

        waiting = asyncio.ensure_future(ends_at(10))
        await asyncio.sleep(20)
        stick.return_from_power_loss()
        answer = await waiting
        assert answer == await ends_at(5) == (False, {"error": "bad_payload"})
        assert (await saved(tmp_path))[0] is None

    assert right_after_a_reload(tmp_path, scenario, stick).setters == []


def test_every_command_of_a_poll_gets_its_turn_when_the_stick_comes_late(tmp_path):
    stick = AnernStick()
    stick.powerless = True

    async def scenario(bench, executor):
        back = {"inverterId": INVERTER, "prev": {"outputPriority": 1, "chargerPriority": 1}}
        rules = [
            asyncio.ensure_future(executor.dispatch_rule(cmd_id, *command))
            for cmd_id, command in (
                ("c-1", profile()),
                ("c-2", ("restore_priority_profile", back | {"cmdId": "c-1"})),
                ("c-3", current(80)),
                ("c-4", current_back("c-3")),
            )
        ]
        await asyncio.sleep(0)
        owner = asyncio.ensure_future(executor.write("buzzer", 0))
        await asyncio.sleep(36)
        stick.return_from_power_loss()
        assert [ok for ok, _answer in await asyncio.gather(*rules)] == [True] * 4
        assert (await owner)["error"] == "bus_busy", "the app waits for the owner's write"

    wire = ["POP02", "PCP02", "POP01", "PCP01", "MCHGC080", "MCHGC060"]
    assert right_after_a_reload(tmp_path, scenario, stick).setters == wire


# ── the file and the reload ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("cut_off", "held", "wanted"),
    [
        (42, (50, 49), (48, 49)),
        (42, (50, 49), (50, 56)),
        (42, (50, 49), (48, 56)),
        (46, (46, 54), (48, 54)),
    ],
)
def test_no_event_starts_over_voltages_that_are_out_of_order(tmp_path, cut_off, held, wanted):
    """A restore could not put them back, also when only one was written."""

    async def scenario(_bench, stick, start, _clock):
        stick.fields[8], stick.fields[22] = (f"{v:.1f}" for v in held)
        stick.fields[9] = f"{cut_off:.1f}"
        ok, answer = await start().dispatch_rule("cmd-1", *volts(*wanted))
        assert (ok, answer["error"]) == (False, "pi30_order")
        assert (await saved(tmp_path, VOLTS))[0] is None

    assert station(tmp_path, scenario).setters == []


def test_a_hold_from_the_payload_is_renewed_over_voltages_out_of_order(tmp_path):
    """It is no new hold: the order of what the inverter holds is not judged."""
    name, payload = volts(48, 56)
    payload |= {
        "cmdId": "cmd-0",
        "prev": {"backToGridVoltage": 46.0, "backToBatteryVoltage": 54.0},
        "expectedBackToGridVoltage": 50.0,
        "expectedBackToBatteryVoltage": 49.0,
    }

    async def scenario(_bench, stick, start, _clock):
        stick.fields[8], stick.fields[22] = "50.0", "49.0"
        ok, answer = await start().dispatch_rule("cmd-1", name, payload)
        assert ok, answer
        rows = (await saved(tmp_path, VOLTS))[0].rows
        assert {key: row.prior for key, row in rows.items()} == payload["prev"]

    assert len(station(tmp_path, scenario).setters) == 2


def test_full_is_no_voltage_that_is_out_of_order():
    fields = AnernStick().fields
    fields[8], fields[22] = "46.0", "0.0"
    unit = UnitView.of(" ".join(fields), None, None)
    command = read_set(FAMILY_BY_NAME[VOLTS], volts(47, 56)[1], NOW, read_told=False)
    assert plan_set(MODEL, command, None, unit).code == "pi30_not_offered"


async def test_a_reload_in_the_middle_of_a_save_leaves_disk_and_memory_alike(tmp_path):
    path = tmp_path / "holds.db"
    store = Pi30HoldStore(str(path))
    await store.state(INVERTER, CURRENT)
    hold = Hold("cmd-1", NOW, {"maxChargeCurrent": Row(60, (80,))})
    began, real = asyncio.Event(), store._run

    async def slow(work):
        began.set()
        await asyncio.sleep(0.05)
        return await real(work)

    store._run = slow
    task = asyncio.ensure_future(store.save(INVERTER, CURRENT, hold, ()))
    await began.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert (await store.state(INVERTER, CURRENT))[0] == hold
    assert (await Pi30HoldStore(str(path)).state(INVERTER, CURRENT))[0] == hold


def test_a_choice_that_waits_for_the_file_survives_a_reload(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        disk = BrokenDisk(tmp_path / "holds.db")
        disk.fails = lambda _work: True
        assert (await start(holds=disk).write("maxChargeCurrent", 80))["ok"]
        disk.fails = lambda _work: False
        disk._retry_at = 0
        clock.now_ms += HOUR
        parts = await start(holds=disk).check_deadline(CURRENT)
        assert parts["skipped"] == "already_held", "80 A is the owner's now"

    assert station(tmp_path, scenario).setters == ["MCHGC080"]


def test_a_look_at_the_deadlines_changes_nothing_while_a_command_runs(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        executor = start()
        await executor.read_snapshot()
        unit = UnitView.of(" ".join(stick.fields), None, None)
        waiting = executor._holds.unread_choices.setdefault(INVERTER, {})
        waiting["maxChargeCurrent"] = (70.0, unit, None)
        await executor._lock.acquire()
        clock.now_ms += HOUR
        look = asyncio.ensure_future(executor.check_deadline(CURRENT))
        await asyncio.sleep(1)
        assert "maxChargeCurrent" in waiting, "the command that runs has the record"
        look.cancel()

    station(tmp_path, scenario)


def test_the_error_of_each_hold_is_told_and_again_after_a_day(tmp_path, caplog, monkeypatch):
    assert pi30_rule_executor.TELL_AGAIN_S == 86400
    monkeypatch.setattr(pi30_rule_executor, "TELL_AGAIN_S", 300.0)
    told = []

    async def on_deadline(_command, parts):
        told.append(parts.get("error"))

    async def scenario(bench, stick, start, clock):
        executor = start(on_deadline=on_deadline)
        store = executor._holds
        stick.powerless = True
        stick.connection.hang_up()
        await asyncio.sleep(1)
        clock.now_ms += HOUR
        for cmd_id in ("cmd-1", "cmd-2"):
            hold = Hold(cmd_id, NOW, {"maxChargeCurrent": Row(60, (80,))})
            await store.save(INVERTER, CURRENT, hold, ())
            for _ in range(3):
                await executor.check_deadlines()
        assert told == ["pi30_stick_offline"] * 2
        await asyncio.sleep(300)
        await executor.check_deadlines()
        assert len(told) == 3

    station(tmp_path, scenario)
    assert caplog.text.count("still not given back") == 1


def test_a_fault_in_one_family_leaves_the_others_their_deadline(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        executor, real = start(), Pi30RuleExecutor.check_deadline
        clock.now_ms += HOUR

        async def check(name):
            if name != CURRENT:
                raise RuntimeError("a bug")
            return await real(executor, name)

        executor.check_deadline = check
        await executor.check_deadlines()

    assert station(tmp_path, scenario).setters == ["MCHGC080", "MCHGC060"]


# ── what the cloud learns about a hold that ended here ─────────────────────


async def report_after_restart(tmp_path):
    store = store_at(tmp_path / "holds.db")
    await store.open_holds()
    return store.ends_report([INVERTER])


CURRENT_BACK = {"cmdId": "cmd-1", "ok": True, "action": "battery_charge_current"}


def test_the_cloud_gets_each_end_until_a_later_hold_ends(tmp_path):
    async def scenario(_bench, _stick, start, clock):
        executor = start()
        store = executor._holds
        await executor.dispatch_rule("cmd-1", *current(80))
        await executor.dispatch_rule("cmd-2", *volts(47, 55))
        await executor.check_deadlines()
        assert store.ends_report([INVERTER]) is None, "nothing has ended"
        clock.now_ms += HOUR
        at = clock.now_ms // 1000
        await executor.check_deadlines()
        both = {
            "at": at,
            "cmdId": "cmd-2",
            "ok": True,
            "action": "pi30_thresholds",
            "more": [{"at": at, **CURRENT_BACK}],
        }
        assert store.ends_report([INVERTER]) == both
        assert await report_after_restart(tmp_path) == both
        assert store.ends_report(["another"]) is None

        clock.now_ms += HOUR
        await executor.check_deadlines()
        until = clock.now_ms + HOUR
        await executor.dispatch_rule("cmd-3", *volts(47, 55, until=until))
        assert store.ends_report([INVERTER]) == both, "until that hold ends"
        clock.now_ms = until
        await executor.check_deadlines()
        assert store.ends_report([INVERTER])["cmdId"] == "cmd-3"

    station(tmp_path, scenario)


def test_an_end_that_a_command_made_is_in_its_answer_only(tmp_path):
    async def scenario(_bench, _stick, start, _clock):
        executor = start()
        await executor.dispatch_rule("cmd-1", *current(80))
        assert (await executor.dispatch_rule("cmd-9", *current_back("cmd-1")))[0]
        await executor.check_deadlines()
        assert executor._holds.ends_report([INVERTER]) is None

    station(tmp_path, scenario)


def test_a_voltage_that_stays_is_named_with_its_value(tmp_path):
    async def scenario(_bench, stick, start, clock):
        executor = start()
        rows = {
            "backToGridVoltage": Row(51, (48,), owner=True),
            "backToBatteryVoltage": Row(50, (56,)),
        }
        await executor._holds.save(INVERTER, VOLTS, Hold("cmd-1", NOW + HOUR, rows), ())
        stick.fields[8], stick.fields[22] = "48.0", "56.0"
        clock.now_ms += HOUR
        await executor.check_deadlines()
        assert await report_after_restart(tmp_path) == {
            "at": clock.now_ms // 1000,
            "cmdId": "cmd-1",
            "ok": True,
            "action": "pi30_thresholds",
            "left": {"backToBatteryVoltage": 56},
        }

    station(tmp_path, scenario)


def test_a_failed_end_keeps_its_time_until_the_value_is_back(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        stick.on["MCHGC"] = lambda _c: "NAK"
        stick.replies["QMCHGCR"] = "010 020"
        clock.now_ms += HOUR
        failed = {
            "at": clock.now_ms // 1000,
            "cmdId": "cmd-1",
            "ok": False,
            "action": "battery_charge_current",
            "error": "pi30_write_refused",
        }
        for _ in range(2):  # each one a restart, so it is tried at once
            await start().check_deadlines()
            assert await report_after_restart(tmp_path) == failed
            clock.now_ms += 60_000
        del stick.on["MCHGC"]
        await start().check_deadlines()
        assert await report_after_restart(tmp_path) == {
            "at": clock.now_ms // 1000,
            **CURRENT_BACK,
        }

    station(tmp_path, scenario)


def test_a_command_that_takes_over_clears_a_failed_end(tmp_path):
    async def scenario(_bench, stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        stick.on["MCHGC"] = lambda _c: "NAK"
        stick.replies["QMCHGCR"] = "010 020"
        clock.now_ms += HOUR
        executor = start()
        await executor.check_deadlines()
        # A late restore of an older hold changes nothing.
        ok, answer = await executor.dispatch_rule("cmd-8", *current_back("cmd-0"))
        assert ok and answer == {"skipped": "superseded"}
        assert (await report_after_restart(tmp_path))["ok"] is False
        until = clock.now_ms + HOUR
        del stick.on["MCHGC"]
        assert (await executor.dispatch_rule("cmd-2", *current(70, until=until)))[0]
        assert await report_after_restart(tmp_path) is None

    station(tmp_path, scenario)


def test_a_check_that_waited_for_a_command_is_no_end(tmp_path):
    async def scenario(_bench, _stick, start, clock):
        executor = start()
        await executor.dispatch_rule("cmd-1", *current(80))
        clock.now_ms += HOUR
        await executor._lock.acquire()
        assert (await executor.check_deadline(CURRENT))["error"] == "bus_busy"
        assert executor._holds.ends_report([INVERTER]) is None

    station(tmp_path, scenario)


def test_an_end_without_a_clock_has_no_time(tmp_path):
    async def scenario(_bench, _stick, start, clock):
        await start().dispatch_rule("cmd-1", *current(80))
        clock.now_ms = None
        await start().check_deadlines()
        assert await report_after_restart(tmp_path) == CURRENT_BACK

    station(tmp_path, scenario)


async def test_a_report_has_no_more_ends_than_the_cloud_takes(tmp_path):
    store = store_at(tmp_path / "holds.db")
    everyone = [f"i{n}" for n in range(30)]
    for inverter_id in everyone:
        store.note_end(inverter_id, CURRENT, CURRENT_BACK)
    assert len(store.ends_report(everyone)["more"]) == 23


async def test_a_damaged_end_costs_only_itself(tmp_path, caplog):
    path = tmp_path / "holds.db"
    store = store_at(path)
    await store.open_holds()
    hold = Hold("cmd-1", NOW, {"maxChargeCurrent": Row(60, (80,))})
    store.note_end(INVERTER, CURRENT, CURRENT_BACK)
    store.note_end("other", CURRENT, CURRENT_BACK)
    await store.save(INVERTER, CURRENT, hold, ())
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE ends SET report = '[1' WHERE inverter_id = ?", (INVERTER,))
    after = store_at(path)
    assert (await after.state(INVERTER, CURRENT))[0] == hold
    assert after.ends_report([INVERTER, "other"]) == CURRENT_BACK
