"""An Anern leaves the setup while an event holds its settings (svitgrid D-3743).

The deadline runs here and nowhere else, so the owner's value must be back
before the inverter goes, or stay due, or be told to the owner.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.svitgrid import pi30_leaving, stick_issues
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.eybond_at import setup as eybond_setup
from custom_components.svitgrid.eybond_at.hub import EybondAtHub
from custom_components.svitgrid.eybond_at.pi30_rules import Hold, Row
from custom_components.svitgrid.pi30_holds import HoldsUnavailable, pi30_hold_store

from .eybond_bench import AnenjiStick, run_bench
from .eybond_pi30_stick import PN, QPIRI_4200, AnernStick
from .test_anern_rules import (
    CURRENT,
    HOUR,
    MODEL,
    NOW,
    Clock,
    current,
    current_back,
    profile,
    volts,
)
from .test_init_harvest_wiring import _make_entry, _stub_store_side_effects  # noqa: F401

pytestmark = pytest.mark.usefixtures("socket_enabled")

CONFIG = {"protocol": "eybond_at", "collector_pn": PN, "model_id": MODEL}


def anern(inverter_id="i", **config):
    brand = {"brand": "Anern", "model": "EVO-6200"}
    return {"inverter_id": inverter_id, "harvest_config": CONFIG | config, **brand}


def in_i(command):
    name, payload = command
    return name, payload | {"inverterId": "i"}


def entry_of(*inverters, entry_id="e1", disabled_by=None):
    return SimpleNamespace(
        entry_id=entry_id,
        data={"inverters": list(inverters)},
        disabled_by=disabled_by,
        state=ConfigEntryState.LOADED,
        setup_lock=asyncio.Lock(),
    )


class RunningClock(Clock):
    """The wall clock goes with the virtual time of the bench."""

    def __init__(self, bench):
        super().__init__()
        self.bench = bench

    def __call__(self):
        return self.now_ms + int(self.bench.now * 1000)


class OnePort(EybondAtHub):
    """There is one port for the sticks, as on a real host."""

    taken_by: EybondAtHub | None = None

    async def start(self):
        if OnePort.taken_by is not None:
            raise OSError("address already in use")
        OnePort.taken_by = self
        await super().start()

    async def stop(self):
        await super().stop()
        if OnePort.taken_by is self:
            OnePort.taken_by = None


class Home:
    """Home Assistant with the part of the setup that Anerns need. `restart`
    and `reload` do what `__init__.py` does."""

    def __init__(self, bench, stick, path):
        self.bench, self.stick, self.path = bench, stick, path
        self.clock = RunningClock(bench)
        self.told: list[tuple] = []
        # The notices that are there, by inverter, command id and key.
        self.notices: set[tuple] = set()
        self.earlier: list[bool] = []
        # The settings whose notice says that the battery is on its BMS.
        self.on_bms: set[str] = set()
        self.is_stopping = False
        self.config = SimpleNamespace(path=lambda name: str(path / name))
        self.entries: list = []
        self.reloads: list[str] = []
        self.config_entries = SimpleNamespace(
            async_entries=lambda _domain: self.entries, async_schedule_reload=self.reloads.append
        )
        self.boxes: dict = {}
        self.data: dict = {}
        self.state: dict | None = None
        self.forget_all()

    def forget_all(self):
        """The memory of a run of Home Assistant."""
        boxes = SimpleNamespace(edge_boxes=self.boxes)
        self.data = {DOMAIN: {"keystore": SimpleNamespace(load=AsyncMock(return_value=boxes))}}

    async def async_add_executor_job(self, job, *args):
        return job(*args)

    def async_create_background_task(self, coro, name=None):
        return asyncio.ensure_future(coro)

    async_create_task = async_create_background_task

    def make_hub(self, config, **_kw):
        self.bench.hub = OnePort(
            config,
            late_until_ms=self.bench.late_until_ms,
            ip_provider=lambda: "10.0.0.2",
            clock=lambda: asyncio.get_running_loop().time(),
        )
        return self.bench.hub

    async def setup(self, entry, *, closed=False):
        self.entries = [*(e for e in self.entries if e.entry_id != entry.entry_id), entry]
        on_board = {i for box in self.boxes.values() for i in box.inverter_ids}
        read = [] if closed else [i for i in entry.data["inverters"] if i["harvest_config"]]
        read = [i for i in read if i["inverter_id"] not in on_board]
        self.state = {}
        async with pi30_leaving.stick_port(self):
            held_only = await pi30_leaving.holds_to_keep(self, entry, read, on_board, closed=closed)
            if not (read or held_only):
                return []
            hub, _ = await eybond_setup.start_eybond_hub(
                hass=self, inverters=read, store=None, cadence=None, held_only=held_only
            )
        pi30_leaving.note_places(self, entry, read)
        served, kept = (
            [
                pi30_leaving.rule_executor(self, hub, i["inverter_id"], i["harvest_config"])
                for i in group
                if "collector_pn" in i["harvest_config"]
            ]
            for group in (read, held_only)
        )
        everyone = list(served)
        self.sticks = pi30_leaving.StickHub(self, entry, hub, reads=bool(read))
        self.sticks.watch(everyone, kept)
        self.state |= {
            "pi30_executors": everyone,
            "pi30_deadline_task": self.sticks.task,
            "hub": hub,
            "eybond_hub": hub if self.sticks.serves else None,
        }
        self.data[DOMAIN][entry.entry_id] = self.state
        if closed:
            await self.sticks.station_deleted()
        return served

    async def unload(self, entry):
        await pi30_leaving.before_unload(self, entry, self.state)
        if self.state.get("hub"):
            await self.sticks.stop()

    async def restart(self, entry, **kw):
        if self.state.get("hub"):
            await self.sticks.stop()
        self.forget_all()
        return await self.setup(entry, **kw)

    async def here(self):
        await self.bench.until(lambda: self.bench.hub.session_for_pn(PN) is not None)

    async def power_cut(self):
        """The stick leaves, and comes when it is called or `dial`s itself."""
        self.stick.lose_power()
        self.stick.connection.hang_up()
        await asyncio.sleep(1)

    def calls(self, since=0.0):
        return [at for at, _ in self.bench.of("announce") if at >= since]

    async def held(self):
        return await pi30_hold_store(self).open_holds()


def at_home(tmp_path, scenario, stick=None, *, events=None):
    """`scenario(home)` with `events` running on inverter "i"."""
    stick = stick or AnernStick()
    out = []

    async def run(bench):
        await bench.hub.stop()
        home = Home(bench, stick, tmp_path)
        out.append(home)

        def told(_hass, inverter_id, cmd_id, key, texts, *, earlier, bms=False):
            home.told.append((inverter_id, key, texts["owners"], texts["events"]))
            home.notices.add((inverter_id, cmd_id, key))
            home.earlier.append(earlier)
            home.on_bms |= {key} if bms else set()

        def back(_hass, inverter_id, cmd_id, keys):
            home.notices -= {(inverter_id, cmd_id, key) for key in keys}

        def bms_noted(_hass, inverter_id, cmd_id, owed, on_bms):
            shown = {key for key in owed if (inverter_id, cmd_id, key) in home.notices}
            home.on_bms = (home.on_bms - shown) | (shown & set(on_bms))

        async def no_reading(**_kw):
            return None

        with (
            patch.object(eybond_setup, "EybondAtHub", home.make_hub),
            patch.object(eybond_setup, "run_eybond_harvest_loop", no_reading),
            patch.object(pi30_leaving, "wall_clock_ms", home.clock),
            patch.object(stick_issues, "async_value_left", told),
            patch.object(stick_issues, "async_values_back", back),
            patch.object(stick_issues, "async_bms_noted", bms_noted),
            patch.object(OnePort, "taken_by", None),
        ):
            (executor,) = await home.setup(entry_of(anern()))
            await home.here()
            for n, event in enumerate([current(80)] if events is None else events):
                name, payload = event
                payload = payload | {"inverterId": "i"}
                assert (await executor.dispatch_rule(f"cmd-{n}", name, payload))[0]
            await scenario(home)

    run_bench([stick], run, expected_collectors=1, expected_pns=(PN,))
    return out[0]


NEIGHBOUR = {
    "inverter_id": "other",
    "harvest_config": {"protocol": "eybond_at", "inverter_serial": "99432604107106"},
}


# ── before it leaves ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "after",
    [
        entry_of(NEIGHBOUR),
        entry_of(anern() | {"harvest_config": None}),
        entry_of(anern() | {"harvest_config": {"protocol": "solarman_v5", "ip": "10.0.0.7"}}),
        entry_of(anern(collector_pn="E50000200000000009")),
        entry_of(anern(), disabled_by="user"),
    ],
    ids=["removed", "relay", "another source", "another stick", "disabled"],
)
def test_the_values_are_back_before_the_inverter_leaves(tmp_path, after):
    async def scenario(home):
        await home.unload(after)
        assert await home.held() == {}

    home = at_home(tmp_path, scenario, events=(current(80), profile()))
    assert sorted(home.stick.setters[-3:]) == ["MCHGC060", "PCP01", "POP01"]
    assert home.told == []


def test_the_values_are_back_before_a_board_has_the_inverter(tmp_path):
    async def scenario(home):
        home.boxes["EC-1"] = SimpleNamespace(inverter_ids=["i"])
        await home.unload(entry_of(anern()))
        home.stick.asked.clear()
        await home.setup(entry_of(anern()))
        await asyncio.sleep(3 * HOUR / 1000)
        assert home.stick.setters == [] and home.told == []

    at_home(tmp_path, scenario)


def test_a_reload_that_keeps_the_inverter_ends_no_event(tmp_path):
    async def scenario(home):
        await home.unload(entry_of(anern(), NEIGHBOUR))
        assert set(await home.held()) == {"i"}

    assert at_home(tmp_path, scenario).stick.setters == ["MCHGC080"]


def test_a_removal_waits_a_minute_at_most(tmp_path):
    async def scenario(home):
        home.stick.answer = lambda _command: None  # connected, and silent
        began = home.bench.now
        await home.unload(entry_of(NEIGHBOUR))
        assert home.bench.now - began <= pi30_leaving.GIVE_BACK_S + 5
        assert set(await home.held()) == {"i"}

    at_home(tmp_path, scenario)


def test_a_disabled_entry_tells_what_it_could_not_give_back(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of(anern(), disabled_by="user"))
        assert set(await home.held()) == {"i"}, "it is due when the entry is enabled again"

    home = at_home(tmp_path, scenario)
    assert home.told == [("i", "maxChargeCurrent", "60 A", "80 A")]


def battery(stick, *, on_bms):
    """With its battery on a BMS, an EVO takes a voltage and does not use it."""
    stick.fields[12] = "4" if on_bms else "2"


def takes_and_ignores(stick, *setters):
    stick.on |= {setter: lambda _command: "ACK" for setter in setters}


VOLTAGES = {"backToGridVoltage", "backToBatteryVoltage"}
GONE = entry_of(anern(), disabled_by="user")


@pytest.mark.parametrize("restarts", [False, True])
def test_a_value_that_the_bms_keeps_out_is_told_as_that(tmp_path, restarts):
    """The app cannot set it then, and neither can the owner (svitgrid D-3743)."""

    async def scenario(home):
        battery(home.stick, on_bms=True)
        takes_and_ignores(home.stick, "PBCV", "PBDV")
        if restarts:
            home.clock.now_ms += 2 * HOUR
            await asyncio.sleep(130)  # the deadline was tried
            await home.power_cut()
            await home.restart(entry_of(anern()))
        await home.unload(GONE)

    home = at_home(tmp_path, scenario, events=[volts(48, 52)])
    assert {key for _i, key, *_ in home.told} == VOLTAGES == home.on_bms


def test_a_bms_does_not_explain_another_setting(tmp_path):
    async def scenario(home):
        battery(home.stick, on_bms=True)
        takes_and_ignores(home.stick, "POP", "PCP")
        await home.unload(GONE)

    home = at_home(tmp_path, scenario, events=[profile()])
    assert home.told and home.on_bms == set()


@pytest.mark.parametrize("case", ["no bms", "bms gone again", "never read"])
def test_every_other_cause_keeps_the_notice_it_had(tmp_path, case):
    async def scenario(home):
        takes_and_ignores(home.stick, "PBCV", "PBDV")
        if case == "bms gone again":
            battery(home.stick, on_bms=True)
            home.clock.now_ms += 2 * HOUR
            await asyncio.sleep(130)
            battery(home.stick, on_bms=False)
        if case == "never read":
            battery(home.stick, on_bms=True)
            await home.power_cut()
        await home.unload(GONE)

    home = at_home(tmp_path, scenario, events=[volts(48, 52)])
    assert {key for _i, key, *_ in home.told} == VOLTAGES
    assert home.on_bms == set()


@pytest.mark.parametrize("comes", [True, False], ids=["bms comes", "bms goes"])
def test_a_notice_that_is_there_follows_the_bms(tmp_path, comes):
    async def scenario(home):
        takes_and_ignores(home.stick, "PBCV", "PBDV")
        battery(home.stick, on_bms=not comes)
        await home.unload(GONE)
        assert home.on_bms == (set() if comes else VOLTAGES)
        battery(home.stick, on_bms=comes)
        await home.setup(entry_of(anern()))
        await home.here()
        await asyncio.sleep(130)
        assert home.on_bms == (VOLTAGES if comes else set())

    home = at_home(tmp_path, scenario, events=[volts(48, 52)])
    assert len(home.told) == len(VOLTAGES), "it changed, and was not told again"


def test_the_note_of_a_bms_goes_with_a_hold_to_a_new_id(tmp_path):
    async def scenario(home):
        takes_and_ignores(home.stick, "PBCV", "PBDV")
        battery(home.stick, on_bms=True)
        home.clock.now_ms += 2 * HOUR
        await asyncio.sleep(130)
        await home.power_cut()
        await home.unload(entry_of(NEIGHBOUR))
        await home.setup(entry_of(anern("i-2")))
        assert set(await home.held()) == {"i-2"}
        await home.unload(entry_of(anern("i-2"), disabled_by="user"))

    home = at_home(tmp_path, scenario, events=[volts(48, 52)])
    assert {(i, key) for i, key, *_ in home.told} == {("i-2", key) for key in VOLTAGES}
    assert home.on_bms == VOLTAGES


# ── after a power cut ──────────────────────────────────────────────────────

STARTING = (
    "000.0 00.0 000.0 00.0 00.0 0000 0000 00.0 00.0 00.0 00.0 00.0 "
    "0 00 000 0 0 0 0 00 0 0 00.0 0 0 00.0 00 00.0"
)


@pytest.mark.parametrize(
    ("query", "reply"), [("QPIRI", STARTING), ("QID", "0" * 14)], ids=["unclear unit", "zero qid"]
)
@pytest.mark.parametrize("due", [False, True], ids=["event goes on", "event is over"])
def test_a_hold_outlives_a_restart_and_an_inverter_that_is_still_starting(
    tmp_path, due, query, reply
):
    """Its answer names no other inverter, so the owner's value is still owed."""

    async def scenario(home):
        await home.power_cut()
        home.forget_all()
        if due:
            home.clock.now_ms += 2 * HOUR
        home.stick.on[query] = lambda _command: reply
        await home.restart(entry_of(anern()))
        home.stick.return_from_power_loss()
        await home.here()
        await asyncio.sleep(130)
        if not due:
            home.clock.now_ms += 2 * HOUR
            await asyncio.sleep(130)
        assert query in home.stick.asked and home.stick.setters == ["MCHGC080"]
        ((_family, hold),) = (await home.held())["i"].items()
        assert (hold.rows["maxChargeCurrent"].prior, hold.reached) == (60, True)
        # Once more, now with the value owed and a restart in between.
        await home.restart(entry_of(anern()))
        await home.here()
        await asyncio.sleep(130)
        assert set(await home.held()) == {"i"}
        del home.stick.on[query]
        await asyncio.sleep(130)
        assert home.stick.setters == ["MCHGC080", "MCHGC060"]
        assert await home.held() == {}

    assert at_home(tmp_path, scenario).told == []


