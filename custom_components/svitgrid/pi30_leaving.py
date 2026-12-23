"""An Anern that leaves the setup while a rule holds one of its settings.

The deadline of a hold runs here and nowhere else, so an inverter may not go
with the owner's value still on record (svitgrid D-3743):

* Before an inverter leaves, its values are given back (`before_unload`,
  `after_removal`). That is over in `GIVE_BACK_S`, whatever the stick does.
* What could not be given back is still due when the station runs again. Its
  stick is let in for that alone: no reading, no command (`holds_to_keep`).
  This also covers a station that the cloud has closed.
* A stick obeys the last call it hears, and the owner may have moved it to a
  phone. So it is called for `CALL_MS` in all, restarts included: from when its
  inverter left, or from the deadline on a closed station. The owner is told when
  the calls end. The stick may come by itself until `CALL_MS` after both, and then
  the hold ends.
* An inverter that a board or another source reads now gets no write from here.
  An integration that is gone can send none. Then too the owner is told, in the
  log and in a repair notice, what to set on the inverter: once for each hold.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import replace

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

from . import stick_issues
from .const import DOMAIN
from .executors.pi30_rule_executor import Pi30RuleExecutor, wall_clock_ms
from .eybond_at.pi30_rules import Family, Hold
from .eybond_at.pi30_settings import on_screen
from .eybond_at.setup import is_eybond_harvest, start_eybond_hub, with_shared_listener
from .pi30_holds import HoldsUnavailable, pi30_hold_store

_LOGGER = logging.getLogger(__name__)

# Three families, each with its reads, its setters and its read-backs.
GIVE_BACK_S = 60.0
CALL_MS = 600_000


# In `hass.data`: how to end the hub of a deleted entry that waits for its sticks,
# and the lock of `stick_port`.
_REMOVAL = "svitgrid_pi30_removal"
_PORT = "svitgrid_stick_port"
# A hub closes its connections in much less.
END_REMOVAL_S = 10

_HAS_THE_PORT = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)

_TOO_LATE = "its Wi-Fi stick did not come in time"


def _pn(harvest_config: dict | None) -> str | None:
    return harvest_config.get("collector_pn") if is_eybond_harvest(harvest_config) else None


def _name(inverter: dict) -> str:
    known = [str(inverter[k]) for k in ("brand", "model") if inverter.get(k)]
    return " ".join(known) or inverter["inverter_id"]


def _by_id(entry: ConfigEntry) -> dict[str, dict]:
    return {i["inverter_id"]: i for i in entry.data.get("inverters") or []}


async def _edge_ids(hass: HomeAssistant) -> set[str]:
    """The inverters that an ED board has."""
    keystore = hass.data.get(DOMAIN, {}).get("keystore")
    state = await keystore.load() if keystore is not None else None
    return {i for box in (state.edge_boxes.values() if state else ()) for i in box.inverter_ids}


def rule_executor(
    hass: HomeAssistant,
    hub,
    inverter_id: str,
    harvest_config: dict,
    *,
    on_deadline: Callable | None = None,
    on_read_back: Callable | None = None,
) -> Pi30RuleExecutor:
    def back(cmd_id: str, keys: Iterable[str]) -> None:
        stick_issues.async_values_back(hass, inverter_id, cmd_id, keys)

    def lost(family: Family, hold: Hold) -> None:
        name = (pi30_hold_store(hass).place(inverter_id) or {}).get("name") or inverter_id
        why = "another inverter answers now"
        _tell(hass, inverter_id, name, {family.name: hold}, why, earlier=True)

    return Pi30RuleExecutor(
        hub=hub,
        pn=harvest_config["collector_pn"],
        model_id=harvest_config.get("model_id") or "",
        on_read_back=on_read_back,
        inverter_id=inverter_id,
        holds=pi30_hold_store(hass),
        now_ms=wall_clock_ms,
        on_deadline=on_deadline,
        on_back=back,
        on_lost=lost,
    )


def note_places(hass: HomeAssistant, entry: ConfigEntry, inverters: Iterable[dict]) -> None:
    """How to reach each Anern of this setup, for when it has left it."""
    known = _by_id(entry)
    for inv in inverters:
        if _pn(inv["harvest_config"]):
            place = {
                "entryId": entry.entry_id,
                "name": _name(known.get(inv["inverter_id"], inv)),
                "harvestConfig": dict(inv["harvest_config"]),
            }
            pi30_hold_store(hass).set_place(inv["inverter_id"], place)


def _note_left(hass: HomeAssistant, inverter_id: str, *, at_once: bool, called_ms: int = 0) -> None:
    """When the inverter left, once. Not while the clock is not set."""
    store, now_ms = pi30_hold_store(hass), wall_clock_ms()
    place = (store.place(inverter_id) or {}) | {"atOnce": at_once}
    if now_ms is not None:
        # A clock that went back would give it more time.
        place["leftAtMs"] = min(place.get("leftAtMs", now_ms), now_ms)
        place["calledMs"] = place.get("calledMs", 0) + called_ms
    store.set_place(inverter_id, place)


def _time_left(place: dict, holds: dict[str, Hold]) -> tuple[float, bool, bool]:
    """For how many seconds the stick is called from now on, whether the calls
    have ended, and whether the hold is over."""
    now_ms, left_at = wall_clock_ms(), place.get("leftAtMs")
    if now_ms is None or left_at is None:
        return 0.0, False, False
    latest = max(left_at, *(hold.revert_at_ms for hold in holds.values()))
    called_from = left_at if place["atOnce"] else latest
    until = called_from + CALL_MS - place["calledMs"]
    call_ms = until - now_ms if now_ms >= called_from else 0
    return max(0.0, call_ms / 1000), now_ms >= until, now_ms >= latest + CALL_MS


@contextlib.asynccontextmanager
async def stick_port(hass: HomeAssistant) -> AsyncIterator[None]:
    """Around the start of each hub: one at a time, and after the hub that a
    removal left waiting has stopped. With no hold there is no such hub, and
    nobody waits."""
    if _REMOVAL not in hass.data and not await _any_hold(hass):
        yield
        return
    async with hass.data.setdefault(_PORT, asyncio.Lock()):
        await _end_removal(hass)
        yield


async def _any_hold(hass: HomeAssistant) -> bool:
    try:
        return bool(await pi30_hold_store(hass).open_holds())
    except Exception:  # noqa: BLE001 - `holds_to_keep` tells; a removal starts no hub then
        return False


async def _end_removal(hass: HomeAssistant) -> None:
    """What that hub did not give back is on record."""
    if running := hass.data.get(_REMOVAL):
        stop, stopped = running
        stop.set()
        try:
            async with asyncio.timeout(END_REMOVAL_S):
                await stopped.wait()
        except TimeoutError:
            _LOGGER.warning(
                "The hub of a removed Anern did not stop in %d seconds. The port of the "
                "Wi-Fi sticks may still be in use",
                END_REMOVAL_S,
            )
            if hass.data.get(_REMOVAL) is running:
                del hass.data[_REMOVAL]


async def before_unload(hass: HomeAssistant, entry: ConfigEntry, state: dict) -> None:
    """Give back the values of each inverter that the next setup does not have.
    The hub still runs. Never raises."""
    executors: list[Pi30RuleExecutor] = state.get("pi30_executors") or []
    if not executors:
        return
    try:
        configured, on_board = _by_id(entry), await _edge_ids(hass)
        leaving = [
            e
            for e in executors
            if entry.disabled_by
            or e.inverter_id in on_board
            or _pn(configured.get(e.inverter_id, {}).get("harvest_config")) != e.pn
        ]
        held = await pi30_hold_store(hass).open_holds()
        leaving = [e for e in leaving if e.inverter_id in held]
        if not leaving:
            return
        # No rule may begin a hold after this.
        for name in ("command_task", "pi30_deadline_task"):
            if task := state.get(name):
                task.cancel()
        await _give_back(leaving)
        for executor in leaving:
            _note_left(hass, executor.inverter_id, at_once=True)
        await pi30_hold_store(hass).flush()
        if entry.disabled_by:
            await _tell_what_is_left(hass, [e.inverter_id for e in leaving], "it is disabled")
    except HoldsUnavailable:
        _LOGGER.error("Whether an event still holds a setting of an Anern cannot be read")
    except Exception:  # noqa: BLE001 - an unload goes on
        _LOGGER.exception("The values of an Anern that leaves could not be given back")


async def _give_back(executors: list[Pi30RuleExecutor], hub=None, stop=None) -> None:
    """With `hub`, one that has just started: its sticks have yet to come. It
    is given up when `stop` is set."""

    async def one(executor: Pi30RuleExecutor) -> None:
        while hub is not None and hub.session_for_pn(executor.pn) is None:
            await hub.wait_for_change(1)
        await executor.give_back()

    tasks = [asyncio.ensure_future(one(e)) for e in executors]
    everyone = asyncio.gather(*tasks, return_exceptions=True)
    ends = [everyone, *([asyncio.ensure_future(stop.wait())] if stop is not None else [])]
    try:
        await asyncio.wait(ends, timeout=GIVE_BACK_S, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for end in ends[1:]:
            end.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def after_removal(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The entry was deleted, and its hub is gone. Never raises."""
    try:
        store = pi30_hold_store(hass)
        held = await store.open_holds()
        ours = {
            i: place["harvestConfig"]
            for i in held
            if (place := store.place(i)) and (place["entryId"] == entry.entry_id)
        }
        if not ours:
            return
        for inverter_id in ours:
            _note_left(hass, inverter_id, at_once=True)
        await store.flush()
        held_only = [
            {"inverter_id": i, "harvest_config": c, "call_s": GIVE_BACK_S} for i, c in ours.items()
        ]
        hub = None
        stop, stopped = removal = (asyncio.Event(), asyncio.Event())
        began = asyncio.get_running_loop().time()
        async with stick_port(hass):
            others = [
                e
                for e in hass.config_entries.async_entries(DOMAIN)
                if e.entry_id != entry.entry_id and e.state in _HAS_THE_PORT
            ]
            if others:  # its setup takes them. The reload waits for a setup that runs.
                hass.config_entries.async_schedule_reload(others[0].entry_id)
                return
            try:
                hub, _tasks = await start_eybond_hub(
                    hass=hass, inverters=[], store=None, cadence=None, held_only=held_only
                )
                hass.data[_REMOVAL] = removal
            except Exception:  # noqa: BLE001 - the owner is told below
                _LOGGER.exception("The stick of a removed Anern could not be called")
        try:
            executors = [rule_executor(hass, hub, i, c) for i, c in ours.items()]
            if hub is not None:
                await _give_back(executors, hub, stop)
        except Exception:  # noqa: BLE001 - the owner is told below
            _LOGGER.exception("The stick of a removed Anern could not be called")
        finally:
            try:
                if hub is not None:
                    await hub.stop()
                called_ms = int((asyncio.get_running_loop().time() - began) * 1000)
                for inverter_id in ours:
                    _note_left(hass, inverter_id, at_once=True, called_ms=called_ms)
                # Before another setup looks at the holds: it may take them.
                await _tell_what_is_left(hass, ours, "Svitgrid was removed")
            finally:
                if hass.data.get(_REMOVAL) is removal:
                    del hass.data[_REMOVAL]
                stopped.set()
        await store.flush()
    except HoldsUnavailable:
        _LOGGER.error("Whether an event still holds a setting of an Anern cannot be read")
    except Exception:  # noqa: BLE001 - a removal goes on
        _LOGGER.exception("The values of a removed Anern could not be given back")


