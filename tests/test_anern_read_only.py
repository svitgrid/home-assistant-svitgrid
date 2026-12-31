"""A model of `readOnlyModels` takes no write, on any way in (svitgrid D-3743).

No reply of a real EVO-2000, EVO-3200 or EVO-7200 is known. The ranges of the
first two are not published, and some of the third are assumed. The lock does
not depend on the lists of known models: a model that is added there stays
closed. Their settings are read, for the owner to see.

A model of `NOT_OPEN_YET` would be closed in the same way. None is.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from custom_components.svitgrid import settings_read_plan
from custom_components.svitgrid.executors.edge_box import EdgeBoxExecutor
from custom_components.svitgrid.executors.locked import LockedExecutor
from custom_components.svitgrid.executors.pi30_rule_executor import Pi30RuleExecutor
from custom_components.svitgrid.executors.pi30_stick_executor import SnapshotFailed
from custom_components.svitgrid.eybond_at import pi30_settings as anern
from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming
from custom_components.svitgrid.eybond_at.pi30_reader import PI30_MODELS
from custom_components.svitgrid.eybond_at.pi30_rules import RULE_COMMANDS, Hold, Row
from custom_components.svitgrid.eybond_at.setup import STICK_PN_MODELS
from custom_components.svitgrid.harvest.brand_commands import (
    brand_kind,
    is_smg_priority_inverter,
    island_writes,
)
from custom_components.svitgrid.harvest.event_scheduler_loop import _dispatch_all
from custom_components.svitgrid.island_lan import _native_anern_writes

from .eybond_bench import run_bench
from .eybond_pi30_stick import PN, QPIRI_4200, SPI_PN, AnernStick, SpiStick
from .test_anern_rule_vectors import INVERTER, store_at
from .test_anern_rules import HOUR, NOW, OURS, current, from_the_cloud, profile, volts
from .test_executors import test_edge_box as board
from .test_eybond_at_pi30_settings import QFLAG, QPIRI_6200, with_fields

pytestmark = pytest.mark.usefixtures("socket_enabled")

CATALOGUE = json.loads(anern.CATALOGUE_PATH.read_text())
OPEN = ["anern_evo_4200", "anern_evo_6200", "anern_evo_8200", "anern_evo_10200"]
ROUTES = [("pi30_serial", "pi30"), ("eybond_at", "eybond_at"), (None, "eybond_at")]
# The first two are of the data sheet. Nobody published a reply.
READ_ONLY = {
    "anern_evo_2000": "230.0 6.9 230.0 50.0 6.9 2000 1600 12.0 12.5 11.5 14.0 13.5 2 030 060 0 1 1 1 01 0 0 "
    "13.5 0 1 12.5 10 11.0",
    "anern_evo_3200": "230.0 13.0 230.0 50.0 13.0 3200 3000 24.0 25.0 23.0 28.0 27.0 2 030 060 0 1 1 1 01 0 0 "
    "27.0 0 1 25.0 10 22.0",
    "anern_evo_7200": with_fields(QPIRI_6200, {2: "31.3", 5: "31.3", 6: "7200", 7: "7200"}),
}
SPI = "anern_spi"
# Only an ED board reads this one, through its cable. The ratings are those that
# its data sheet gives: the first is what an EVO-4200 prints.
CABLE_ONLY = {
    "anern_fgi_du4200": QPIRI_4200,
    "anern_fgi_du4200_12v": with_fields(QPIRI_4200, {6: "2300", 7: "2300", 8: "12.0"}),
}
LOCKED = READ_ONLY | CABLE_ONLY
each_model = pytest.mark.parametrize("model", LOCKED)
RATED = {
    "anern_evo_8200": with_fields(QPIRI_6200, {2: "35.6", 5: "35.6", 6: "8200", 7: "8200"}),
    "anern_evo_10200": with_fields(QPIRI_6200, {2: "44.3", 5: "44.3", 6: "0200", 7: "0200"}),
}
RULES = {
    "set_battery_charge_current": current(80)[1],
    "set_grid_charge_current": {
        "inverterId": INVERTER,
        "setting": "maxAcChargeCurrent",
        "currentA": 10,
        "revertAtMs": NOW + HOUR,
    },
    "set_pi30_thresholds": volts(47, 55)[1],
    "apply_priority_profile": profile()[1],
    "restore_battery_charge_current": {
        "inverterId": INVERTER,
        "setting": "maxChargeCurrent",
        "batteryChargeCurrentA": 60,
        "expectedBatteryChargeCurrentA": 80,
        "cmdId": "cmd-1",
    },
    "restore_grid_charge_current": {
        "inverterId": INVERTER,
        "setting": "maxAcChargeCurrent",
        "currentA": 30,
        "expectedCurrentA": 10,
        "cmdId": "cmd-1",
    },
    "restore_pi30_thresholds": {
        "inverterId": INVERTER,
        "backToGridVoltage": 46,
        "backToBatteryVoltage": 54,
        "expectedBackToGridVoltage": 47,
        "expectedBackToBatteryVoltage": 55,
        "cmdId": "cmd-1",
    },
    "restore_priority_profile": {
        "inverterId": INVERTER,
        "profile": "battery_first",
        "prev": {"protocol": "pi30_vmii", "outputPriority": 1, "chargerPriority": 1},
        "cmdId": "cmd-1",
    },
}


@pytest.fixture(params=["not on the list of models", "on it"])
def listed(request, monkeypatch):
    """As when a later change adds the model for reading."""
    if request.param == "on it":
        monkeypatch.setattr(anern, "ANERN_MODELS", anern.ANERN_MODELS | set(LOCKED))


def on_a_stick(scenario, tmp_path, *, model, qpiri=None):
    """`scenario(executor, holds)`. Returns what the inverter was asked."""
    stick = AnernStick(qpiri=qpiri or LOCKED[model])

    async def run(bench):
        await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
        stick.asked.clear()
        holds = store_at(tmp_path / "holds.db")
        executor = Pi30RuleExecutor(
            hub=bench.hub,
            pn=PN,
            model_id=model,
            inverter_id=INVERTER,
            holds=holds,
            now_ms=lambda: NOW,
        )
        await scenario(executor, holds)

    run_bench([stick], run, **OURS)
    return stick.asked


def test_the_catalogue_names_them():
    assert set(LOCKED) == anern.READ_ONLY_MODELS
    assert set(CABLE_ONLY) == anern.CABLE_ONLY_MODELS


def with_models_waiting(*models) -> dict:
    """`pi30_settings`, with `models` in the catalogue and not open yet."""
    source = Path(anern.__file__).read_text()
    closed, times = re.subn(
        r"^(NOT_OPEN_YET\b[^=]*) = .*$",
        rf"\1 = frozenset({set(models)})",
        source,
        flags=re.MULTILINE,
    )
    assert times == 1
    module = types.ModuleType("custom_components.svitgrid.eybond_at.pi30_settings_closed")
    module.__file__ = anern.__file__
    sys.modules[module.__name__] = module  # the dataclasses look for it there
    try:
        exec(compile(closed, anern.__file__, "exec"), module.__dict__)  # noqa: S102
    finally:
        del sys.modules[module.__name__]
    return module.__dict__


def test_no_other_model_is_closed():
    assert set() == anern.NOT_OPEN_YET
    assert {*LOCKED, SPI} == anern.CLOSED_MODELS
    assert set(anern.ANERN_MODELS) == set(OPEN)
    assert {*OPEN, *LOCKED, SPI} == anern.STICK_ONLY_MODELS
    # The other places take the same objects, not a list of their own.
    assert settings_read_plan.ANERN_MODELS is anern.ANERN_MODELS


def test_one_list_closes_the_next_model():
    closed = with_models_waiting("anern_evo_10200")
    assert closed["CLOSED_MODELS"] == {*LOCKED, SPI, "anern_evo_10200"}
    assert closed["ANERN_MODELS"] == set(OPEN) - {"anern_evo_10200"}
    assert closed["READABLE_MODELS"] == {*OPEN, *READ_ONLY} - {"anern_evo_10200"}


@pytest.mark.parametrize("model", READ_ONLY)
def test_its_settings_are_read_from_its_own_stick(model):
    config = {"protocol": "eybond_at", "collector_pn": PN, "model_id": model}
    assert settings_read_plan.settings_snapshot_kind_for(model) == "pi30"
    plan = settings_read_plan.settings_read_plan_for(model, config, True)
    assert plan is not None and plan.kind == "pi30"


@pytest.mark.parametrize("behind", READ_ONLY)
@pytest.mark.parametrize("model", [*READ_ONLY, "anern_evo_4200", "anern_evo_6200"])
def test_the_copy_of_the_settings_is_of_the_chosen_model(tmp_path, model, behind):
    got = []

    async def scenario(executor, _holds):
        try:
            got.append((await executor.read_snapshot())["qpiri"])
        except SnapshotFailed as err:
            got.append(str(err))

    asked = on_a_stick(scenario, tmp_path, model=model, qpiri=READ_ONLY[behind])
    same = model == behind
    assert got == [READ_ONLY[model] if same else f"the ratings are not those of {model}"]
    assert asked and all(command.startswith("Q") for command in asked)


@pytest.mark.parametrize("model", CABLE_ONLY)
def test_no_stick_of_ours_reads_an_fgi_du4200(tmp_path, model):
    """The add-on knows the model for its board, and has no way of its own to it."""
    config = {"protocol": "eybond_at", "collector_pn": PN, "model_id": model}
    assert settings_read_plan.settings_read_plan_for(model, config, True) is None
    assert model not in PI30_MODELS
    assert model not in STICK_PN_MODELS
    assert model not in anern.READABLE_MODELS | settings_read_plan.CLOUD_STICK_MODELS

    async def scenario(executor, _holds):
        with pytest.raises(SnapshotFailed, match="not those of"):
            await executor.read_snapshot()

    on_a_stick(scenario, tmp_path, model=model)


@each_model
def test_the_planner_refuses_every_key(listed, model):
    unit = anern.UnitView.of(LOCKED[model], QFLAG, CollectorFraming.BINARY)
    for program in CATALOGUE["programs"]:
        key = program["key"]
        assert anern.plan_write(model, key, 1, unit) == anern.Refused("pi30_locked")
        assert anern.refusal_of(model, key, 1, unit) == "pi30_locked"
    assert anern.plan_write(model, "somethingElse", 1, unit) == anern.Refused("pi30_locked")


@each_model
def test_the_owner_changes_nothing_through_a_stick(listed, tmp_path, model):
    async def scenario(executor, _holds):
        for key in ("buzzer", "outputPriority", "bulkVoltage", "somethingElse"):
            payload = {"inverterId": INVERTER, "setting": key, "value": 0}
            result = await executor.dispatch("set_inverter_setting", payload)
            assert (result["ok"], result["key"], result["error"]) == (False, key, "pi30_locked")

    assert on_a_stick(scenario, tmp_path, model=model) == []


def test_every_rule_command_is_here():
    assert set(RULES) == RULE_COMMANDS


@each_model
@pytest.mark.parametrize("command", sorted(RULES))
def test_no_rule_reaches_a_stick(listed, tmp_path, command, model):
    async def scenario(executor, holds):
        ok, answer = await executor.dispatch_rule("cmd-2", command, RULES[command])
        assert (ok, answer) == (False, {"error": "pi30_locked"})
        assert await holds.open_holds() == {}

    assert on_a_stick(scenario, tmp_path, model=model) == []


@each_model
def test_a_deadline_writes_nothing_and_keeps_the_owners_value(listed, tmp_path, model):
    """Only a changed model can leave such a record."""

    async def scenario(executor, holds):
        before = Hold("cmd-1", NOW - HOUR, {"maxChargeCurrent": Row(60, (80,))})
        await holds.save(INVERTER, "max_charge_current", before, ())
        parts = await executor.check_deadline("max_charge_current")
        assert parts == {"ok": False, "error": "pi30_locked"}
        await executor.give_back()
        hold, _ended = await holds.state(INVERTER, "max_charge_current")
        assert hold.rows == before.rows

    assert on_a_stick(scenario, tmp_path, model=model) == []


@pytest.mark.parametrize("model", ["anern_evo_8200", "anern_evo_10200", "edecoa_em_624a", ""])
def test_an_inverter_that_is_not_the_chosen_model_gets_no_write(tmp_path, model):
    async def scenario(executor, _holds):
        result = await executor.write("buzzer", 0)
        assert result["error"] == "pi30_identity_changed"
        ok, answer = await executor.dispatch_rule("cmd-2", *current(80))
        assert (ok, answer) == (False, {"error": "pi30_identity_changed"})

    qpiri = READ_ONLY["anern_evo_7200"]
    asked = on_a_stick(scenario, tmp_path, model=model, qpiri=qpiri)
    assert asked == ["QMN", "QPIRI"] * 2


@pytest.mark.parametrize("model", ["anern_evo_2000", "anern_evo_3200"])
def test_a_small_model_with_a_neighbours_ratings_gets_no_write(tmp_path, model):
    """A wrong choice at setup opens nothing, even for an EVO that is written."""

    async def scenario(executor, _holds):
        assert (await executor.write("buzzer", 0))["error"] == "pi30_locked"
        assert await executor.dispatch_rule("c", *current(80)) == (False, {"error": "pi30_locked"})

    assert on_a_stick(scenario, tmp_path, model=model, qpiri=QPIRI_4200) == []


# ── behind an ED board, and with another executor ─────────────────────────


def on_a_board(model, queue=None, route=ROUTES[0]):
    inverter = {"modelId": model, "transport": route[0], "protocolId": route[1]}
    return EdgeBoxExecutor(queue, "EC-1", "i", inverter=inverter)


@each_model
@pytest.mark.parametrize("name", ["set_inverter_setting", "set_battery_charge", *sorted(RULES)])
@pytest.mark.parametrize("signing", [board.SIGNING, None], ids=["signed", "unsigned"])
@pytest.mark.parametrize("route", ROUTES)
async def test_a_board_is_sent_nothing(name, signing, route, model):
    queue = AsyncMock()
    queue.async_wait.return_value = {"state": "success", "result": {}}
    executor, answer = on_a_board(model, queue, route), None
    try:
        await executor.dispatch(name, {"inverterId": "i"}, signing=signing)
    except Exception as err:  # noqa: BLE001
        answer = err
    queue.async_enqueue.assert_not_awaited()
    assert (type(answer), str(answer)) == (RuntimeError, "pi30_locked")
    assert executor.manual_only is False


@pytest.mark.parametrize(
    "make",
    [*(lambda m=m: on_a_board(m, AsyncMock()) for m in LOCKED), LockedExecutor],
    ids=[*LOCKED, "here"],
)
async def test_an_event_and_the_cloud_are_told_why(make):
    failure, results = await _dispatch_all(make(), [profile()], board.SIGNING)
    assert (failure.reason, results) == ("pi30_locked", [])
    ack = await from_the_cloud(make(), "apply_priority_profile")
    assert ack["success"] is False and "pi30_locked" in ack["reason"]


async def test_the_executor_of_a_locked_model_refuses_everything():
    executor = LockedExecutor()
    for command in ("set_inverter_setting", "set_battery_charge", "set_work_mode"):
        with pytest.raises(RuntimeError, match="^pi30_locked$"):
            await executor.dispatch(command, {})
    assert not executor.writes.busy


@pytest.mark.parametrize("model", [*LOCKED, *OPEN])
def test_the_app_is_offered_no_rule_for_an_inverter_of_home_assistant(model):
    config = {"protocol": "eybond_at", "collector_pn": PN, "model_id": model}
    assert _native_anern_writes({"harvest_config": config}) == {"writableActions": [], "modes": []}


@pytest.mark.parametrize("model", [*LOCKED, *OPEN])
@pytest.mark.parametrize("route", ROUTES)
def test_the_app_is_offered_no_rule_for_an_inverter_of_a_board(model, route):
    inverter = {"modelId": model, "transport": route[0], "protocolId": route[1]}
    assert (brand_kind(inverter), is_smg_priority_inverter(inverter)) == ("none", False)
    writes = island_writes(inverter)
    # What is left switches the board's sockets.
    assert writes == {
        "writableActions": ["smart_device", "smart_device_except"],
        "modes": ["lower_consumption", "consume_from_sun"],
    }


@each_model
async def test_a_board_still_answers_a_read(model):
    queue = AsyncMock()
    queue.async_wait.return_value = {"state": "success", "result": {}}
    result = await asyncio.wait_for(on_a_board(model, queue).dispatch("poll_now", {}), 5)
    assert result == {"commandId": queue.async_enqueue.return_value}


# ── the models that are open ──────────────────────────────────────────────


@pytest.mark.parametrize("model", OPEN)
@pytest.mark.parametrize("route", ROUTES)
async def test_a_board_is_sent_the_owners_setting_and_no_event(model, route):
    queue = AsyncMock()
    queue.async_wait.return_value = {"state": "success", "result": {"ok": True}}
    executor = on_a_board(model, queue, route)
    assert executor.manual_only is True
    payload = {"inverterId": "i", "setting": "buzzer", "value": 0}
    await executor.dispatch("set_inverter_setting", payload, signing=board.SIGNING)
    queue.async_enqueue.assert_awaited_once()
    failure, results = await _dispatch_all(executor, [profile()], board.SIGNING)
    assert (failure.reason, results) == ("unsupported_field", [])
    queue.async_enqueue.assert_awaited_once()


@pytest.mark.parametrize("model", ["anern_evo_8200", "anern_evo_10200"])
def test_a_larger_model_takes_a_setting_and_a_rule_on_its_stick(tmp_path, model):
    async def scenario(executor, holds):
        assert (await executor.write("buzzer", 0))["ok"]
        ok, _answer = await executor.dispatch_rule("cmd-2", *current(80))
        assert ok
        assert set((await holds.open_holds())[INVERTER]) == {"max_charge_current"}

    on_a_stick(scenario, tmp_path, model=model, qpiri=RATED[model])


# ── the SPI ───────────────────────────────────────────────────────────────
#
# It speaks neither PI30 nor Modbus, and nobody has recorded a write to one.


def test_an_spi_has_no_settings_to_read():
    assert settings_read_plan.settings_snapshot_kind_for(SPI) is None
    config = {"protocol": "eybond_at", "collector_pn": PN, "model_id": SPI}
    for eybond in (True, False):
        assert settings_read_plan.settings_read_plan_for(SPI, config, eybond) is None
    assert SPI not in anern.READABLE_MODELS


def test_the_planner_knows_no_setting_of_an_spi():
    unit = anern.UnitView.of(QPIRI_6200, QFLAG, CollectorFraming.BINARY)
    for key in ("buzzer", "outputPriority", "bulkVoltage"):
        assert isinstance(anern.plan_write(SPI, key, 1, unit), anern.Refused)


@pytest.mark.parametrize("route", ROUTES)
def test_the_app_is_offered_no_rule_for_an_spi(route):
    config = {"protocol": "eybond_at", "collector_pn": PN, "model_id": SPI}
    nothing = {"writableActions": [], "modes": []}
    assert _native_anern_writes({"harvest_config": config}) == nothing
    inverter = {"modelId": SPI, "transport": route[0], "protocolId": route[1]}
    assert (brand_kind(inverter), is_smg_priority_inverter(inverter)) == ("none", False)
    assert island_writes(inverter)["modes"] == ["lower_consumption", "consume_from_sun"]


@pytest.mark.parametrize("name", ["set_inverter_setting", "set_battery_charge", *sorted(RULES)])
async def test_nothing_is_sent_to_an_spi_behind_a_board(name):
    queue = AsyncMock()
    with pytest.raises(RuntimeError, match="^pi30_locked$"):
        await on_a_board(SPI, queue).dispatch(name, {"inverterId": "i"}, signing=board.SIGNING)
    queue.async_enqueue.assert_not_awaited()


@pytest.mark.parametrize("model", [SPI, "anern_evo_6200"])
def test_what_writes_to_an_evo_writes_nothing_to_an_spi_behind_its_stick(tmp_path, model):
    """Also when a wrong choice at setup says that it is an EVO."""
    stick = SpiStick()

    async def run(bench):
        await bench.until(lambda: bench.hub.spi_session_for_pn(SPI_PN) is not None)
        stick.asked.clear()
        executor = Pi30RuleExecutor(
            hub=bench.hub,
            pn=SPI_PN,
            model_id=model,
            inverter_id=INVERTER,
            holds=store_at(tmp_path / "holds.db"),
            now_ms=lambda: NOW,
        )
        assert not (await executor.write("buzzer", 0))["ok"]
        ok, _answer = await executor.dispatch_rule("cmd-2", *current(80))
        assert not ok
        with pytest.raises(SnapshotFailed):
            await executor.read_snapshot()

    run_bench([stick], run, expected_collectors=1, expected_pns=(SPI_PN,))
    assert set(stick.asked) <= {"heartbeat"}