def test_another_evo_still_ends_the_hold_after_a_restart(tmp_path):
    async def scenario(home):
        await home.power_cut()
        home.clock.now_ms += 2 * HOUR
        home.stick.on["QPIRI"] = lambda _command: QPIRI_4200
        await home.restart(entry_of(anern()))
        home.stick.return_from_power_loss()
        await home.here()
        await asyncio.sleep(130)
        assert await home.held() == {}
        assert home.stick.setters == ["MCHGC080"]

    home = at_home(tmp_path, scenario)
    assert home.told == [("i", "maxChargeCurrent", "60 A", "80 A")] and home.earlier == [True]


# ── a stick that was away then ─────────────────────────────────────────────


@pytest.mark.parametrize("restarts", [False, True])
def test_a_removed_inverter_gets_its_value_when_the_stick_is_back(tmp_path, restarts):
    async def scenario(home):
        await home.power_cut()
        after = entry_of(NEIGHBOUR)
        began = home.bench.now
        await home.unload(after)
        assert home.bench.now - began < 1
        if restarts:
            home.forget_all()
        assert await home.setup(after) == []
        kept = home.state["pi30_executors"][-1]
        assert kept.inverter_id == "i"
        await asyncio.sleep(300)
        assert home.stick.setters == ["MCHGC080"]
        home.stick.return_from_power_loss()
        await home.here()
        await asyncio.sleep(130)
        assert home.stick.setters == ["MCHGC080", "MCHGC060"], "at once, not at the deadline"
        assert await home.held() == {}
        # It owes nothing more, so this station lets it go.
        assert kept not in home.state["pi30_executors"]
        assert home.bench.hub._config.expected_pns == ()
        assert home.bench.hub._config.expected_collectors == 1

    assert at_home(tmp_path, scenario).told == []


