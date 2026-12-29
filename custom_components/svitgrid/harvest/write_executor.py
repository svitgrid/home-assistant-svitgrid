"""WriteExecutor — compute → write → verify (SP-C Task 9).

Handles signed control commands by:
  1. Looking up the WriteCommand in the spec.
  2. Reading the prior value of every top-level field the payload sets (the
     read-modify-write base of a bit:N / clear_mask field, and the value the
     ACK reports as ``prev<Field>``), and for a slot command the whole slot
     table, which the ACK reports back as ``prevSlots``.
  3. Computing the exact (unit, address, value) writes via compute_register_writes.
  4. Writing them via write_registers.
  5. Reading each written address back and verifying the value matches.
  6. Returning a result dict for the ACK payload.

Plugs into the signed-command path: the command poller calls
``executor.dispatch(command_name, payload)`` — signature is already verified
upstream.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from ..executors.base import BaseExecutor
from . import charge_cap_guard as _bcc
from . import priority_profile as _pp
from . import srne_settings as _srne
from . import transport as _transport
from .charge_cap_guard import BatteryChargeCurrentError, valid_prior
from .device_lock import logger_lock
from .deye_settings import apply_deye_setting, deye_three_phase
from .register_spec import FieldWrite, RegisterSpec, SlotSpec, WriteCommand
from .slot_soc_word import split_slot_soc_word
from .transport import read_word, read_words, write_registers
from .write_compute import compute_register_writes, is_set, program_field

# Commands that run on another command's recipe. The API ends an event with a
# restore_* command whose payload has the same shape as the set_* one, and the
# edge firmware serves both names with one handler (``execute_battery_charge``,
# ``execute_work_mode`` and the rest, zigbee_poller.c). No register spec
# carries a restore recipe.
_RECIPE_ALIASES = {
    "restore_battery_charge": "set_battery_charge",
    "restore_work_mode": "set_work_mode",
    "restore_solar_sell": "set_solar_sell",
    "restore_grid_charge_toggle": "set_grid_charge_toggle",
    "restore_sell_power_cap": "set_sell_power_cap",
    "restore_gen_force": "set_gen_force",
    "restore_gen_port_mode": "set_gen_port_mode",
    "restore_energy_pattern": "set_energy_pattern",
    # The recipe's limit is 350, the same bound as a prior, so the restore
    # needs no unclamped entry.
    "restore_battery_charge_current": "set_battery_charge_current",
}

# Restores that write back a value the inverter itself reported, so the set
# recipe's limit does not apply. The API restores a sell cap above the 15000 W
# set limit on purpose (dispatchSellPowerCap, #52): a Deye accepts 24000 on
# register 143, and clamping the restore cut an owner's export limit. Only the
# 16-bit register bounds it.
_UNCLAMPED_RESTORES = frozenset({"restore_sell_power_cap"})
_REGISTER_MAX = 0xFFFF

# A payload field one recipe lacks and another recipe writes, written first.
# The API's sell_to_grid floor hold sends set_solar_sell {solarSell: 1,
# workMode: 1}, and its restore restore_solar_sell {solarSell, workMode}; the
# firmware's execute_solar_sell writes the work mode, then the solar-sell bit.
# The solar-sell recipe has no workMode field, so dropping it left the inverter
# in Selling First.
_COMPANIONS = {"set_solar_sell": ("workMode", "set_work_mode")}

_LOGGER = logging.getLogger(__name__)

# Seconds between a battery charge current write and its readback: the edge
# board and the phone harvester wait the same.
BCC_SETTLE_S = 2.0


def _collect_prior_addresses(
    cmd: WriteCommand,
    payload: dict[str, Any],
) -> set[int]:
    """Return the top-level register addresses to read before the write.

    Every field the payload sets is read: a bit:N or clear_mask field needs
    the live word for its read-modify-write, and every field's prior value
    goes in the ACK (``_prev_field_values``), where the island scheduler and
    the API take the value a restore puts back. The edge firmware reads its
    work-mode, solar-sell and TOU-master registers before writing them for the
    same reason. A field the payload omits is not written, so it is not read
    either. Slot fields need none of their own: a slot command reads the whole
    slot table first (see ``_slot_table_addresses``).
    """
    return {f.address for f in cmd.fields if is_set(f, payload) and f.address is not None}


def _prev_key(payload_field: str) -> str:
    """``workMode`` -> ``prevWorkMode``: the firmware's ACK key for a prior value."""
    return "prev" + payload_field[:1].upper() + payload_field[1:]


