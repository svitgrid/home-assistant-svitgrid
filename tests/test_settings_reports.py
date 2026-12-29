"""An Anern's settings reach the cloud soon after a command changed one (D-3743)."""

from __future__ import annotations

import asyncio
import functools
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.svitgrid import settings_sync
from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.executors.pi30_rule_executor import Pi30RuleExecutor
from custom_components.svitgrid.settings_reports import SettingsReports
from custom_components.svitgrid.settings_sync import settings_sync_loop
from custom_components.svitgrid.signing import generate_keypair

from .eybond_bench import run_bench
from .eybond_pi30_stick import PN, AnernStick
from .test_anern_rule_vectors import INVERTER, store_at
from .test_anern_rules import HOUR, MODEL, OURS, Clock, current, current_back, profile

pytestmark = pytest.mark.usefixtures("socket_enabled")

CONFIG = {"protocol": "eybond_at", "collector_pn": PN, "model_id": MODEL}


def test_passive_checks_are_scoped_and_tolerate_a_late_sweep():
    clock = [1000]
    reports = SettingsReports(now_ms=lambda: clock[0])
    reports.note_write("one", "set_work_mode")
    clock[0] = 11000
    reports.note_write("one", "restore_work_mode")
    reports.note_write("two", "set_battery_charge_current")
    assert not reports.check_due("one", [[164, 61000]])
    assert not reports.check_due("two", [[164, 71000]])
    assert reports.check_due("one", [[164, 71000]])
    assert reports.check_due("one", [[164, 101000]])
    assert not reports.check_due("one", [[164, 101001]])
    reports.uploaded("one", 101001)
    assert not reports.check_due("one", [[164, 71000]])
    assert reports.check_due("one", [[164, 611000]])
    reports.uploaded("one", 611000)
    assert not reports.check_due("one", [[164, 611001]])


class Api:
    def __init__(self, ok=True):
        self.ok, self.bodies = ok, []

    async def sync_pi30_settings(self, *, body, **_kw):
        self.bodies.append(body)
        return self.ok


def station(tmp_path, scenario, *, ok=True, ingest=True, cloud=True):
    """The real loop, executor and stick. The first regular report has gone."""
    stick = AnernStick()

    async def run(bench):
        await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
        reports, clock, api = SettingsReports(), Clock(), Api(ok)
        executor = Pi30RuleExecutor(
            hub=bench.hub,
            pn=PN,
            model_id=MODEL,
            inverter_id=INVERTER,
            holds=store_at(tmp_path / "holds.db"),
            now_ms=clock,
            on_changed=functools.partial(reports.ask, INVERTER),
        )
        inverter = {"inverter_id": INVERTER, "model_id": MODEL, "harvest_config": CONFIG}
        data = {"api_key": "k", "cloud_ingest_enabled": ingest, "inverters": [inverter]}
        entry = SimpleNamespace(entry_id="e", data=data, options={})
        state = {"executors_by_inverter": {INVERTER: executor}, "eybond_hub": bench.hub}
        hass = SimpleNamespace(is_stopping=False, data={DOMAIN: {"e": state}})
        snapshots: dict = {}
        loop = asyncio.create_task(
            settings_sync_loop(
                hass,
                entry,
                api_client=api,
                snapshots=snapshots,
                reports=reports,
                cloud_upload=cloud,
            )
        )
        try:
            await bench.until(lambda: INVERTER in snapshots)
            await asyncio.sleep(0.05)
            await scenario(
                SimpleNamespace(bench=bench, stick=stick, executor=executor, clock=clock, api=api)
            )
            assert not loop.done()
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    run_bench([stick], run, **OURS)


def amps(api):
    """The charge current of each report. The bench has a clock of its own."""
    return [int(body["qpiri"].split()[14]) for body in api.bodies]


async def quiet():
    """Longer than a report takes, shorter than the regular one."""
    await asyncio.sleep(60)


def test_a_set_and_a_restore_are_reported(tmp_path):
    async def scenario(s):
        assert len(s.api.bodies) == 1
        assert (await s.executor.run_rule("c1", *current(80)))["ok"]
        assert len(s.api.bodies) == 1, "the command does not wait for its report"
        await s.bench.until(lambda: len(s.api.bodies) == 2)
        assert (await s.executor.run_rule("c2", *current_back("c1")))["ok"]
        await s.bench.until(lambda: len(s.api.bodies) == 3)
        assert amps(s.api) == [60, 80, 60]

    station(tmp_path, scenario)


def test_several_commands_in_a_row_give_one_report(tmp_path):
    async def scenario(s):
        assert (await s.executor.run_rule("c1", *profile()))["ok"]
        await asyncio.sleep(4)  # long enough for a report, if one came at once
        assert (await s.executor.run_rule("c2", *current(80)))["ok"]
        await quiet()
        assert len(s.api.bodies) == 2
        assert s.api.bodies[1] == await s.executor.read_snapshot()

    station(tmp_path, scenario)