def test_an_inverter_that_is_added_again_takes_its_hold_over(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of(NEIGHBOUR))
        await home.setup(entry_of(anern("i-2")))
        assert set(await home.held()) == {"i-2"}
        home.stick.return_from_power_loss()
        await home.here()
        await asyncio.sleep(130)
        assert home.stick.setters == ["MCHGC080", "MCHGC060"]

    assert at_home(tmp_path, scenario).told == []


@pytest.mark.parametrize("taken_by", ["board", "relay"])
def test_an_inverter_that_something_else_reads_gets_no_write(tmp_path, caplog, taken_by):
    async def scenario(home):
        await home.power_cut()
        after = entry_of(anern())
        if taken_by == "board":
            home.boxes["EC-1"] = SimpleNamespace(inverter_ids=["i"])
        else:
            after = entry_of(anern() | {"harvest_config": None})
        await home.unload(after)
        await home.setup(after)
        assert await home.held() == {} and home.state == {}
        home.stick.return_from_power_loss()
        home.clock.now_ms += HOUR
        await asyncio.sleep(600)

    home = at_home(tmp_path, scenario)
    assert home.stick.setters == ["MCHGC080"]
    assert home.told == [("i", "maxChargeCurrent", "60 A", "80 A")]
    (line,) = [r.getMessage() for r in caplog.records if "could not give it back" in r.getMessage()]
    assert "60 A" in line and "80 A" in line and "Anern EVO-6200" in line


# ── a stick that a phone may have by now ───────────────────────────────────

LIMIT_S = 600.0


@pytest.mark.parametrize("neighbour", [False, True])
def test_a_removed_inverter_is_called_for_ten_minutes(tmp_path, neighbour):
    """A stick obeys the last call it hears."""

    async def scenario(home):
        await home.power_cut()
        after = entry_of(*([NEIGHBOUR] if neighbour else []))
        left = home.bench.now
        await home.unload(after)
        await home.setup(after)
        await asyncio.sleep(LIMIT_S - 60)
        assert home.calls(home.bench.now - 90), "called until then"
        await asyncio.sleep(120)
        quiet = home.bench.now
        if not neighbour:
            assert max(home.calls()) <= left + LIMIT_S + 1
        assert home.bench.hub._wanted == (("99432604107106",) if neighbour else ())
        await asyncio.sleep(HOUR / 1000 + LIMIT_S)
        if not neighbour:
            assert home.calls(quiet) == []
        assert await home.held() == {}
        assert PN not in home.bench.hub._config.expected_pns or not neighbour
        assert home.stick.setters == ["MCHGC080"]

    home = at_home(tmp_path, scenario)
    assert home.told == [("i", "maxChargeCurrent", "60 A", "80 A")]