async def _tell_what_is_left(hass, inverter_ids: Iterable[str], why: str) -> None:
    store = pi30_hold_store(hass)
    held = await store.open_holds()
    for inverter_id in inverter_ids:
        if inverter_id in held:
            _tell_once(hass, inverter_id, held[inverter_id], why)


def _tell_once(hass, inverter_id: str, holds: dict[str, Hold], why: str) -> None:
    """The notice of each hold, unless its owner has had it."""
    store = pi30_hold_store(hass)
    place = store.place(inverter_id) or {}
    told = place.get("told", [])
    new = {family: hold for family, hold in holds.items() if [family, hold.cmd_id] not in told}
    if new:
        _tell(hass, inverter_id, place.get("name") or inverter_id, new, why)
        told = told + [[family, hold.cmd_id] for family, hold in new.items()]
        store.set_place(inverter_id, place | {"told": told})


def _tell(
    hass, inverter_id: str, name: str, holds: dict[str, Hold], why: str, *, earlier: bool = False
) -> None:
    """`earlier`: the values are those of an inverter that was here before."""
    for hold in holds.values():
        for key, row in hold.rows.items():
            program, owners = on_screen(key, row.prior)
            events = " / ".join(on_screen(key, v)[1] for v in row.written) or "?"
            _LOGGER.error(
                "Program %s (%s) of %s (%s) may still have the value of an event, %s. "
                "The owner's value is %s. Home Assistant could not give it back: %s",
                program,
                key,
                name,
                inverter_id,
                events,
                owners,
                why,
            )
            stick_issues.async_value_left(
                hass,
                inverter_id,
                hold.cmd_id,
                key,
                {"inverter": name, "program": program, "owners": owners, "events": events},
                earlier=earlier,
            )