def _decode_prior(f: FieldWrite, word: int) -> int | float:
    """The payload-unit value field *f* held in register word *word*.

    A bit field reports 0 or 1, as the firmware's ``prevSolarSell`` and
    ``prevGridChargeEnabled`` do; a full word reports the word in payload
    units, keeping only the clear_mask bits when the field owns a mask.
    """
    if f.encoding.startswith("bit:"):
        return (word >> int(f.encoding.split(":", 1)[1])) & 1
    if f.clear_mask is not None:
        word &= f.clear_mask
    value = word * f.value_scale
    return int(value) if float(value).is_integer() else value


def _prev_field_values(
    cmd: WriteCommand, payload: dict[str, Any], prior: dict[int, int]
) -> dict[str, int | float]:
    """``prev<Field>`` for every top-level field written, from the pre-read."""
    return {
        _prev_key(f.payload_field): _decode_prior(f, prior[f.address])
        for f in cmd.fields
        if is_set(f, payload) and f.address in prior
    }


def _slot_table_addresses(slot: SlotSpec) -> list[int]:
    """Every register of every slot: the pre-read a slot command makes.

    The edge firmware reads the whole table before it writes, and aborts when
    it cannot (``execute_battery_charge``). The table is the enable word's
    read-modify-write base and the ``prevSlots`` the ACK reports back, which
    the API hands to the window-end restore.
    """
    return sorted(
        {f.base + i * slot.stride for f in slot.fields for i in range(slot.count)}  # type: ignore[operator]
    )


def _prev_slot_fields(slot: SlotSpec, table: dict[int, int]) -> dict[str, Any]:
    """The prior-state fields of the firmware's ``set_battery_charge`` result.

    ``prevSlots`` is the table in the firmware's entry shape; the scalars
    describe slot 1, as the firmware's do. A register the recipe does not map
    reports 0, as in the firmware. ``end`` is the next slot's start unless the
    recipe has an end register (the firmware reports 0 there; the phone
    harvester reports the next start, as here).

    ``soc`` is Batt and ``genSoc`` Gen, the two bytes of the slot SOC word, so
    a restore built from this table composes the same word back. An invalid
    word is reported raw with no ``genSoc``, so a restore built from it
    refuses instead of writing it. The phone harvester reports the same shape.
    """

    def value(key: str, i: int) -> int:
        f = program_field(slot, key)
        if f is None:
            return 0
        return table.get(f.base + i * slot.stride, 0)  # type: ignore[operator]

    entries = []
    for i in range(slot.count):
        has_end = program_field(slot, "end") is not None
        end = value("end", i) if has_end else value("start", (i + 1) % slot.count)
        soc = value("soc", i)
        pair = split_slot_soc_word(soc)
        entry: dict[str, Any] = {
            "start": value("start", i),
            "end": end,
            "power": value("power", i),
            "voltage": value("voltage", i),
            "soc": pair[0] if pair else soc,
        }
        if pair:
            entry["genSoc"] = pair[1]
        entry["enable"] = value("enable", i)
        entries.append(entry)
    first = entries[0]
    return {
        "prevSlotStart": first["start"],
        "prevSlotEnd": first["end"],
        "prevPowerLimit": first["power"],
        "prevChargeVoltage": first["voltage"],
        "prevGridChargeSoc": first["soc"],
        "prevGridChargeEnable": first["enable"],
        "prevSlots": entries,
    }