def test_a_stick_that_comes_by_itself_after_the_calls_gets_its_value(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of())
        await home.setup(entry_of())
        await asyncio.sleep(LIMIT_S - 60)
        assert home.told == []
        await asyncio.sleep(360)
        assert home.notices == {("i", "cmd-0", "maxChargeCurrent")}, "told when the calls stop"
        home.stick.return_from_power_loss()  # it dials the last one it knew
        await home.here()
        await asyncio.sleep(70)
        assert home.notices == set()
        assert home.stick.setters == ["MCHGC080", "MCHGC060"]
        assert home.state["pi30_deadline_task"].done()

    assert len(at_home(tmp_path, scenario).told) == 1


def test_the_limit_counts_across_restarts(tmp_path):
    async def scenario(home):
        await home.power_cut()
        left = home.bench.now
        await home.unload(entry_of())
        await home.setup(entry_of())
        for _ in range(5):
            await asyncio.sleep(170)
            await home.restart(entry_of())
        assert max(home.calls()) <= left + LIMIT_S + 1
        assert home.calls(left + LIMIT_S - 100)
        assert set(await home.held()) == {"i"} and len(home.told) == 1
        await asyncio.sleep(HOUR / 1000 + LIMIT_S)
        await home.restart(entry_of())
        assert await home.held() == {} and home.state == {}

    assert len(at_home(tmp_path, scenario).told) == 1


def test_a_start_after_the_limit_calls_nobody(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of())
        await asyncio.sleep(HOUR / 1000 + LIMIT_S)
        began = home.bench.now
        await home.restart(entry_of())
        await asyncio.sleep(120)
        assert home.calls(began) == [] and home.state == {}

    assert len(at_home(tmp_path, scenario).told) == 1


# ── the station is deleted in the app ──────────────────────────────────────


@pytest.mark.parametrize("restarts", [False, True])
def test_a_deleted_station_gives_back_at_once_and_stops(tmp_path, restarts):
    """The phone reads the stick from now on: it cannot wait for the event."""

    async def scenario(home):
        entry, began = entry_of(anern()), home.bench.now
        if restarts:
            await home.restart(entry, closed=True)
        else:
            await home.sticks.station_deleted()
        assert home.state["eybond_hub"] is None, "no form or loop may use it"
        await home.bench.until(lambda: OnePort.taken_by is None, limit_s=90)
        assert restarts or home.bench.now - began < 15
        assert home.stick.setters == ["MCHGC080", "MCHGC060"] and await home.held() == {}
        assert home.sticks.task.done()
        stopped = home.bench.now
        await asyncio.sleep(2 * HOUR / 1000)
        assert home.calls(stopped + 0.1) == []
        assert await home.restart(entry, closed=True) == []
        assert home.state == {}, "nothing is owed, so nothing runs"

    assert at_home(tmp_path, scenario).told == []


@pytest.mark.parametrize("neighbour", [False, True])
def test_a_deleted_station_that_owes_nothing_stops_at_once(tmp_path, neighbour):
    async def scenario(home):
        entry = entry_of(anern(), *([NEIGHBOUR] if neighbour else []))
        (executor,) = home.state["pi30_executors"]
        await executor.dispatch_rule("c", *in_i(current_back("cmd-0")))
        assert await home.held() == {}
        await home.restart(entry)
        await home.here()
        began = home.bench.now
        await home.sticks.station_deleted()
        assert OnePort.taken_by is None and home.bench.now - began < 1
        assert home.stick.connection is None
        stopped = home.bench.now
        await asyncio.sleep(600)
        assert home.calls(stopped + 0.1) == []

    at_home(tmp_path, scenario)


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("returns", [False, True])
def test_a_deleted_station_calls_a_stick_that_is_away_for_ten_minutes(tmp_path, restarts, returns):
    async def scenario(home):
        await home.power_cut()
        began = home.bench.now
        await home.sticks.station_deleted()
        if restarts:
            await asyncio.sleep(120)
            await home.restart(entry_of(anern()), closed=True)
        await asyncio.sleep(180)
        if returns:
            home.stick.powerless = False  # it hears the next call
            await home.here()
            await asyncio.sleep(130)
            assert home.stick.setters == ["MCHGC080", "MCHGC060"]
            assert OnePort.taken_by is None
        await asyncio.sleep(HOUR / 1000 + 2 * LIMIT_S)
        assert max(home.calls()) <= began + LIMIT_S + 65
        assert await home.held() == {} and OnePort.taken_by is None

    told = at_home(tmp_path, scenario).told
    assert told == ([] if returns else [("i", "maxChargeCurrent", "60 A", "80 A")])


@pytest.mark.parametrize("readable_after_s", [None, 200])
def test_an_unreadable_file_does_not_keep_the_stick_of_a_deleted_station(
    tmp_path, readable_after_s
):
    """Whether a value is owed cannot be told, but the phone wants the stick."""

    async def scenario(home):
        store, broken = pi30_hold_store(home), True
        real = store.open_holds

        async def open_holds():
            if broken:
                raise HoldsUnavailable("pi30_holds.db")
            return await real()

        with patch.object(store, "open_holds", open_holds):
            await home.sticks.station_deleted()
            await asyncio.sleep(readable_after_s or LIMIT_S - 30)
            assert OnePort.taken_by is not None, "the file may be readable again"
            broken = readable_after_s is None
            await asyncio.sleep(130)
            assert OnePort.taken_by is None and home.stick.connection is None
            assert home.sticks.task.done() and home.state["eybond_hub"] is None
        stopped = home.bench.now
        await asyncio.sleep(600)
        assert home.calls(stopped + 0.1) == []
        if readable_after_s:
            assert await home.held() == {}

    at_home(tmp_path, scenario)


def test_a_deleted_station_lets_the_other_sticks_go_before_it_gives_back(tmp_path):
    other = AnenjiStick(address="10.0.0.7", serial=NEIGHBOUR["harvest_config"]["inverter_serial"])

    async def scenario(home):
        home.bench.sticks.append(other)
        other.bench = home.bench
        await home.restart(entry_of(anern(), NEIGHBOUR))
        await home.here()
        await home.bench.until(lambda: home.bench.hub.session_for(other.serial) is not None)
        await home.power_cut()
        await home.sticks.station_deleted()
        assert other.connection is None
        assert home.bench.hub._config.expected_serials == ()
        home.stick.return_from_power_loss()
        await home.here()
        await asyncio.sleep(130)
        assert home.stick.setters == ["MCHGC080", "MCHGC060"]

    at_home(tmp_path, scenario)