async def holds_to_keep(
    hass: HomeAssistant, entry: ConfigEntry, read: list[dict], on_board: set[str]
) -> list[dict]:
    """The inverters that this setup does not read and still owes a value. As
    `inverters` of `start_eybond_hub`. Never raises."""
    try:
        return await _holds_to_keep(hass, entry, read, on_board)
    except HoldsUnavailable:
        _LOGGER.error("Whether an event still holds a setting of an Anern cannot be read")
    except Exception:  # noqa: BLE001 - never block setup
        _LOGGER.exception("The holds of an Anern that left could not be sorted")
    return []


async def _holds_to_keep(hass, entry, read, on_board) -> list[dict]:
    store = pi30_hold_store(hass)
    configured = _by_id(entry)
    here = {inv["inverter_id"] for inv in read if _pn(inv["harvest_config"])}
    by_pn = {pn: inv for inv in read if (pn := _pn(inv["harvest_config"]))}
    living = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)} - {entry.entry_id}
    listeners = [inv["harvest_config"] for inv in read]
    keep: list[dict] = []
    for inverter_id, holds in (await store.open_holds()).items():
        if inverter_id in here:
            continue
        place = store.place(inverter_id) or {}
        name = place.get("name") or inverter_id
        inverter = configured.get(inverter_id)
        if inverter_id in on_board or (
            inverter is not None and not _pn(inverter.get("harvest_config"))
        ):
            _tell_once(hass, inverter_id, holds, "something else reads this inverter now")
            await store.drop(inverter_id)
            continue
        if inverter is None and place.get("entryId") in living:
            continue
        config = inverter["harvest_config"] if inverter else place.get("harvestConfig")
        if not _pn(config):
            _tell_once(hass, inverter_id, holds, "its Wi-Fi stick is not known")
            await store.drop(inverter_id)
            continue
        if again := by_pn.get(_pn(config)):
            if again["harvest_config"].get("model_id") != config.get("model_id"):
                _tell_once(hass, inverter_id, holds, "its stick is on another inverter now")
                await store.drop(inverter_id)
                continue
            _LOGGER.info("The holds of %s are now those of %s", inverter_id, again["inverter_id"])
            for hold in holds.values():
                stick_issues.async_values_back(hass, inverter_id, hold.cmd_id, hold.rows)
            if left := await store.move(inverter_id, again["inverter_id"]):
                _tell(hass, inverter_id, name, left, "a later event holds the same setting")
            continue
        if any(not (c.get("inverter_serial") or c.get("collector_pn")) for c in listeners):
            # The one stick without a number is known by being alone.
            _tell_once(hass, inverter_id, holds, "another Wi-Fi stick here has no number")
            continue
        note = {"entryId": entry.entry_id, "name": name, "harvestConfig": dict(config)}
        store.set_place(inverter_id, place | note)
        _note_left(hass, inverter_id, at_once=inverter is None)
        call_s, calls_ended, over = _time_left(store.place(inverter_id), holds)
        if calls_ended or over:
            _tell_once(hass, inverter_id, holds, _TOO_LATE)
        if over:
            await store.drop(inverter_id)
            continue
        if inverter is None:
            await _make_due(store, inverter_id, holds)
        config = with_shared_listener(config, listeners)
        listeners.append(config)
        by_pn[_pn(config)] = {"inverter_id": inverter_id, "harvest_config": config}
        _LOGGER.warning(
            "%s (%s) is not read here any more. Its stick is let in only to give back the "
            "owner's values",
            name,
            inverter_id,
        )
        keep.append({"inverter_id": inverter_id, "harvest_config": config, "call_s": call_s})
    await store.flush()
    return keep