def _unclamped(cmd: WriteCommand) -> WriteCommand:
    """*cmd* with each field's upper limit raised to the 16-bit register's."""
    fields = tuple(
        replace(f, limits={**f.limits, "max": _REGISTER_MAX}) if isinstance(f.limits, dict) else f
        for f in cmd.fields
    )
    return replace(cmd, fields=fields)


def _find_command(spec: RegisterSpec, command_name: str) -> WriteCommand | None:
    """Return the recipe for *command_name*, or for the command it aliases."""
    for name in (command_name, _RECIPE_ALIASES.get(command_name)):
        cmd = next((c for c in spec.writes if c.command == name), None)
        if cmd is not None:
            return cmd
    return None


class WriteExecutor(BaseExecutor):
    """Executor that turns Svitgrid control commands into register writes.

    Workflow per dispatch call:
      spec lookup → prior reads (bit/RMW fields) → compute writes →
      write_registers → verify read-back → ACK result.
    """

    def __init__(
        self,
        hass: Any,
        spec_holder: Any,
        cfg: dict[str, Any],
        *,
        guard: Any = None,
        inverter_id: str | None = None,
        on_setting_written: Callable[[str], None] | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        self._hass = hass
        self._spec_holder = spec_holder
        self._cfg = cfg
        # The battery charge current cap's held prior lives in *guard*
        # (charge_cap_guard.ChargeCapGuard), keyed by *inverter_id*. Without
        # them the two battery charge current commands are not run.
        self._guard = guard
        self._inverter_id = inverter_id
        self._on_setting_written = on_setting_written
        self._bcc_lock = asyncio.Lock()
        # The wait before a battery charge current readback. Tests pass a
        # fake so they do not sleep.
        self._sleep = sleep_fn or asyncio.sleep

    # ------------------------------------------------------------------
    # Legacy abstract method — routes to dispatch so BaseExecutor is happy
    # ------------------------------------------------------------------

    async def set_battery_charge(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Legacy entry point; delegates to dispatch."""
        return await self.dispatch("set_battery_charge", payload)

    # ------------------------------------------------------------------
    # Generic dispatch
    # ------------------------------------------------------------------

    async def dispatch(
        self,
        command_name: str,
        payload: dict[str, Any],
        *,
        signing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute *command_name* against the inverter and return the ACK result.

        Steps
        -----
        1. Validate spec is loaded.
        2. Find the WriteCommand by name (→ NotImplementedError if absent).
        3. Read prior values for all bit/RMW addresses and any slot table.
        4. Compute the (unit, address, value) writes.
        5. Write them.
        6. Verify each written address reads back the expected value.
        7. Return ``{"written": [...], "verified": True}``, plus a
           ``prev<Field>`` for each top-level field written, and the
           firmware's ``prev*`` fields and ``prevSlots`` for a slot command.
        """
        # A tagged restore of a profile older than the owner's own priority
        # edit skips, as on the board (svitgrid D-2304). Any other restore
        # stays unsupported here: no native priority profile runs.
        if (
            command_name == _pp.RESTORE_COMMAND
            and self._inverter_id is not None
            and _pp.restore_skips_for_manual(self._manual_receipts(), self._inverter_id, payload)
        ):
            return {"skipped": True}

        # 1. Spec guard
        spec: RegisterSpec | None = self._spec_holder.spec
        if spec is None:
            raise RuntimeError("spec_not_loaded")

        # A Deye hybrid's settings pages (svitgrid D-2346), and the SRNE
        # Anenji 12 kW's (D-2304). Any other model keeps answering it as
        # unsupported, so the app's host fence decides.
        if command_name == "set_inverter_setting":
            if _srne.is_srne_model(self._cfg.get("model_id")):
                return await self._srne_setting(spec, payload)
            return await self._deye_setting(spec, payload)
        # The SRNE schedule action (svitgrid D-4094). No register spec has a
        # recipe for it, so any other model answers it as unsupported.
        if command_name in _srne.SCHEDULE_COMMANDS:
            if not _srne.is_srne_model(self._cfg.get("model_id")):
                raise NotImplementedError(command_name)
            return await self._srne_setting(spec, payload, schedule=command_name)

        # 2. Find command
        cmd = _find_command(spec, command_name)
        if cmd is None:
            raise NotImplementedError(command_name)
        if command_name in _bcc.COMMANDS:
            return await self._battery_charge_current(spec, cmd, command_name, payload)
        if command_name in _UNCLAMPED_RESTORES:
            cmd = _unclamped(cmd)

        # A field another recipe writes goes first, as in the firmware. When
        # that recipe is missing nothing is written: half of the command would
        # leave the inverter in the mode the other half undoes.
        companion = _COMPANIONS.get(cmd.command)
        if companion is None or payload.get(companion[0]) is None:
            return await self._execute(spec, cmd, payload)
        field, recipe = companion
        first = _find_command(spec, recipe)
        if first is None:
            raise NotImplementedError(f"{command_name}: {field} needs a {recipe} recipe")
        head = await self._execute(spec, first, {field: payload[field]})
        tail = await self._execute(spec, cmd, payload)
        result = {**head, **tail}
        result["written"] = head["written"] + tail["written"]
        return result

    async def _deye_setting(self, spec: RegisterSpec, payload: dict[str, Any]) -> dict[str, Any]:
        """One Deye setting, planned by the shared catalogue (deye_settings.py)."""
        model_id = self._cfg.get("model_id")
        if deye_three_phase(model_id) is None:
            raise NotImplementedError(f"set_inverter_setting: no Deye settings for {model_id}")
        unit_id = spec.default_slave_id

        async def read(register: int) -> int | None:
            return await read_word(self._hass, spec, self._cfg, unit_id, register)

        async def write(register: int, word: int) -> None:
            await write_registers(self._hass, spec, self._cfg, [(unit_id, register, word)])

        return await apply_deye_setting(
            model_id=model_id,
            payload=payload,
            read_word=read,
            write_word=write,
            sleep=self._sleep,
        )

    def _domain_data(self) -> dict:
        data = getattr(self._hass, "data", None)
        if not isinstance(data, dict):
            return {}
        from ..const import DOMAIN

        return data.setdefault(DOMAIN, {})

    def _manual_receipts(self) -> dict:
        return self._domain_data().setdefault(_pp.MANUAL_RECEIPTS, {})

    async def _srne_setting(
        self, spec: RegisterSpec, payload: dict[str, Any], *, schedule: str | None = None
    ) -> dict[str, Any]:
        """One SRNE setting (svitgrid D-2304), or with *schedule* the named
        schedule command (D-4094): FC06 under the logger's lock."""
        cfg = self._cfg
        protocol = cfg.get("protocol", spec.protocol)
        if protocol == "solarman_v5":
            read_fn, write_fn = _transport._read_solarman, _transport._write_single_solarman
        elif protocol == "modbus_tcp":
            read_fn, write_fn = _transport._read_modbus, _transport._write_single_modbus
        else:
            raise NotImplementedError(f"set_inverter_setting: no SRNE writes over {protocol}")
        unit_id = spec.default_slave_id
        reader = functools.partial(read_fn, pause_s=_srne.PAUSE_S)

        async def read_ranges(ranges: list[tuple[int, int]]) -> dict[int, int]:
            wanted = [(unit_id, start, count, "FC03") for start, count in ranges]
            try:
                raw = await self._hass.async_add_executor_job(reader, cfg, wanted)
            except Exception as err:  # noqa: BLE001 -- a missing word refuses the write
                _LOGGER.debug("srne setting: read of %s failed: %s", ranges, err)
                return {}
            return dict((raw or {}).get(unit_id, {}))

        async def write_word(address: int, word: int) -> None:
            await self._hass.async_add_executor_job(write_fn, cfg, unit_id, address, word)

        if schedule is not None:
            return await _srne.apply_srne_schedule(
                command=schedule,
                payload=payload,
                read_ranges=read_ranges,
                write_word=write_word,
                sleep=self._sleep,
                lock=logger_lock(cfg),
            )

        inverter_id = self._inverter_id

        async def priority_held() -> bool | None:
            store = self._domain_data().get("event_store")
            if store is None or inverter_id is None:
                return False
            try:
                events = await store.async_list_events()
            except Exception:  # noqa: BLE001 -- an unknown state refuses the write
                _LOGGER.exception("srne setting: could not read the island events")
                return None
            return _pp.profile_holds(events, inverter_id)

        async def record_manual(cmd_id: str) -> None:
            if inverter_id is not None:
                _pp.record_manual_receipt(self._manual_receipts(), inverter_id, cmd_id)

        return await _srne.apply_srne_setting(
            payload=payload,
            read_ranges=read_ranges,
            write_word=write_word,
            sleep=self._sleep,
            lock=logger_lock(cfg),
            priority_held=priority_held,
            record_manual=record_manual,
        )

    async def _execute(
        self, spec: RegisterSpec, cmd: WriteCommand, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Read, compute, write and verify one recipe; return its ACK result."""
        # 3. Gather the prior value of every field written, and a slot command's table
        unit_id = spec.default_slave_id
        prior: dict[int, int] = {}
        for addr in _collect_prior_addresses(cmd, payload):
            val = await read_word(self._hass, spec, self._cfg, unit_id, addr)
            if val is None:
                raise RuntimeError(f"prior_read_failed:{addr}")
            prior[addr] = val
        if cmd.slot is not None:
            wanted = _slot_table_addresses(cmd.slot)
            table = await read_words(self._hass, spec, self._cfg, unit_id, wanted)
            missing = [a for a in wanted if a not in table]
            if missing:
                raise RuntimeError(f"prior_read_failed:{missing[0]}")
            prior.update(table)

        # 4. Compute writes
        writes = compute_register_writes(cmd, payload, prior, unit_id=unit_id)

        # 5. Write
        await write_registers(self._hass, spec, self._cfg, writes)
        if writes and self._on_setting_written is not None:
            self._on_setting_written(cmd.command)

        # 6. Verify read-back, one connection per unit
        by_unit: dict[int, list[int]] = {}
        for unit, addr, _expected in writes:
            by_unit.setdefault(unit, []).append(addr)
        read_back: dict[tuple[int, int], int] = {}
        for unit, addrs in by_unit.items():
            got = await read_words(self._hass, spec, self._cfg, unit, addrs)
            read_back.update({(unit, a): v for a, v in got.items()})
        for unit, addr, expected in writes:
            if (unit, addr) not in read_back:
                raise RuntimeError(f"verify_read_failed:{addr}")
            if read_back[(unit, addr)] != expected:
                raise RuntimeError(f"verify_failed:{addr}")

        # 7. Return result
        result: dict[str, Any] = {"written": [[u, a, v] for u, a, v in writes], "verified": True}
        result.update(_prev_field_values(cmd, payload, prior))
        if cmd.slot is not None:
            result.update(_prev_slot_fields(cmd.slot, prior))
        return result

    async def revert_battery_charge_current_if_due(self, now_ms: int) -> bool:
        """Write the held prior back when its deadline has passed; True if it did.

        The revert loop's entry point. The deadline is read again under the
        same lock a set or restore holds, so a set that renewed it, or a
        restore that cleared it, since the loop listed it is not undone.
        Raises as a restore does on failure; the prior is then kept.
        """
        spec: RegisterSpec | None = self._spec_holder.spec
        if spec is None:
            raise RuntimeError("spec_not_loaded")
        cmd = _find_command(spec, _bcc.RESTORE_COMMAND)
        if cmd is None or self._guard is None or self._inverter_id is None:
            raise NotImplementedError(_bcc.RESTORE_COMMAND)
        async with self._bcc_lock:
            deadline = await self._guard.deadline(self._inverter_id)
            if deadline is None or deadline > now_ms:
                return False
            await self._battery_charge_current_locked(spec, cmd, _bcc.RESTORE_COMMAND, {})
            return True

    async def _battery_charge_current(
        self, spec: RegisterSpec, cmd: WriteCommand, command_name: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Run a battery charge current command under the executor's lock."""
        if self._guard is None or self._inverter_id is None:
            raise NotImplementedError(f"{command_name}: no charge cap guard")
        async with self._bcc_lock:
            return await self._battery_charge_current_locked(spec, cmd, command_name, payload)

    async def _battery_charge_current_locked(
        self, spec: RegisterSpec, cmd: WriteCommand, command_name: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Run a battery charge current set or restore with the held prior.

        The edge firmware's ``execute_battery_charge_current``, step for step:

        - A set reads the register first and writes nothing when it cannot
          (``prior_read_failed``). It holds that value as the prior before it
          writes, keeping one already held, and its ACK reports the held prior,
          not the fresh read, which may be the cap itself.
        - A restore writes the payload's value, else the held prior, else
          fails ``no_prior``.
        - A register already at the target is not written (``skipped``).
        - A set with ``revertAtMs`` and a target below the held prior arms the
          revert deadline, whatever the write's outcome: the revert writes the
          prior back, which is safe even when the cap never landed.
        - A restore clears the prior only once its readback confirmed the
          value, or the inverter already held it.
        """
        is_set = command_name == _bcc.SET_COMMAND
        raw = payload.get("batteryChargeCurrentA")
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int | float)):
            raise BatteryChargeCurrentError("bad_payload")
        if is_set and raw is None:
            raise BatteryChargeCurrentError("bad_payload")
        field = cmd.fields[0]
        address = field.address
        unit_id = spec.default_slave_id
        inverter_id = self._inverter_id
        guard = self._guard

        held = await guard.prior(inverter_id)
        if raw is not None:
            target = max(0, min(_bcc.PRIOR_MAX_A, int(raw)))
        elif held is not None:
            target = held
        else:
            raise BatteryChargeCurrentError("no_prior")

        pre = await read_word(self._hass, spec, self._cfg, unit_id, address)
        if is_set:
            # No write without a prior: the cap must be revertible.
            if valid_prior(pre) is None:
                known = {} if held is None else {"prevBatteryChargeCurrentA": held}
                raise BatteryChargeCurrentError("prior_read_failed", known)
            await guard.record_prior(inverter_id, pre)
            held = await guard.prior(inverter_id)

        result: dict[str, Any] = {"register": address}
        if is_set:
            result["prevBatteryChargeCurrentA"] = held
        elif pre is not None:
            result["prevBatteryChargeCurrentA"] = pre
        result["targetBatteryChargeCurrentA"] = target

        try:
            if pre is not None and pre == target:
                result["skipped"] = True
                result["verifyBatteryChargeCurrentA"] = pre
            else:
                await self._write_and_verify(spec, unit_id, address, target, result)
        finally:
            if is_set:
                revert_at = payload.get("revertAtMs")
                if (
                    isinstance(revert_at, int | float)
                    and not isinstance(revert_at, bool)
                    and held is not None
                    and target < held
                ):
                    await guard.set_deadline(inverter_id, int(revert_at))
        if not is_set and held is not None:
            await guard.clear(inverter_id)
        return result

    async def _write_and_verify(
        self, spec: RegisterSpec, unit_id: int, address: int, target: int, result: dict
    ) -> None:
        """Write *target* (FC16) and read it back, filling *result*'s verify."""
        known = {k: v for k, v in result.items() if k != "register"}
        try:
            await write_registers(self._hass, spec, self._cfg, [(unit_id, address, target)])
        except Exception as err:
            _LOGGER.warning("battery charge current: write of reg %s failed: %s", address, err)
            raise BatteryChargeCurrentError("write_failed", known) from err
        # Let the inverter settle before the readback, as the board and the
        # phone do: a read straight after the write can return the old value.
        await self._sleep(BCC_SETTLE_S)
        verify = await read_word(self._hass, spec, self._cfg, unit_id, address)
        if verify is None:
            raise BatteryChargeCurrentError("verify_read_failed", known)
        result["verifyBatteryChargeCurrentA"] = verify
        if verify != target:
            raise BatteryChargeCurrentError(
                "verify_mismatch", {**known, "verifyBatteryChargeCurrentA": verify}
            )