def test_a_rule_at_work_when_the_station_is_deleted_is_undone(tmp_path):
    async def scenario(home):
        (executor,) = home.state["pi30_executors"]
        await executor.dispatch_rule("c", *in_i(current_back("cmd-0")))
        home.stick.asked.clear()
        rule = asyncio.ensure_future(executor.dispatch_rule("cmd-9", *in_i(current(90))))
        await asyncio.sleep(0.1)
        assert await home.held() == {} and not rule.done()
        await home.sticks.station_deleted()
        assert (await rule)[0]
        await asyncio.sleep(130)
        assert home.stick.setters[-2:] == ["MCHGC090", "MCHGC060"]
        assert await home.held() == {} and OnePort.taken_by is None

    at_home(tmp_path, scenario)


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("same_stick", [True, False])
def test_a_new_pairing_takes_over_from_a_deleted_station(tmp_path, same_stick, restarts):
    async def scenario(home):
        await home.power_cut()
        old = home.sticks
        await old.station_deleted()
        assert OnePort.taken_by is not None, "it still waits for the stick"
        new = entry_of(anern("i-2") if same_stick else NEIGHBOUR, entry_id="e2")
        await home.setup(new)
        assert OnePort.taken_by is home.bench.hub and old.task.done()
        assert set(await home.held()) == {"i-2" if same_stick else "i"}
        if restarts:
            # Home Assistant starts the old entry too.
            mine = home.sticks, home.state
            await home.setup(entry_of(anern()), closed=True)
            assert home.state == {} and home.reloads == []
            home.sticks, home.state = mine
        home.stick.return_from_power_loss()
        await home.here()
        home.clock.now_ms += HOUR
        await asyncio.sleep(130)
        assert home.stick.setters == ["MCHGC080", "MCHGC060"]
        assert await home.held() == {} and home.notices == set()

    at_home(tmp_path, scenario)


def test_a_pairing_still_looks_for_the_stick_that_was_let_go(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of())
        await home.setup(entry_of())
        await asyncio.sleep(LIMIT_S + 60)
        home.stick.powerless = False
        with home.bench.hub.search(pi30=True):
            await home.here()
            found = home.bench.now
            await asyncio.sleep(30)
            assert home.calls(found) == [], "a call would make it redial"

    at_home(tmp_path, scenario)


def test_no_stick_is_called_while_the_clock_is_not_set(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of())
        began = home.bench.now
        with patch.object(pi30_leaving, "wall_clock_ms", lambda: None):
            await home.restart(entry_of())
            await asyncio.sleep(300)
        assert home.calls(began + 1) == []
        assert set(await home.held()) == {"i"}

    at_home(tmp_path, scenario)


# ── the integration is removed ─────────────────────────────────────────────


def test_a_removed_integration_gives_back_first(tmp_path):
    async def scenario(home):
        entry = entry_of(anern())
        await home.unload(entry)  # Home Assistant does not say that it is a removal
        home.entries = []
        began = home.bench.now
        await pi30_leaving.after_removal(home, entry)
        assert home.bench.now - began < pi30_leaving.GIVE_BACK_S
        assert await home.held() == {}
        assert home.bench.hub._server is None

    home = at_home(tmp_path, scenario, events=(current(80), profile()))
    assert sorted(home.stick.setters[-3:]) == ["MCHGC060", "PCP01", "POP01"]
    assert home.told == []


def test_a_removed_integration_tells_what_it_could_not_give_back(tmp_path):
    async def scenario(home):
        entry = entry_of(anern())
        home.stick.lose_power()
        await home.unload(entry)
        home.entries = []
        began = home.bench.now
        await pi30_leaving.after_removal(home, entry)
        assert home.bench.now - began <= pi30_leaving.GIVE_BACK_S + 5
        assert set(home.told) == {
            ("i", "maxChargeCurrent", "60 A", "80 A"),
            ("i", "outputPriority", "SUb", "SbU"),
            ("i", "chargerPriority", "SNU", "OSO"),
        }
        # The record stays: a new pairing of the same stick gives it back.
        home.stick.return_from_power_loss()
        await home.setup(entry_of(anern("i-9"), entry_id="e2"))
        await home.here()
        home.clock.now_ms += HOUR
        await asyncio.sleep(130)
        assert await home.held() == {}

    home = at_home(tmp_path, scenario, events=(current(80), profile()))
    assert "MCHGC060" in home.stick.setters


@pytest.mark.parametrize("same_stick", [True, False])
def test_a_new_pairing_right_after_a_deletion_gets_the_port(tmp_path, same_stick):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of(anern()))
        home.entries = []
        removal = asyncio.ensure_future(pi30_leaving.after_removal(home, entry_of(anern())))
        await asyncio.sleep(10)
        assert OnePort.taken_by is not None
        began = home.bench.now
        new = anern("i-2") if same_stick else NEIGHBOUR
        served = await home.setup(entry_of(new, entry_id="e2"))
        assert home.bench.now - began < 2
        await removal
        assert OnePort.taken_by is home.bench.hub, "the removal leaves the new hub alone"
        home.stick.return_from_power_loss()
        await home.here()
        if same_stick:
            assert (await served[0].read_snapshot())["protocol"] == "pi30"
            home.clock.now_ms += HOUR
        await asyncio.sleep(130)
        assert home.stick.setters == ["MCHGC080", "MCHGC060"]
        assert await home.held() == {} and home.notices == set()

    at_home(tmp_path, scenario)


def test_a_restore_of_the_cloud_clears_the_notice(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of(anern(), disabled_by="user"))
        assert home.notices == {("i", "cmd-0", "maxChargeCurrent")}
        home.forget_all()
        (executor,) = await home.setup(entry_of(anern()))
        home.stick.return_from_power_loss()
        await home.here()
        await executor.dispatch_rule("c", *in_i(current_back("another")))
        assert home.notices, "it was no news about this hold"
        ok, answer = await executor.dispatch_rule("c", *in_i(current_back("cmd-0")))
        assert ok, answer
        assert home.notices == set()

    at_home(tmp_path, scenario)


@pytest.mark.parametrize("by", ["deadline", "rule"])
def test_a_hold_that_another_inverter_ends_is_told(tmp_path, by):
    stick = AnernStick()
    stick.replies["QID"] = "11111111111111"

    async def scenario(home):
        home.stick.replies["QID"] = "22222222222222"
        if by == "rule":
            (executor,) = home.state["pi30_executors"]
            await executor.dispatch_rule("cmd-9", *in_i(current(90)))
        else:
            home.clock.now_ms += HOUR
            await asyncio.sleep(130)
        assert home.told == [("i", "maxChargeCurrent", "60 A", "80 A")]

    at_home(tmp_path, scenario, stick)


def test_the_next_event_leaves_the_notice_of_the_earlier_inverter(tmp_path):
    stick = AnernStick()
    stick.replies["QID"] = "11111111111111"

    async def scenario(home):
        home.stick.replies["QID"] = "22222222222222"
        (executor,) = home.state["pi30_executors"]
        home.stick.connection.hang_up()
        home.stick.dial()
        await home.here()
        for n in (1, 2):
            assert (await executor.dispatch_rule(f"new-{n}", *in_i(current(70 + 10 * n))))[0]
        ok, answer = await executor.dispatch_rule("c", *in_i(current_back("new-2", expected=90)))
        assert ok, answer
        assert await home.held() == {} and home.earlier == [True]
        assert home.notices, "nobody gave the value of the earlier one back"

    at_home(tmp_path, scenario, stick)


