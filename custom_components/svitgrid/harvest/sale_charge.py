"""Temporarily suspend overlapping grid charge in a signed Deye sale (D-2603)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from functools import lru_cache

from .brand_commands import DEYE_REGISTER_WRITABLE_MODELS
from .register_spec import RegisterSpec
from .spec_source import load_bundled_spec
from .write_executor import _find_command, _prev_slot_fields, _slot_table_addresses

SET = "set_battery_charge"
RESTORE = "restore_battery_charge"
NOTE = "sellGridCharge"
PAUSE = "salePausedSlots"
MODEL = "salePauseModel"


@lru_cache(maxsize=64)
def _recipe(model_id: str):
    """Read the same slot layout as the writer, off the event loop."""
    raw = load_bundled_spec(model_id)
    if not raw:
        return None
    spec = RegisterSpec.from_dict(raw)
    charge = _find_command(spec, SET)
    timer = _find_command(spec, "set_grid_charge_toggle")
    if not charge or not charge.slot or charge.slot.count != 6 or not timer:
        return None
    switch = next((f for f in timer.fields if f.payload_field == "gridChargeEnabled"), None)
    return (charge.slot, switch.address) if switch and switch.encoding == "bit:0" else None


def _time(value: object) -> int | None:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        return None
    return int(value[:2]) * 60 + int(value[3:])


def _clock(packed: int) -> str:
    return f"{packed // 100:02d}:{packed % 100:02d}"


async def _schedule(event: dict, model: str | None, snapshot: dict | None, now: datetime):
    if not isinstance(model, str) or model not in DEYE_REGISTER_WRITABLE_MODELS:
        return None
    if (
        not snapshot
        or snapshot.get("model_id") != model
        or snapshot.get("inverter_id") != event.get("inverterId")
    ):
        return None
    try:
        age = now - datetime.fromisoformat(snapshot.get("read_at"))
    except (ValueError, TypeError):
        return None
    if not -timedelta(minutes=5) <= age <= timedelta(hours=48):
        return None
    start = snapshot.get("start_register")
    values = snapshot.get("registers")
    if type(start) is not int or not isinstance(values, list):
        return None
    recipe = await asyncio.to_thread(_recipe, model)
    if recipe is None:
        return None
    slot, timer = recipe
    table = dict(enumerate(values, start))
    for address in [timer, *_slot_table_addresses(slot)]:
        word = table.get(address)
        if type(word) is not int or not 0 <= word <= 65535:
            return None
    rows = _prev_slot_fields(slot, table)["prevSlots"]
    if any("genSoc" not in row or _time(_clock(row["start"])) is None for row in rows):
        return None
    return bool(table[timer] & 1), rows


def _plan(schedule: dict, rows: list[dict]):
    start = _time(schedule.get("startTime"))
    end = 1440 if schedule.get("endTime") == "24:00" else _time(schedule.get("endTime"))
    if start is None or end is None or start == end:
        return None
    duration = end - start if end > start else end - start + 1440
    windows = []
    slots = []
    total = 0
    for row in rows:
        a, b = _clock(row["start"]), _clock(row["end"])
        left, right = _time(a), _time(b)
        if left is None or right is None or left == right:
            return None
        total += (right - left) % 1440
        # On a circular clock, one interval starts inside the other.
        overlap = (left - start) % 1440 < duration or (start - left) % 1440 < (right - left) % 1440
        if overlap and row["enable"] & 1:
            windows.append({"start": a, "end": b})
            row = {**row, "enable": row["enable"] & ~1}
        slots.append(row)
    return (windows, slots) if windows and total == 1440 else None


def _authorized(event: dict) -> bool:
    signing = event.get("signing") or {}
    signed = signing.get("signedEventData") or {}
    commands = signed.get("authorizedCommands")
    return bool(
        signing.get("signature")
        and signing.get("signingKeyId")
        and isinstance(commands, list)
        and SET in commands
        and RESTORE in commands
    )


async def prepare(event, decision, model, settings, now, holder):
    """Pair the table write with a sale and retain a fallback for an empty answer."""
    state = event.get("executionState") or {}
    if decision.action == "deactivate":
        decision.new_state.pop(NOTE, None)
        decision.new_state.pop(PAUSE, None)
        if state.get(PAUSE):
            decision.new_state.pop("prevSlots", None)
            decision.new_state.pop(MODEL, None)
            if holder is None:
                await preserve_edits(event, decision.commands, settings, now)
        return None
    if decision.action != "activate" or holder is not None:
        return None
    config = event.get("config") or {}
    if config.get("disableTouDuringEvent") or (
        config.get("sellStrategy") == "solar_sell" and config.get("solarSellTarget") is False
    ):
        return None
    live = await _schedule(event, model, settings, now)
    if not live or not live[0]:
        return None
    # A lost ACK may leave the table already paused. A new owner edit
    # during backoff takes precedence over any repeat of this write.
    if state.get(PAUSE) and live[1] != state.get("prevSlots"):
        if live[1] == state[PAUSE]:
            previous = _plan(event.get("schedule") or {}, state["prevSlots"])
            if previous:
                decision.new_state[NOTE] = {"state": "paused", "windows": previous[0]}
        return None
    plan = _plan(event.get("schedule") or {}, live[1])
    if not plan:
        return None
    if not _authorized(event):
        decision.new_state[NOTE] = {"state": "needs_save"}
        return None
    windows, slots = plan
    decision.commands.append((SET, {"prevSlots": slots}))
    decision.new_state[PAUSE] = slots
    decision.new_state[MODEL] = model
    decision.new_state[NOTE] = {"state": "paused", "windows": windows}
    return live[1]


async def preserve_edits(event, commands, settings, now):
    """Undo only the slots the owner has left as the sale wrote them."""
    state = event.get("executionState") or {}
    live = await _schedule(event, state.get(MODEL), settings, now)
    if not live:
        return
    paused, current = state[PAUSE], live[1]
    for index, (name, payload) in enumerate(commands):
        if name != RESTORE:
            continue
        prior = payload.get("prevSlots")
        if not isinstance(prior, list) or len(prior) != len(paused):
            continue
        # Gen is a separate byte. An end is the next slot's start.
        # Neither edit replaces the grid-charge choice of this slot.
        merged = []
        for original, row, sent in zip(prior, current, paused, strict=True):
            if all(row[k] == sent[k] for k in ("start", "power", "voltage", "soc", "enable")):
                row = {**original, "genSoc": row["genSoc"], "end": row["end"]}
            merged.append(row)
        if merged == current and current != prior:
            commands.pop(index)
        else:
            commands[index] = (name, {**payload, "prevSlots": merged})
        return
