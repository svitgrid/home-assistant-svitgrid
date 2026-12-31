"""`poll_now` for an inverter behind a SmartESS Wi-Fi stick (svitgrid D-3743).

The refresh wakes the stick's own read loop, so one stick never has two
readers. The add-on answers "success" only when a read started.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.svitgrid import command_poller
from custom_components.svitgrid.button import SvitgridReadNowButton
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.eybond_at.harvest import run_eybond_harvest_loop
from custom_components.svitgrid.eybond_at.read_now import (
    BUS_BUSY,
    STICK_OFFLINE,
    StickReadNow,
    WritesUnderWay,
)
from custom_components.svitgrid.eybond_at.session import TransactionFailed

from .test_eybond_at_harvest import (
    SERIAL,
    FakeCadence,
    FakeHass,
    FakeHub,
    FakeSession,
    FakeStore,
    make_reading,
)
from .test_read_now import _hass_with, _process_poll_now, _send_poll_now


class Reader:
    """Counts the reads, and how many run at the same time."""

    def __init__(self):
        self.calls = self.now = self.most = 0
        self.hold: asyncio.Event | None = None
        self.error: Exception | None = None

    async def read(self):
        self.calls += 1
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            if self.hold is not None:
                await self.hold.wait()
            await asyncio.sleep(0)
            if self.error is not None:
                raise self.error
            return make_reading()
        finally:
            self.now -= 1


class Bench:
    def __init__(self, *, pn=None, here=True):
        self.reader, self.store, self.hass = Reader(), FakeStore(), FakeHass()
        self.hub = FakeHub({SERIAL: FakeSession()} if here else {})
        self.hub.session_for_pn = self.hub.session_for
        self.trigger = StickReadNow()
        self.trigger.recent_s = 0
        self.trigger.is_here = lambda: self.hub.session_for(SERIAL) is not None
        self.trigger.writes = self.writes = WritesUnderWay()
        self.app = _hass_with({"inv1": self.trigger})
        self._route = {"collector_pn": SERIAL} if pn else {"inverter_serial": SERIAL}

    async def __aenter__(self):
        self._task = asyncio.ensure_future(
            run_eybond_harvest_loop(
                hass=self.hass,
                hub=self.hub,
                **self._route,
                reader_factory=lambda _session: self.reader,
                store=self.store,
                # The regular read comes every 5 minutes: never in these tests.
                cadence=FakeCadence(interval_s=300),
                inverter_id="inv1",
                read_now=self.trigger,
            )
        )
        await settle()
        return self

    async def __aexit__(self, *_exc):
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def refresh(self):
        client = await _send_poll_now(self.app, {"inverterId": "inv1"})
        return client.ack_command.await_args.kwargs["body"]


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.parametrize("pn", [None, "E50000200000000001"], ids=["registers", "pi30"])
async def test_a_refresh_sends_one_reading_and_says_so(pn):
    async with Bench(pn=pn) as b:
        assert len(b.store.appended) == 1  # the regular one
        body = await b.refresh()
        await settle()
        assert body["success"] is True
        assert len(b.store.appended) == 2


async def test_refreshes_during_a_read_share_it():
    async with Bench() as b:
        b.reader.hold = asyncio.Event()
        first = await b.refresh()
        others = [await b.refresh() for _ in range(3)]
        assert [first["success"], *(o["success"] for o in others)] == [True] * 4
        b.reader.hold.set()
        await settle()
        assert (b.reader.calls, b.reader.most) == (2, 1)


async def test_a_refresh_right_after_a_reading_sends_no_other():
    async with Bench() as b:
        b.trigger.recent_s = 10
        assert (await b.refresh())["success"] is True
        await settle()
        assert b.reader.calls == 1


async def test_a_write_since_the_last_reading_makes_it_old():
    async with Bench() as b:
        b.trigger.recent_s = 10
        with b.writes.running():
            pass
        assert (await b.refresh())["success"] is True
        await settle()
        assert b.reader.calls == 2


async def test_a_failed_read_is_not_a_recent_reading():
    async with Bench() as b:
        b.trigger.recent_s = 10
        with b.writes.running():
            pass
        b.reader.error = TransactionFailed("silent")
        # The read started, so this is a success; the reading does not come.
        assert (await b.refresh())["success"] is True
        await settle()
        b.reader.error = None
        await b.refresh()
        await settle()
        assert b.reader.calls == 3
        assert len(b.store.appended) == 2


async def test_a_read_from_before_a_write_does_not_answer_the_refresh():
    async with Bench() as b:
        b.reader.hold = asyncio.Event()
        await b.refresh()  # its read runs
        with b.writes.running():
            pass
        asked = asyncio.ensure_future(b.refresh())
        await settle()
        assert not asked.done()
        b.reader.hold.set()
        assert (await asyncio.wait_for(asked, 2))["success"] is True
        await settle()
        assert (b.reader.calls, b.reader.most) == (3, 1)


async def test_a_read_during_a_write_does_not_answer_the_refresh_either():
    async with Bench() as b:
        b.reader.hold = asyncio.Event()
        await b.refresh()
        with b.writes.running():
            asked = asyncio.ensure_future(b.refresh())
            b.reader.hold.set()
            await settle()
            assert b.reader.calls == 2, "the write still runs"
            assert not asked.done()
        assert (await asyncio.wait_for(asked, 2))["success"] is True
        await settle()
        assert b.reader.calls == 3


async def test_no_extra_read_while_a_write_runs():
    async with Bench() as b:
        with b.writes.running():
            asked = asyncio.ensure_future(b.refresh())
            await settle()
            assert b.reader.calls == 1
            assert not asked.done(), "nothing is promised before the read starts"
        assert (await asked)["success"] is True
        await settle()
        assert b.reader.calls == 2


async def test_the_read_of_a_refresh_starts_before_the_next_command():
    async with Bench() as b:
        b.reader.hold = asyncio.Event()
        api = SimpleNamespace(ack_command=AsyncMock())
        await _process_poll_now(b.app, api, {"inverterId": "inv1"})
        assert b.reader.calls == 2, "a write that comes next must not make it fail"
        b.reader.hold.set()


async def test_refreshes_that_wait_do_not_hold_up_the_next_command(monkeypatch):
    """The commands run one after another, and a signed one may come next."""
    assert StickReadNow().start_limit_s > command_poller._REFRESH_HOLDS_S * 5
    monkeypatch.setattr(command_poller, "_REFRESH_HOLDS_S", 0.02)
    async with Bench() as b:
        others = {f"inv{n}": StickReadNow() for n in (2, 3)}
        for other in others.values():
            other.is_here = lambda: True
        app = _hass_with({"inv1": b.trigger} | others)
        api = SimpleNamespace(ack_command=AsyncMock())
        with b.writes.running(), others["inv2"].writes.running(), others["inv3"].writes.running():
            async with asyncio.timeout(1):
                for inverter_id in ("inv1", "inv2", "inv3"):
                    await _process_poll_now(app, api, {"inverterId": inverter_id})
            assert api.ack_command.await_count == 0, "no read has started"
        await settle()
        assert api.ack_command.await_count == 1  # inv1; no loop reads the others
        for other in others.values():
            other.begin_tick()
        await asyncio.gather(*command_poller._BESIDE_THE_LOOP)
        answers = [c.kwargs["body"]["success"] for c in api.ack_command.await_args_list]
        assert answers == [True, True, True]


@pytest.mark.parametrize("unloaded", ["entry-1", "entry-2"])
async def test_an_unloaded_entry_answers_no_refresh(monkeypatch, unloaded):
    """After a switch to home-only nothing may reach the cloud (svitgrid R-40)."""
    monkeypatch.setattr(command_poller, "_REFRESH_HOLDS_S", 0.02)
    async with Bench() as b:
        api = SimpleNamespace(
            ack_command=AsyncMock(),
            get_trusted_keys=AsyncMock(return_value=[]),
            poll_commands=AsyncMock(return_value={"commands": []}),
        )
        loop = asyncio.ensure_future(
            command_poller.run_loop(
                hass=SimpleNamespace(is_stopping=False, data={}),
                api_client=api,
                keystore=None,
                entry_data={"api_key": "k"},
                entry=SimpleNamespace(entry_id=unloaded),
            )
        )
        await settle()
        with b.writes.running():
            entry = SimpleNamespace(entry_id="entry-1", data={})
            b.app.data[DOMAIN] = {"entry-1": {"read_now": {"inv1": b.trigger}}}
            await _process_poll_now(b.app, api, {"inverterId": "inv1"}, entry)
            loop.cancel()  # as `async_unload_entry` does
            await asyncio.gather(loop, return_exceptions=True)
        await asyncio.gather(*command_poller._BESIDE_THE_LOOP, return_exceptions=True)
        assert api.ack_command.await_count == (0 if unloaded == "entry-1" else 1)


async def test_an_answer_that_hangs_ends(monkeypatch, caplog):
    monkeypatch.setattr(command_poller, "_ANSWER_LIMIT_S", 0.02, raising=False)

    async def hang(**_kwargs):
        await asyncio.Event().wait()

    async with Bench() as b:
        monkeypatch.setattr(command_poller, "_REFRESH_HOLDS_S", 0.02)
        await _process_poll_now(b.app, SimpleNamespace(ack_command=hang), {"inverterId": "inv1"})
        await asyncio.wait(set(command_poller._BESIDE_THE_LOOP), timeout=1)
        assert "could not be answered" in caplog.text


async def test_an_answer_that_cannot_be_sent_stops_nothing(caplog):
    async with Bench() as b:
        api = SimpleNamespace(ack_command=AsyncMock(side_effect=OSError("no network")))
        await _process_poll_now(b.app, api, {"inverterId": "inv1"})
        await asyncio.gather(*command_poller._BESIDE_THE_LOOP)
        await settle()
        assert "could not be answered" in caplog.text
        assert b.reader.calls == 2


async def test_a_long_write_fails_the_refresh_and_takes_it_back():
    async with Bench() as b:
        b.trigger.start_limit_s = 0.02
        with b.writes.running():
            body = await b.refresh()
        assert (body["success"], body["reason"]) == (False, "bus_busy")
        await settle()
        assert b.reader.calls == 1, "a refresh that was answered as failed must not run later"
        b.trigger.start_limit_s = 5
        assert (await b.refresh())["success"] is True


async def test_a_stick_that_is_away_fails_the_refresh_at_once():
    async with Bench(here=False) as b:
        body = await b.refresh()
        assert (body["success"], body["reason"]) == (False, "stick_offline")
        assert b.reader.calls == 0


async def test_a_stick_that_leaves_before_the_read_fails_the_refresh():
    async with Bench() as b:
        b.trigger.is_here = lambda: True  # it was there when the refresh came
        b.hub.connected.clear()
        body = await asyncio.wait_for(b.refresh(), 2)
        assert (body["success"], body["reason"]) == (False, "stick_offline")


async def test_a_hub_that_never_started_fails_the_refresh():
    client = await _send_poll_now(_hass_with({"inv1": StickReadNow()}), {"inverterId": "inv1"})
    body = client.ack_command.await_args.kwargs["body"]
    assert (body["success"], body["reason"]) == (False, "stick_offline")


async def test_without_an_inverter_id_one_started_read_is_a_success():
    async with Bench() as b:
        app = _hass_with({"inv1": b.trigger, "away": StickReadNow()})
        client = await _send_poll_now(app, {})
        assert client.ack_command.await_args.kwargs["body"]["success"] is True


async def test_a_stick_that_is_away_does_not_stop_the_others():
    async with Bench() as b:
        away = StickReadNow()
        app = _hass_with({"away": away, "inv1": b.trigger})
        ok = await _send_poll_now(app, {"inverterId": "inv1"})
        assert ok.ack_command.await_args.kwargs["body"]["success"] is True
        await settle()
        assert b.reader.calls == 2
        # The named one decides the answer, and the other is read all the same.
        b.trigger.round_at = away.round_at = float("-inf")  # a while later
        failed = await _send_poll_now(app, {"inverterId": "away"})
        body = failed.ack_command.await_args.kwargs["body"]
        assert (body["success"], body["reason"]) == (False, "stick_offline")
        await settle()
        assert b.reader.calls == 3


async def test_a_write_to_another_inverter_does_not_delay_the_answer():
    async with Bench() as b:
        other = StickReadNow()
        other.is_here = lambda: True
        with other.writes.running():
            app = _hass_with({"other": other, "inv1": b.trigger})
            client = await asyncio.wait_for(_send_poll_now(app, {"inverterId": "inv1"}), 1)
        assert client.ack_command.await_args.kwargs["body"]["success"] is True


async def test_two_direct_inverters_on_one_logger_are_read_one_after_another(monkeypatch):
    import time

    from custom_components.svitgrid.harvest import engine, transport
    from custom_components.svitgrid.harvest.read_now import ReadNowTrigger

    from .harvest.test_engine import SPEC

    now, most, calls = 0, 0, []

    def read(cfg, _ranges):
        nonlocal now, most
        calls.append(cfg["slave_id"])
        now += 1
        most = max(most, now)
        time.sleep(0.02)
        now -= 1
        raise RuntimeError("no answer")  # one that fails must not stop the other

    monkeypatch.setattr(transport, "_read_solarman", read)
    monkeypatch.setattr(engine, "_first_reading_backoff", lambda _n: 300)
    loop = asyncio.get_running_loop()
    hass = SimpleNamespace(
        is_stopping=False,
        async_add_executor_job=lambda f, *a: loop.run_in_executor(None, f, *a),
    )
    triggers = {"inv1": ReadNowTrigger(), "inv2": ReadNowTrigger()}

    async def done(count):
        for _ in range(1000):
            if len(calls) >= count and not any(t.in_flight for t in triggers.values()):
                return
            await asyncio.sleep(0.005)

    tasks = [
        asyncio.ensure_future(
            engine.run_direct_harvest_loop(
                hass=hass,
                store=FakeStore(),
                cadence=FakeCadence(interval_s=300),
                inverter_id=inverter_id,
                cfg={"ip": "10.0.0.9", "logger_serial": "1", "slave_id": unit},
                spec_holder=SimpleNamespace(spec=SPEC),
                read_now=trigger,
            )
        )
        for unit, (inverter_id, trigger) in enumerate(triggers.items(), 1)
    ]
    try:
        await done(2)
        assert calls == [1, 2]  # the regular ones
        client = await _send_poll_now(_hass_with(triggers), {"inverterId": "inv2"})
        assert client.ack_command.await_args.kwargs["body"]["success"] is True
        await done(4)
        assert calls[2:] == [2, 1], "the named one goes first"
        assert most == 1
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_the_regular_read_keeps_its_time(monkeypatch):
    """A refresh neither moves nor doubles the next regular read."""
    from custom_components.svitgrid.eybond_at import harvest

    monkeypatch.setattr(harvest, "_clamp_interval", lambda _s: 0.2)
    async with Bench() as b:
        await asyncio.sleep(0.12)
        await b.refresh()
        await asyncio.sleep(0.13)  # 0.25 s: the regular one came at 0.2 s
        assert b.reader.calls == 3


async def test_the_writes_of_both_executors_are_seen():
    from custom_components.svitgrid.executors.pi30_stick_executor import Pi30StickExecutor
    from custom_components.svitgrid.executors.smg_settings_executor import (
        EybondSmgSettingsExecutor,
    )

    seen = []

    class Watched(Pi30StickExecutor):
        async def _write(self, key, value, run, waits_end):
            seen.append(self.writes.busy)
            return {"ok": True}

    pi30 = Watched(hub=None, pn="x", model_id="anern_evo_6200")
    await pi30.write("maxChargeCurrent", 60)
    assert (seen, pi30.writes.busy) == ([True], False)

    smg = EybondSmgSettingsExecutor(
        hub=SimpleNamespace(session_for=lambda _s: SimpleNamespace(write_register=None)),
        inverter_serial=SERIAL,
    )

    async def dispatch_on(_session, command, _payload):
        seen.append((command, smg.writes.busy))
        return {"ok": True}

    smg._dispatch_on = dispatch_on
    await smg.dispatch("set_inverter_setting", {})
    await smg.dispatch("read_inverter_settings", {})
    assert seen[1:] == [("set_inverter_setting", True), ("read_inverter_settings", False)]
    assert smg.writes.busy is False


async def test_a_rule_write_is_seen():
    from custom_components.svitgrid.executors.pi30_rule_executor import Pi30RuleExecutor
    from custom_components.svitgrid.pi30_holds import Pi30HoldStore

    rule = Pi30RuleExecutor(
        inverter_id="inv1",
        holds=Pi30HoldStore(""),
        now_ms=lambda: 0,
        hub=None,
        pn="x",
        model_id="m",
    )

    async def work():
        return {"ok": rule.writes.busy}

    assert await rule._in_turn(work) == {"ok": True}
    assert rule.writes.busy is False


# ── the "Read now" button ───────────────────────────────────────────────


def _button(trigger):
    return SvitgridReadNowButton(trigger, "entry-1", "inv1", "Anern EVO-6200")


async def test_the_button_says_that_the_stick_is_away():
    async with Bench(here=False) as b:
        with pytest.raises(HomeAssistantError) as err:
            await _button(b.trigger).async_press()
        assert err.value.translation_key == "read_now_stick_offline"


async def test_the_button_gives_up_on_a_long_write():
    async with Bench() as b:
        b.trigger.start_limit_s = 0.02
        with b.writes.running():
            with pytest.raises(HomeAssistantError) as err:
                await _button(b.trigger).async_press()
        assert err.value.translation_key == "read_now_bus_busy"
        await settle()
        assert b.reader.calls == 1, "the press must not read later"


async def test_the_button_reads():
    async with Bench() as b:
        await _button(b.trigger).async_press()
        await settle()
        assert b.reader.calls == 2


@pytest.mark.parametrize("path", ["strings.json", "translations/en.json", "translations/uk.json"])
def test_the_button_has_words_for_each_failure(path):
    root = Path(__file__).parent.parent / "custom_components/svitgrid"
    exceptions = json.loads((root / path).read_text())["exceptions"]
    assert {f"read_now_{r}" for r in (STICK_OFFLINE, BUS_BUSY)} <= set(exceptions)


# ── while the integration loads ─────────────────────────────────────────


def _entry(*harvest_configs):
    inverters = [
        {"inverter_id": f"inv{n}", **({"harvest_config": c} if c else {})}
        for n, c in enumerate(harvest_configs, 1)
    ]
    return SimpleNamespace(entry_id="entry-1", data={"inverters": inverters})


async def _refresh_while_loading(entry):
    hass = SimpleNamespace(data={DOMAIN: {}})
    client = await _send_poll_now(hass, {"inverterId": "inv1"}, entry)
    return client.ack_command.await_args.kwargs["body"]


@pytest.mark.parametrize("config", [{"protocol": "eybond_at"}, {"protocol": "solarman_v5"}])
async def test_a_refresh_during_loading_is_no_success(config):
    body = await _refresh_while_loading(_entry(config))
    assert (body["success"], body["reason"]) == (False, "starting")


async def test_a_refresh_during_loading_of_entities_stays_as_it_was():
    assert (await _refresh_while_loading(_entry(None)))["success"] is True


async def test_an_entity_inverter_beside_a_stick_stays_as_it_was_too():
    body = await _refresh_while_loading(_entry(None, {"protocol": "eybond_at"}))
    assert body["success"] is True