def test_an_event_that_takes_the_hold_over_clears_the_notice(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of(anern(), disabled_by="user"))
        home.forget_all()
        (executor,) = await home.setup(entry_of(anern()))
        home.stick.return_from_power_loss()
        await home.here()
        assert home.notices
        assert (await executor.dispatch_rule("cmd-9", *in_i(current(90))))[0]
        assert home.notices == set(), "its value comes back with this event"
        hold = (await home.held())["i"][CURRENT]
        assert (hold.cmd_id, hold.rows["maxChargeCurrent"].prior) == ("cmd-9", 60)

    at_home(tmp_path, scenario)


def test_a_value_that_is_not_back_keeps_its_notice(tmp_path):
    async def scenario(home):
        await home.power_cut()
        after = entry_of(anern(), disabled_by="user")
        await home.unload(after)
        assert {key for *_, key in home.notices} == {"backToGridVoltage", "backToBatteryVoltage"}
        # The cut-off that the owner chose leaves no room for the 46 V.
        home.stick.fields[9] = "47.0"
        home.forget_all()
        await home.setup(entry_of(anern()))
        home.stick.return_from_power_loss()
        await home.here()
        home.clock.now_ms += HOUR
        await asyncio.sleep(130)
        assert await home.held() == {}
        assert {key for *_, key in home.notices} == {"backToGridVoltage"}

    at_home(tmp_path, scenario, events=[volts(48.0, 55.0)])


def test_an_error_in_the_letting_go_ends_no_deadline(tmp_path, caplog):
    async def scenario(home):
        with patch.object(pi30_leaving, "let_go", AsyncMock(side_effect=RuntimeError("a bug"))):
            await asyncio.sleep(70)
            home.clock.now_ms += HOUR
            await asyncio.sleep(70)
        assert home.stick.setters == ["MCHGC080", "MCHGC060"]

    at_home(tmp_path, scenario)
    assert "a bug" in caplog.text


def test_a_clock_that_is_set_late_still_calls_for_a_removed_inverter(tmp_path):
    async def scenario(home):
        await home.power_cut()
        with patch.object(pi30_leaving, "wall_clock_ms", lambda: None):
            await home.unload(entry_of())
            await home.setup(entry_of())
            await asyncio.sleep(130)
        began = home.bench.now
        await asyncio.sleep(130)
        assert home.calls(began)

    at_home(tmp_path, scenario)


def test_the_holds_of_a_removed_entry_go_to_another_one(tmp_path):
    async def scenario(home):
        gone, other = entry_of(anern()), entry_of(NEIGHBOUR, entry_id="e2")
        await home.unload(gone)
        home.entries = [other]
        await pi30_leaving.after_removal(home, gone)
        assert home.reloads == ["e2"] and home.told == []
        await home.setup(other)
        # So that a removal of this entry finds them too.
        assert pi30_hold_store(home).place("i")["entryId"] == "e2"
        await home.here()
        home.clock.now_ms += HOUR
        await asyncio.sleep(130)
        assert await home.held() == {}

    at_home(tmp_path, scenario)


LIST = "010 020 030 040 050 060"


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", ["stays", "leaves", "board", "deleted", "removed", "other entry"])
def test_a_refused_list_goes_only_with_its_inverter(tmp_path, how, restart):
    """With no event: nothing else is on record of this inverter."""

    async def scenario(home):
        entry = entry_of(anern())
        await pi30_hold_store(home).keep_refused_list("i", LIST)
        await home.unload(entry)
        if restart:
            home.forget_all()
        if how == "removed":
            home.entries = []
            await pi30_leaving.after_removal(home, entry)
        elif how == "other entry":
            other = entry_of(NEIGHBOUR, entry_id="e2")
            home.entries = [entry, other]
            await pi30_leaving.holds_to_keep(home, other, [NEIGHBOUR], set())
        else:
            if how == "board":
                home.boxes["EC-1"] = SimpleNamespace(inverter_ids=["i"])
            after = entry_of(NEIGHBOUR) if how == "leaves" else entry
            await home.setup(after, closed=how == "deleted")
            await home.unload(after)
        home.forget_all()
        kept = await pi30_hold_store(home).refused_list("i")
        assert kept == (LIST if how in ("stays", "other entry") else None)

    at_home(tmp_path, scenario, events=())


def test_an_entry_leaves_the_holds_of_a_living_one_alone(tmp_path):
    async def scenario(home):
        await home.unload(entry_of(anern()))
        other = entry_of(NEIGHBOUR, entry_id="e2")
        home.entries = [entry_of(anern()), other]
        assert await pi30_leaving.holds_to_keep(home, other, [NEIGHBOUR], set()) == []
        assert set(await home.held()) == {"i"}

    at_home(tmp_path, scenario)


def test_a_lone_stick_without_a_number_keeps_its_way(tmp_path):
    """It is known by being the only one: another stick would hide it."""

    async def scenario(home):
        await home.unload(entry_of(anern()))
        lone = {"inverter_id": "lone", "harvest_config": {"protocol": "eybond_at"}}
        assert await pi30_leaving.holds_to_keep(home, entry_of(lone), [lone], set()) == []

    assert len(at_home(tmp_path, scenario).told) == 1


# ── in Home Assistant ──────────────────────────────────────────────────────


@pytest.fixture
def quiet(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    names = "run_command_loop run_mqtt_wake_loop run_sender_loop register_panel"
    root = "custom_components.svitgrid."
    patches = [
        *(patch(root + name, new_callable=AsyncMock) for name in names.split()),
        patch(root + "eybond_at.setup.run_eybond_harvest_loop", new_callable=AsyncMock),
        patch(root + "register_views"),
        patch(root + "remove_panel"),
        patch(root + "SvitgridApiClient"),
        # A changed entry asks for one, and it could run after the test.
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock()),
    ]
    for p in patches:
        p.start()
    yield
    for p in patches:
        p.stop()


@pytest.fixture
def order():
    """What the hub and the rule executors were told, in order."""
    from custom_components.svitgrid.executors.pi30_rule_executor import Pi30RuleExecutor

    calls: list[str] = []

    async def note(name):
        calls.append(name)

    with (
        patch.object(EybondAtHub, "start", lambda _s: note("start")),
        patch.object(EybondAtHub, "stop", lambda _s: note("stop")),
        patch.object(Pi30RuleExecutor, "give_back", lambda _s: note("give back")),
        patch.object(pi30_leaving, "GIVE_BACK_S", 0.05),
    ):
        yield calls


async def with_a_hold(hass, *, until=NOW * 2):
    hold = Hold("cmd-1", until, {"maxChargeCurrent": Row(60, (80,))})
    await pi30_hold_store(hass).save("i", CURRENT, hold, ())


def real_entry(hass) -> MockConfigEntry:
    entry = _make_entry(None)
    entry.add_to_hass(hass)
    inverters = [entry.data["inverters"][0], {**anern(), "entity_map": {}}]
    hass.config_entries.async_update_entry(entry, data={**entry.data, "inverters": inverters})
    return entry