async def _make_due(store, inverter_id: str, holds: dict[str, Hold]) -> None:
    for family, hold in holds.items():
        if not hold.reached:
            _hold, ended = await store.state(inverter_id, family)
            await store.keep(inverter_id, family, replace(hold, reached=True), ended)


async def let_go(
    hass, hub, kept: list[Pi30RuleExecutor], executors: list, reads: bool, closed: bool
) -> bool:
    """After each check: a stick that owes nothing more may go, and so may one
    that did not come in time. `reads` is whether the hub has others to serve,
    and `closed` whether the cloud closed the station. True when the hub has
    nobody left, and has stopped."""
    if closed:
        kept += [e for e in executors if e not in kept]
    if not kept:
        return False
    store = pi30_hold_store(hass)
    try:
        held = await store.open_holds()
    except HoldsUnavailable:
        for executor in kept:
            hub.limit_calls(executor.pn, 0)  # how long is not known
        return False
    for executor in list(kept):
        inverter_id = executor.inverter_id
        if holds := held.get(inverter_id):
            place = store.place(inverter_id) or {}
            if "leftAtMs" not in place:
                _note_left(hass, inverter_id, at_once=place.get("atOnce", False))
                place = store.place(inverter_id) or {}
            call_s, calls_ended, over = _time_left(place, holds)
            if calls_ended or over:
                _tell_once(hass, inverter_id, holds, _TOO_LATE)
            if not over:
                hub.limit_calls(executor.pn, call_s)
                continue
            await store.drop(inverter_id)
        kept.remove(executor)
        executors.remove(executor)
        await hub.forget_pn(executor.pn)
    await store.flush()
    if kept or reads:
        return False
    await hub.stop()
    return True