def test_a_write_by_the_owner_is_reported(tmp_path):
    async def scenario(s):
        assert (await s.executor.write("maxChargeCurrent", 80))["ok"]
        await s.bench.until(lambda: len(s.api.bodies) == 2)

    station(tmp_path, scenario)


def test_a_value_that_goes_back_by_itself_is_reported(tmp_path):
    async def scenario(s):
        assert (await s.executor.run_rule("c1", *current(80)))["ok"]
        await s.bench.until(lambda: len(s.api.bodies) == 2)
        s.clock.now_ms += 2 * HOUR
        await s.executor.check_deadlines()
        await s.bench.until(lambda: len(s.api.bodies) == 3)
        assert amps(s.api) == [60, 80, 60]

    station(tmp_path, scenario)


def test_a_command_that_changes_nothing_asks_for_no_report(tmp_path):
    async def scenario(s):
        s.stick.asked.clear()
        assert (await s.executor.write("maxChargeCurrent", 60))["skipped"] == "already_held"
        asked = list(s.stick.asked)
        await quiet()
        assert [a for a in s.stick.asked[len(asked) :] if a != "heartbeat"] == []

    station(tmp_path, scenario)


@pytest.mark.parametrize("off", [{"ingest": False}, {"cloud": False}])
def test_a_home_only_station_sends_nothing(tmp_path, off):
    async def scenario(s):
        assert (await s.executor.write("maxChargeCurrent", 80))["ok"]
        await quiet()
        assert s.api.bodies == []

    station(tmp_path, scenario, **off)


def test_a_failed_report_is_left_to_the_regular_one(tmp_path):
    async def scenario(s):
        assert (await s.executor.write("maxChargeCurrent", 80))["ok"]
        await quiet()
        assert len(s.api.bodies) == 2
        await asyncio.sleep(300)
        assert len(s.api.bodies) == 3

    station(tmp_path, scenario, ok=False)


def test_a_report_makes_way_for_a_command_and_comes_after_it(tmp_path):
    async def scenario(s):
        assert (await s.executor.write("maxChargeCurrent", 80))["ok"]
        s.stick.asked.clear()
        await s.bench.until(lambda: "QMN" in s.stick.asked)  # the report reads now
        assert (await s.executor.write("maxChargeCurrent", 80))["skipped"] == "already_held"
        assert len(s.api.bodies) == 1
        await s.bench.until(lambda: len(s.api.bodies) == 2)

    station(tmp_path, scenario)


async def test_the_regular_report_keeps_its_time(monkeypatch):
    """A report in between neither moves the regular one nor reads the others."""
    ticks, regular, reports = [], asyncio.Event(), SettingsReports(quiet_s=0)

    async def tick(_hass, _api, _key, inverters, _cache, **_kw):
        if inverters:
            ticks.append([i["inverter_id"] for i in inverters])

    async def sleep(_seconds):
        await regular.wait()
        regular.clear()

    monkeypatch.setattr(settings_sync, "settings_sync_tick", tick)
    entry = SimpleNamespace(
        entry_id="e", data={"api_key": "k", "inverters": [{"inverter_id": i} for i in "ab"]}
    )
    hass = SimpleNamespace(is_stopping=False, data={})
    loop = asyncio.create_task(
        settings_sync_loop(hass, entry, api_client=Api(), sleep_fn=sleep, reports=reports)
    )

    async def wait_for(count):
        for _ in range(200):
            if len(ticks) >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(ticks)

    await wait_for(1)
    reports.ask("b")
    await wait_for(2)
    reports.ask("gone")
    await asyncio.sleep(0.05)
    regular.set()
    await wait_for(3)
    assert ticks == [["a", "b"], ["b"], ["a", "b"]]
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)


@pytest.mark.parametrize("cmd", ["read_inverter_settings", "scan_registers", "register_dump"])
def test_an_operator_probe_during_a_hold_reads_nothing(tmp_path, cmd):
    """The probe is for SMG II alone (svitgrid D-4285)."""

    async def scenario(s):
        assert (await s.executor.run_rule("c1", *current(80)))["ok"]
        await s.bench.until(lambda: len(s.api.bodies) == 2)
        s.stick.asked.clear()
        api = AsyncMock()
        await process_command(
            command={
                "commandId": "p",
                "command": cmd,
                "payload": {"inverterId": INVERTER, "startRegister": 1, "count": 5},
            },
            api_client=api,
            api_key="k",
            trusted_public_keys_hex={},
            our_private_key=generate_keypair()[0],
            our_signing_key_id="x",
            executor_version="1",
            keystore=None,
            executors_by_inverter={INVERTER: s.executor},
        )
        assert "unsupported_inverter" in str(api.ack_command.await_args)
        assert s.stick.asked == []
        s.clock.now_ms += 2 * HOUR
        await s.executor.check_deadlines()
        assert int(s.stick.fields[14]) == 60

    station(tmp_path, scenario)