async def test_an_unload_gives_back_while_the_hub_runs(
    hass, enable_custom_integrations, quiet, order
):
    from custom_components.svitgrid import async_setup_entry, async_unload_entry

    entry = real_entry(hass)
    await with_a_hold(hass)
    assert await async_setup_entry(hass, entry)
    left = entry.data["inverters"][:1]
    hass.config_entries.async_update_entry(entry, data={**entry.data, "inverters": left})
    await async_unload_entry(hass, entry)
    assert order == ["start", "give back", "stop"]


async def test_a_removed_entry_calls_its_stick_and_raises_a_repair(
    hass, enable_custom_integrations, quiet, order, caplog
):
    from custom_components.svitgrid import (
        async_remove_entry,
        async_setup_entry,
        async_unload_entry,
    )

    entry = real_entry(hass)
    await with_a_hold(hass)
    assert await async_setup_entry(hass, entry)
    await async_unload_entry(hass, entry)
    order.clear()
    await async_remove_entry(hass, entry)
    assert order == ["start", "stop"], "the stick never came"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "value_left_i_cmd-1_maxChargeCurrent")
    assert issue.translation_placeholders == {
        "inverter": "Anern EVO-6200",
        "program": "02",
        "owners": "60 A",
        "events": "80 A",
    }
    assert issue.is_persistent
    assert "Svitgrid was removed" in caplog.text
    stick_issues.async_values_back(hass, "i", "cmd-1", ["maxChargeCurrent"])
    assert not ir.async_get(hass).issues


async def test_a_setup_ends_the_hub_of_a_removal_first(
    hass, enable_custom_integrations, quiet, order
):
    first = real_entry(hass)
    assert await hass.config_entries.async_setup(first.entry_id)
    await with_a_hold(hass)
    order.clear()
    with patch.object(pi30_leaving, "GIVE_BACK_S", 5):
        removal = hass.async_create_task(hass.config_entries.async_remove(first.entry_id))
        for _ in range(200):
            if "start" in order:
                break
            await asyncio.sleep(0.01)
        second = _make_entry(None)
        second.add_to_hass(hass)
        hass.config_entries.async_update_entry(
            second, data={**second.data, "inverters": [{**anern("i-2"), "entity_map": {}}]}
        )
        assert await hass.config_entries.async_setup(second.entry_id)
        await removal
    assert order[-3:] == ["start", "stop", "start"]
    assert set(await pi30_hold_store(hass).open_holds()) == {"i-2"}
    await hass.config_entries.async_unload(second.entry_id)


async def test_an_ignored_notice_does_not_hide_the_next_one(hass):
    texts = {"inverter": "x", "program": "02", "owners": "60 A", "events": "80 A"}
    where = ("i", "cmd-1", "maxChargeCurrent")
    issues = ir.async_get(hass)
    stick_issues.async_value_left(hass, *where, texts, earlier=False)
    ir.async_ignore_issue(hass, DOMAIN, "value_left_i_cmd-1_maxChargeCurrent", True)
    stick_issues.async_value_left(hass, "i", "cmd-2", where[2], texts, earlier=True)
    new = issues.async_get_issue(DOMAIN, "value_left_i_cmd-2_maxChargeCurrent")
    assert (new.dismissed_version, new.translation_key) == (None, "value_left_earlier")
    stick_issues.async_values_back(hass, *where[:2], [where[2]])
    assert list(issues.issues.values()) == [new]


async def test_a_removal_reads_a_place_that_has_only_the_note(hass, quiet, caplog):
    """The setup that took the hold over failed before it noted the place."""
    store = pi30_hold_store(hass)
    await with_a_hold(hass)
    store.set_place("i", {"entryId": "old", "harvestConfig": CONFIG})
    store.note_bms("i", CURRENT, "cmd-1", ["maxChargeCurrent"])
    await store.move("i", "i-2")
    assert store.bms_keys("i-2", CURRENT, "cmd-1") == ["maxChargeCurrent"]
    await pi30_leaving.after_removal(hass, real_entry(hass))
    assert "could not be given back" not in caplog.text


@pytest.mark.parametrize("ignored", [False, True])
async def test_a_notice_changes_only_with_the_bms(hass, ignored):
    keys = ["backToGridVoltage", "backToBatteryVoltage"]
    texts = {"inverter": "x", "program": "12", "owners": "46 V", "events": "48 V"}
    stick_issues.async_value_left(hass, "i", "cmd-1", keys[0], texts, earlier=False)
    issues = ir.async_get(hass)
    if ignored:
        ir.async_ignore_issue(hass, DOMAIN, f"value_left_i_cmd-1_{keys[0]}", True)
    (before,) = issues.issues.values()
    seen = []
    for on_bms in ([], keys, keys, []):
        stick_issues.async_bms_noted(hass, "i", "cmd-1", keys, on_bms)
        (issue,) = issues.issues.values()  # none for the setting that had none
        assert issue.issue_id == before.issue_id
        assert issue.dismissed_version == before.dismissed_version
        assert issue.translation_placeholders == texts and issue.is_persistent
        seen.append(issue)
    assert [i.translation_key for i in seen] == [
        "value_left",
        "value_left_bms",
        "value_left_bms",
        "value_left",
    ]
    assert seen[0] is before and seen[2] is seen[1], "nothing changed, so nothing was made"


async def test_the_notice_of_an_earlier_inverter_ignores_the_bms(hass):
    key = "backToGridVoltage"
    texts = {"inverter": "x", "program": "12", "owners": "46 V", "events": "48 V"}
    stick_issues.async_value_left(hass, "i", "cmd-1", key, texts, earlier=True)
    stick_issues.async_bms_noted(hass, "i", "cmd-1", [key], [key])
    (issue,) = ir.async_get(hass).issues.values()
    assert issue.translation_key == "value_left_earlier"


@pytest.mark.parametrize(
    ("earlier", "bms", "text"),
    [
        (False, False, "value_left"),
        (False, True, "value_left_bms"),
        # The BMS is on the inverter that answers now, not on the earlier one.
        (True, True, "value_left_earlier"),
    ],
)
async def test_the_notice_of_each_cause(hass, earlier, bms, text):
    texts = {"inverter": "x", "program": "12", "owners": "46 V", "events": "48 V"}
    where = ("i", "cmd-1", "backToGridVoltage")
    stick_issues.async_value_left(hass, *where, texts, earlier=earlier, bms=bms)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "value_left_i_cmd-1_backToGridVoltage")
    assert issue.translation_key == text
    stick_issues.async_values_back(hass, *where[:2], [where[2]])
    assert not ir.async_get(hass).issues


# ── the port of the sticks ─────────────────────────────────────────────────


async def a_hub_that_waits(home):
    """The removal of the only entry, with its stick away."""
    await home.power_cut()
    await home.unload(entry_of(anern()))
    home.entries = []
    removal = asyncio.ensure_future(pi30_leaving.after_removal(home, entry_of(anern())))
    await asyncio.sleep(10)
    assert OnePort.taken_by is not None
    return removal


def test_a_setup_does_not_wait_for_a_hub_that_hangs(tmp_path, caplog):
    async def scenario(home):
        removal = await a_hub_that_waits(home)
        old = OnePort.taken_by
        with patch.object(old, "stop", lambda: asyncio.sleep(HOUR)):
            began = home.bench.now
            with pytest.raises(OSError):  # the setup of the integration logs it
                await home.setup(entry_of(NEIGHBOUR, entry_id="e2"))
            assert home.bench.now - began == pytest.approx(pi30_leaving.END_REMOVAL_S, abs=1)
            await old.__class__.stop(old)
            began = home.bench.now
            await home.setup(entry_of(NEIGHBOUR, entry_id="e2"))
            assert home.bench.now - began < 1, "it is not waited for again"
            removal.cancel()
            await asyncio.gather(removal, return_exceptions=True)

    at_home(tmp_path, scenario)
    assert "did not stop in 10 seconds" in caplog.text


def test_a_removal_leaves_the_port_to_a_setup_that_runs(tmp_path):
    async def scenario(home):
        await home.power_cut()
        await home.unload(entry_of(anern()))
        async with pi30_leaving.stick_port(home):
            removal = asyncio.ensure_future(pi30_leaving.after_removal(home, entry_of(anern())))
            await asyncio.sleep(5)
            assert OnePort.taken_by is None, "it waits for its turn"
            other = entry_of(NEIGHBOUR, entry_id="e2")
            other.state = ConfigEntryState.SETUP_IN_PROGRESS
            home.entries = [other]
        await removal
        assert OnePort.taken_by is None and home.reloads == ["e2"]
        assert set(await home.held()) == {"i"} and home.told == []

    at_home(tmp_path, scenario)


def test_a_search_frees_the_port_for_itself(tmp_path):
    async def scenario(home):
        removal = await a_hub_that_waits(home)

        async def look(_seconds):
            assert OnePort.taken_by is home.bench.hub
            await asyncio.sleep(1)

        await eybond_setup.discover_collectors(
            home, port=pi30_leaving.stick_port(home), sleep=look, settle_s=1, limit_s=5
        )
        await removal
        assert OnePort.taken_by is None

    at_home(tmp_path, scenario)


async def test_the_pairing_form_hands_the_port_to_its_search(hass):
    from custom_components.svitgrid import config_flow

    flow = config_flow.SvitgridConfigFlow()
    flow.hass = hass
    search = AsyncMock(return_value=[])
    with (
        patch.object(pi30_leaving, "stick_port", lambda _hass: "the port"),
        patch.object(config_flow, "default_local_ip", lambda: "10.0.0.2"),
        patch.object(config_flow, "discover_collectors", search),
    ):
        await flow._eybond_search()
    assert search.await_args.kwargs["port"] == "the port"


def test_nobody_waits_for_the_port_without_a_hold(tmp_path):
    async def scenario(home):
        home.clock.now_ms += HOUR
        await asyncio.sleep(130)
        assert await home.held() == {}
        home.data[pi30_leaving._PORT] = lock = asyncio.Lock()
        async with lock, pi30_leaving.stick_port(home):
            pass

    at_home(tmp_path, scenario)


async def test_a_station_that_the_cloud_closed_starts_the_hub_for_a_hold(
    hass, enable_custom_integrations, quiet, order
):
    from custom_components.svitgrid import async_setup_entry, async_unload_entry
    from custom_components.svitgrid.reading_store import ReadingStore

    entry = real_entry(hass)
    closed = {"state": "deprovisioned", "reason": "gone", "since": None}
    with patch.object(ReadingStore, "get_lifecycle", AsyncMock(return_value=closed)):
        assert await async_setup_entry(hass, entry)
        await async_unload_entry(hass, entry)
        assert order == []
        await with_a_hold(hass)
        assert await async_setup_entry(hass, entry)
        state = hass.data[DOMAIN][entry.entry_id]
        assert [e.inverter_id for e in state["pi30_executors"]] == ["i"]
        assert state["executors_by_inverter"] == {}, "it takes no command"
        assert state["readings_tasks"] == {} and not state["pi30_deadline_task"].done()
        await async_unload_entry(hass, entry)
    assert order == ["start", "stop"]


async def test_a_station_without_an_anern_gets_no_file(
    hass, enable_custom_integrations, quiet, tmp_path
):
    from custom_components.svitgrid import (
        async_remove_entry,
        async_setup_entry,
        async_unload_entry,
    )

    entry = _make_entry(None)
    entry.add_to_hass(hass)
    assert await async_setup_entry(hass, entry)
    await async_unload_entry(hass, entry)
    await async_remove_entry(hass, entry)
    assert not list(tmp_path.rglob("pi30_holds*"))


# ── what the cloud learns about the ends ───────────────────────────────────


def ends(home):
    return pi30_hold_store(home).ends_report(["i"])


def test_the_ends_of_an_inverter_that_left_are_forgotten(tmp_path):
    async def scenario(home):
        home.clock.now_ms += HOUR
        await asyncio.sleep(130)
        assert ends(home)["ok"] is True
        await home.restart(entry_of(anern()))
        await asyncio.sleep(1)
        assert ends(home)["cmdId"] == "cmd-0", "a restart keeps it"
        # Another station is set up beside it: that is no reason to forget.
        await home.sticks.stop()
        await pi30_leaving.holds_to_keep(home, entry_of(NEIGHBOUR, entry_id="e2"), [], set())
        assert ends(home) is not None
        await home.setup(entry_of(NEIGHBOUR))
        assert ends(home) is None
        home.forget_all()
        await home.held()
        assert ends(home) is None

    at_home(tmp_path, scenario)


async def test_the_batches_of_a_cloud_station_carry_the_ends_of_its_anerns(
    hass, enable_custom_integrations, quiet, order
):
    from custom_components.svitgrid import async_setup_entry, async_unload_entry

    entry = real_entry(hass)
    assert await async_setup_entry(hass, entry)
    client = hass.data[DOMAIN][entry.entry_id]["api_client"]
    assert client.hold_ends() is None
    end = {"cmdId": "c", "ok": True, "action": "battery_charge_current"}
    store = pi30_hold_store(hass)
    store.note_end("another", CURRENT, end | {"cmdId": "x"})
    store.note_end("i", CURRENT, end)
    assert client.hold_ends() == end
    await async_unload_entry(hass, entry)


async def test_a_station_without_an_anern_reports_no_ends(
    hass, enable_custom_integrations, quiet, order
):
    from custom_components.svitgrid import async_setup_entry, async_unload_entry

    entry = _make_entry(None)
    entry.add_to_hass(hass)
    with patch("custom_components.svitgrid.SvitgridApiClient") as client:
        client.return_value.hold_ends = None
        assert await async_setup_entry(hass, entry)
        assert client.return_value.hold_ends is None
        await async_unload_entry(hass, entry)
