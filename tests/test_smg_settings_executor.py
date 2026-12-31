"""Tests for the SMG II settings executor.

Mirrors `packages/inverter_protocol/test/protocol/eybond_at/smg_settings_executor_test.dart`.
Everything here runs against a `FakeLink` -- no real collector traffic -- and
exercises the contract shapes plus the three safety properties the brief
calls out: a cross-field constraint whose two addresses are not both present
is skipped, an unrecognised protocol publishes nothing, and a pack voltage
with no bounds table still publishes the twelve pack-independent settings
(the last two are covered by test_smg_settings.py; this file adds the
executor-level consequences: an unrecognised protocol makes read/apply see
an empty catalogue, and a group-unconfirmed setting still lets an unrelated
pack-independent write through).
"""

from __future__ import annotations

import pytest

from custom_components.svitgrid.executors.smg_settings_executor import (
    EybondSmgSettingsExecutor,
    NoCollectorConnected,
    SmgSettingsExecutor,
)
from custom_components.svitgrid.eybond_at.identity import DeviceIdentity, EybondPlatform
from custom_components.svitgrid.eybond_at.session import (
    TransactionFailed,
    TransactionRefused,
    WriteRefused,
)
from custom_components.svitgrid.eybond_at.smg_settings import (
    BATTERY_BY_KEY,
    P1_RATINGS,
    smg_ii_protocol_number,
)


class FakeLink:
    """A fake CollectorSession: async read_registers/write_register, matching
    `CollectorSession`'s real signature (`timeout_s`, not Dart's `timeout`)."""

    def __init__(self, registers: dict[int, int]):
        self.registers = dict(registers)
        self.writes: list[tuple[int, int]] = []
        self.read_only: set[int] = set()

    async def read_registers(self, address: int, count: int, timeout_s: float = 5.0) -> list[int]:
        """Answers only for addresses this device actually has.

        An address MISSING from `registers` is one the device did not answer
        for, and the block stops there -- a short read, exactly what a
        truncated frame or a dropped connection produces. It is emphatically
        NOT `.get(address + i, 0)`: defaulting an absent register to 0 hands
        the executor a fully-populated snapshot no matter what arrived, which
        is how a truncated read at 24 V was able to let an unvalidated
        protective write through with every test in this file green.
        """
        words: list[int] = []
        for i in range(count):
            value = self.registers.get(address + i)
            if value is None:
                break
            words.append(value)
        return words

    async def write_register(self, address: int, value: int, timeout_s: float = 5.0) -> int:
        self.writes.append((address, value))
        if address not in self.read_only:
            self.registers[address] = value
        return value


# The device answers for its whole configuration block, not only the addresses
# the catalogue names -- `_read_raw` reads contiguous blocks and gets words back
# for the gaps too. The fixtures cover the span so that an address DELETED from
# one means "this word did not arrive", which is the only thing `FakeLink`'s
# short-read semantics should ever be expressing.
_CONFIG_BLOCK_SPAN = range(303, 344)


def bench_registers() -> dict[int, int]:
    """The bench unit's factory profile."""
    space = dict.fromkeys(_CONFIG_BLOCK_SPAN, 0)
    space.update(
        {
            324: 282,
            325: 270,
            332: 600,
            333: 300,
            323: 320,
            327: 230,
            329: 210,
            341: 20,
            342: 30,
            343: 15,
            313: 0,
            334: 292,
            335: 60,
            336: 120,
            337: 30,
            320: 2300,
            321: 5000,
            303: 3,
        }
    )
    return space


def bench_48v() -> dict[int, int]:
    """The bench profile with the six DC setpoints doubled -- a plausible 48 V unit."""
    r = bench_registers()
    for a in (324, 325, 323, 327, 329, 334):
        r[a] = r[a] * 2
    return r


def truncating(registers: dict[int, int], *, to: int) -> TruncatingLink:
    return TruncatingLink(registers, keep=to)


class TruncatingLink(FakeLink):
    """Answers every block with at most `keep` words -- fewer than requested,
    the way a dropped connection or a truncated Modbus response would."""

    def __init__(self, registers: dict[int, int], *, keep: int):
        super().__init__(registers)
        self.keep = keep

    async def read_registers(self, address: int, count: int, timeout_s: float = 5.0) -> list[int]:
        full = await super().read_registers(address, count, timeout_s=timeout_s)
        return full[: self.keep]


class CountingLink(FakeLink):
    def __init__(self, registers: dict[int, int]):
        super().__init__(registers)
        self.reads: list[int] = []

    async def read_registers(self, address: int, count: int, timeout_s: float = 5.0) -> list[int]:
        self.reads.append(address)
        return await super().read_registers(address, count, timeout_s=timeout_s)


class ExecutorHandle:
    """Bundles the executor with the link it was built on, so tests can
    inspect `.link.writes` the way the brief's pseudocode does (`ex.link.writes`)."""

    def __init__(self, executor: SmgSettingsExecutor, link: FakeLink):
        self.executor = executor
        self.link = link

    async def dispatch(self, command_name: str, payload: dict) -> dict:
        return await self.executor.dispatch(command_name, payload)


def make_executor(
    *,
    registers: dict[int, int] | None = None,
    link: FakeLink | None = None,
    read_only: set[int] | None = None,
    protocol_number: int = smg_ii_protocol_number,
    pack_voltage: int = 24,
) -> ExecutorHandle:
    if link is None:
        link = FakeLink(registers or {})
    if read_only:
        link.read_only |= set(read_only)
    executor = SmgSettingsExecutor(
        link=link,
        protocol_number=protocol_number,
        nominal_pack_voltage=pack_voltage,
    )
    return ExecutorHandle(executor, link)


# ── contract shape ──────────────────────────────────────────────────────


async def test_read_returns_the_contract_shape():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch("read_inverter_settings", {})
    assert result["protocolNumber"] == 11
    assert result["settings"]["buzzerMode"] == 3
    assert result["unconfirmed"] == []


async def test_set_reports_the_value_the_device_holds():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 0})
    assert result["ok"] is True
    assert result["readBack"] == 0


async def test_a_write_that_echoes_but_does_not_stick_reports_failure():
    ex = make_executor(
        registers=bench_registers(), read_only={303}, protocol_number=11, pack_voltage=24
    )
    result = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 0})
    assert result["ok"] is False
    assert result["message"]


async def test_an_out_of_range_value_never_reaches_the_device():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch(
        "set_inverter_setting", {"setting": "maxChargeVoltage", "value": 99.0}
    )
    assert result["ok"] is False
    assert ex.link.writes == []


async def test_a_pack_damaging_combination_is_refused():
    # float above bulk means the pack never leaves absorption
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch(
        "set_inverter_setting", {"setting": "floatChargeVoltage", "value": 29.0}
    )
    assert result["ok"] is False
    assert "floatBelowBulk" in result["message"]
    assert ex.link.writes == []


async def test_a_broken_rule_between_two_other_registers_does_not_block_a_write():
    # A write answers only for the rules on its own register (ANJ-11KW,
    # 2026-12-19). Equalization 28.0 V already sits below bulk 28.2 V.
    regs = bench_registers()
    regs[334] = 280
    ex = make_executor(registers=regs, protocol_number=11, pack_voltage=24)

    async def send(key, value):
        return await ex.dispatch("set_inverter_setting", {"setting": key, "value": value})

    assert (await send("floatChargeVoltage", 27.5))["ok"] is True
    refused = await send("equalizationVoltage", 27.9)
    assert refused["ok"] is False
    assert refused["message"] == "would break bulkBelowEqualization"
    # Equalization equal to bulk is the normal "no equalization" state.
    assert (await send("equalizationVoltage", 28.2))["ok"] is True


async def test_anj_11kw_soc_writes_are_not_blocked_by_bulk_equal_to_equalization():
    # Production, 2026-12-19: ANJ-11KW, protocol 4, Li2 battery, bulk (637)
    # and equalization (652) both 56.0 V, SOC thresholds 50 / 51 %.
    session = FakeLink({184: 4, 637: 560, 652: 560, 638: 544, 631: 630, 647: 50, 648: 51, 650: 10})
    session.identity = DeviceIdentity(4, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )

    async def send(key, value):
        return await ex.dispatch(
            "set_inverter_setting", {"inverterId": "inv", "setting": key, "value": value}
        )

    battery = await send("socBackToBattery", 55)
    assert battery["ok"] is True, battery
    assert session.writes == [(648, 55)]
    session.registers[648] = 51
    session.writes.clear()
    # No rule orders 647 before 648 (owner decision, 2026-12-19).
    utility = await send("socBackToUtility", 55)
    assert utility["ok"] is True, utility
    assert session.writes == [(647, 55)]


async def test_a_contradicted_derived_bound_locks_the_whole_group():
    # 324 at 48 V derives to 480..640; a unit holding 700 falsifies the
    # derivation the six share, so none of them may be written.
    regs = bench_48v()
    regs[324] = 700
    ex = make_executor(registers=regs, protocol_number=11, pack_voltage=48)
    result = await ex.dispatch("read_inverter_settings", {})
    assert set(result["unconfirmed"]) == {
        "maxChargeVoltage",
        "floatChargeVoltage",
        "batteryOverVoltage",
        "lowVoltageCutoffOnMains",
        "lowVoltageCutoffOffGrid",
        "equalizationVoltage",
    }
    w = await ex.dispatch("set_inverter_setting", {"setting": "floatChargeVoltage", "value": 54.0})
    assert w["ok"] is False
    assert ex.link.writes == []
    # ...but a pack-independent setting on the same device stays writable
    b = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 0})
    assert b["ok"] is True


async def test_a_short_read_fails_closed():
    ex = make_executor(link=truncating(bench_48v(), to=10), protocol_number=11, pack_voltage=48)
    result = await ex.dispatch("read_inverter_settings", {})
    assert len(result["unconfirmed"]) == 6


# ── additional coverage mirroring the Dart suite ──────────────────────────


async def test_readall_reports_every_catalogued_setting_in_display_units():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch("read_inverter_settings", {})
    settings = result["settings"]
    assert settings["maxChargeVoltage"] == pytest.approx(28.2, abs=0.001)
    assert settings["floatChargeVoltage"] == pytest.approx(27.0, abs=0.001)
    assert settings["socBackToUtility"] == 20
    assert settings["outputFrequency"] == pytest.approx(50.0, abs=0.001)


@pytest.mark.parametrize("protocol", [3, 4, 5, 6])
async def test_missing_saving_keeps_display(protocol):
    class NoDisplay(FakeLink):
        async def read_registers(self, address, count, timeout_s=5.0):
            if address <= 681 and address + count > 681:
                raise TimeoutError("no display")
            return await super().read_registers(address, count, timeout_s)

    ex = make_executor(
        link=NoDisplay({678: 2, 679: 1, 680: 0}), protocol_number=protocol, pack_voltage=48
    )
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert settings == {"buzzerModeA11": 2, "backlight": 1, "autoReturn": 0}


@pytest.mark.parametrize("protocol", [3, 4, 5, 6])
async def test_missing_optional_lcd_keeps_buzzer(protocol):
    class NoDisplay(FakeLink):
        async def read_registers(self, address, count, timeout_s=5.0):
            if address <= 681 and address + count > 679:
                raise TimeoutError("no display")
            return await super().read_registers(address, count, timeout_s)

    ex = make_executor(link=NoDisplay({678: 2}), protocol_number=protocol, pack_voltage=48)
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert settings == {"buzzerModeA11": 2}


async def test_missing_lcd_does_not_block_existing_protocol_11_settings():
    class NoDisplay(FakeLink):
        async def read_registers(self, address, count, timeout_s=5.0):
            if address <= 306 and address + count > 305:
                raise TimeoutError("no display")
            return await super().read_registers(address, count, timeout_s)

    link = NoDisplay(bench_registers())
    ex = make_executor(link=link, protocol_number=11, pack_voltage=24)
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert "backlight" not in settings and "autoReturn" not in settings
    assert settings["buzzerMode"] == 3
    assert settings["maxChargeVoltage"] == pytest.approx(28.2)
    result = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 2})
    assert result["ok"] and link.writes == [(303, 2)]


async def test_reads_in_blocks_rather_than_one_register_at_a_time():
    # One request is in flight at a time on this transport and there is no
    # transaction id, so each round trip costs a full turnaround. Eighteen
    # separate reads is a visibly slow screen; a handful of blocks is not.
    link = CountingLink(bench_registers())
    ex = make_executor(link=link, protocol_number=11, pack_voltage=24)
    await ex.dispatch("read_inverter_settings", {})
    assert len(link.reads) < 8, f"expected blocked reads, got {len(link.reads)} round trips"


async def test_publishes_the_pack_independent_settings_for_a_48v_pack_too():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=48)
    result = await ex.dispatch("read_inverter_settings", {})
    assert result["settings"]
    assert "maxChargeVoltage" in result["settings"], "48 V has a derived bounds table"
    assert result["settings"]["socBackToUtility"] == 20


async def test_writes_a_valid_change_and_verifies_it():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch(
        "set_inverter_setting", {"setting": "maxChargeVoltage", "value": 29.0}
    )
    assert result["ok"] is True
    assert ex.link.writes == [(324, 290)]
    assert ex.link.registers[324] == 290


async def test_refuses_a_value_outside_the_published_range_without_writing():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch(
        "set_inverter_setting", {"setting": "maxChargeVoltage", "value": 40.0}
    )
    assert result["ok"] is False
    assert "range" in result["message"]
    assert ex.link.writes == []


async def test_refuses_an_unknown_setting_key():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch("set_inverter_setting", {"setting": "turboMode", "value": 1})
    assert result["ok"] is False
    assert ex.link.writes == []


async def test_validates_against_what_the_device_holds_not_a_cached_copy():
    # Someone changed the bulk voltage at the inverter's own panel -- AFTER we
    # had already read the block once. The order matters: mutating the register
    # before the executor's only dispatch proves `apply` reads at all, which a
    # snapshot memoised on the instance also satisfies. Reading first and
    # mutating afterwards is what proves it RE-reads, and a stale snapshot is
    # how a pack-damaging combination gets approved by validation that ran
    # against numbers the device no longer holds.
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    first = await ex.dispatch("read_inverter_settings", {})
    assert first["settings"]["maxChargeVoltage"] == pytest.approx(28.2, abs=0.001)

    ex.link.registers[324] = 272  # 27.2 V from now on

    result = await ex.dispatch(
        "set_inverter_setting", {"setting": "floatChargeVoltage", "value": 27.5}
    )
    assert result["ok"] is False, "float 27.5 now exceeds bulk 27.2"
    assert ex.link.writes == []


async def test_a_setting_already_at_its_target_is_not_written_again():
    """Pre-read, skip if already there. Not an optimisation: no write on this
    family has ever been confirmed on real hardware, so the cheapest way to be
    safe is to send nothing when nothing needs to change."""
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 3})
    assert result["ok"] is True
    assert result["readBack"] == 3
    assert ex.link.writes == [], "register 303 already holds 3; nothing should be sent"


async def test_a_truncated_read_refuses_a_protective_write_at_24v():
    """The 24 V table is the MEASURED one, so nothing in it is bounds_derived
    and the unconfirmed group lock has nothing to lock: `unconfirmed` comes
    back empty however little of the block arrived.

    `validate_smg_settings` then SKIPS every constraint whose partner register
    is absent -- correct when validating a partial snapshot, and catastrophic
    when authorising a write, because the skipped comparison is the one
    protecting the pack. Here the bulk voltage never arrives and a float of
    30.0 V, above the bench unit's 28.2 V bulk, sails through `floatBelowBulk`
    without it ever being evaluated.

    Reachable in production: `CollectorSession.read_registers` returns whatever
    word count a well-formed frame carries and never checks it against the
    count requested.
    """
    ex = make_executor(
        link=truncating(bench_registers(), to=3), protocol_number=11, pack_voltage=24
    )
    snapshot = await ex.dispatch("read_inverter_settings", {})
    assert "maxChargeVoltage" not in snapshot["settings"], "the bulk voltage did not arrive"
    assert snapshot["unconfirmed"] == [], "24 V derives no bounds, so nothing locks the group"

    result = await ex.dispatch(
        "set_inverter_setting", {"setting": "floatChargeVoltage", "value": 30.0}
    )
    assert result["ok"] is False, "floatBelowBulk could not be evaluated -- refuse, do not skip"
    assert ex.link.writes == []
    assert "324" in result["message"], "name the register that did not arrive"


@pytest.mark.parametrize(
    ("key", "value"),
    [("floatChargeVoltage", 27.0), ("lowVoltageCutoffOffGrid", 21.0), ("maxChargeVoltage", 28.2)],
)
async def test_a_48v_unit_under_a_24v_model_refuses_every_setpoint(key, value):
    # The pack voltage is the picked model's, and it can be wrong (svitgrid
    # D-2829). The first two are inside the 24 V table and every constraint.
    ex = make_executor(registers=bench_48v(), protocol_number=11, pack_voltage=24)
    read = await ex.dispatch("read_inverter_settings", {})
    assert len(read["unconfirmed"]) == 6
    write = await ex.dispatch("set_inverter_setting", {"setting": key, "value": value})
    assert write["ok"] is False
    assert "unconfirmed" in write["message"]
    assert ex.link.writes == []


@pytest.mark.parametrize(("raw", "locked"), [(640, 6), (350, 0)])
async def test_one_setpoint_of_the_other_pack_locks_and_an_odd_one_does_not(raw, locked):
    regs = {**bench_registers(), 323: raw}
    ex = make_executor(registers=regs, protocol_number=11, pack_voltage=24)
    result = await ex.dispatch("read_inverter_settings", {})
    assert len(result["unconfirmed"]) == locked


async def test_measured_24v_bounds_are_never_treated_as_unconfirmed():
    ex = make_executor(registers=bench_registers(), protocol_number=11, pack_voltage=24)
    result = await ex.dispatch("read_inverter_settings", {})
    assert result["unconfirmed"] == []


async def test_unrecognised_protocol_publishes_nothing():
    ex = make_executor(registers=bench_registers(), protocol_number=7, pack_voltage=24)
    result = await ex.dispatch("read_inverter_settings", {})
    assert result["settings"] == {}
    assert result["unconfirmed"] == []
    write = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 0})
    assert write["ok"] is False
    assert ex.link.writes == []


# ── EybondSmgSettingsExecutor: the class __init__.py actually wires up ────────
#
# The transport-agnostic SmgSettingsExecutor above takes a fixed link and a
# fixed protocol number at construction. The one in production takes neither:
# it is built once at config-entry setup and outlives every collector
# connection, so it re-resolves the session AND re-reads register 184 on every
# dispatch. Gutting its entire dispatch body -- dropping the
# NoCollectorConnected raise and hardcoding the protocol to 11 -- left the full
# suite green, because the only coverage it had asserted isinstance and two
# private attributes.


@pytest.mark.parametrize("protocol", [3, 4, 5, 6])
@pytest.mark.parametrize(
    "key,address,target", [("buzzerModeA11", 678, 3), ("powerSavingA11", 681, 1)]
)
async def test_com_a11_panel_modes(protocol, key, address, target):
    class LostReplyLink(FakeLink):
        async def write_register(self, address, value, timeout_s=5.0):
            await super().write_register(address, value, timeout_s)
            if not self.read_only:
                raise TimeoutError("lost reply")

    link = LostReplyLink({184: protocol, address: 0})
    executor = EybondSmgSettingsExecutor(hub=FakeHub({"unit": link}), inverter_serial="unit")

    async def apply(value):
        return await executor.dispatch("set_inverter_setting", {"setting": key, "value": value})

    link.registers[address] = target + 1
    assert not (await apply(target))["ok"]
    assert not link.writes
    link.registers[address] = 0
    assert not (await apply(0.5))["ok"]
    assert (await apply(target))["readBack"] == target
    assert (await apply(target))["ok"]
    assert link.writes == [(address, target)]
    link.read_only.add(address)
    assert not (await apply(0))["ok"]
    link.registers[184] = 11
    assert not (await apply(0))["ok"]
    assert link.writes == [(address, target), (address, 0)]


@pytest.mark.parametrize("protocol", [3, 4, 5, 6])
async def test_com_a11_backlight(protocol):
    class LostReplyLink(FakeLink):
        async def write_register(self, address, value, timeout_s=5.0):
            await super().write_register(address, value, timeout_s)
            if not self.read_only:
                raise TimeoutError("lost reply")

    link = LostReplyLink({184: protocol, 679: 0})
    executor = EybondSmgSettingsExecutor(hub=FakeHub({"unit": link}), inverter_serial="unit")

    async def apply(value):
        return await executor.dispatch(
            "set_inverter_setting", {"setting": "backlight", "value": value}
        )

    link.registers[679] = 2
    assert not (await apply(1))["ok"]
    assert not link.writes
    link.registers[679] = 0
    assert not (await apply(0.5))["ok"]
    assert (await apply(1))["readBack"] == 1
    assert (await apply(1))["ok"]
    assert link.writes == [(679, 1)]
    link.read_only.add(679)
    assert not (await apply(0))["ok"]
    link.registers[184] = 11
    assert not (await apply(0))["ok"]
    assert link.writes == [(679, 1), (679, 0)]


class FakeHub:
    """Routes by serial, like the real hub (cf. FakeHub in test_eybond_at_harvest.py)."""

    def __init__(self, sessions: dict[str | None, FakeLink]):
        self.sessions = dict(sessions)
        self.asked: list[str | None] = []

    def session_for(self, serial):
        self.asked.append(serial)
        return self.sessions.get(serial)


def _collector_registers(**overrides: int) -> dict[int, int]:
    """A bench unit reachable over a collector: the config block plus the
    protocol number at register 184."""
    return {**bench_registers(), 184: smg_ii_protocol_number, **overrides}


# ── svitgrid P-72: a collector reconnect, and the 647/648 refusal ─────────


def _anj_session(**overrides: int) -> FakeLink:
    session = FakeLink(
        {184: 4, 637: 560, 652: 560, 638: 544, 631: 630, 647: 50, 648: 51, 650: 10, **overrides}
    )
    session.identity = DeviceIdentity(4, 0x8401, "unit", "test")
    return session


class _ClosingLink(FakeLink):
    """A session the collector drops: every transaction fails once closed."""

    closed = False

    async def read_registers(self, address, count, timeout_s=5.0):
        if self.closed:
            raise TransactionFailed("collector disconnected")
        return await super().read_registers(address, count, timeout_s)

    async def write_register(self, address, value, timeout_s=5.0):
        if self.closed:
            raise TransactionFailed("collector disconnected")
        return await super().write_register(address, value, timeout_s)


class _ReconnectingHub(FakeHub):
    """Hands out the next session after the first one closes."""

    def __init__(self, first, after):
        super().__init__({"unit": first})
        self._after = after

    def session_for(self, serial):
        current = self.sessions.get(serial)
        if getattr(current, "closed", False) and self._after is not None:
            self.sessions[serial] = self._after
        return super().session_for(serial)


def _closing_anj(identity=None) -> _ClosingLink:
    session = _ClosingLink(
        {184: 4, 637: 560, 652: 560, 638: 544, 631: 630, 647: 50, 648: 51, 650: 10}
    )
    session.identity = identity or DeviceIdentity(4, 0x8401, "unit", "test")
    return session


async def _send_soc(ex, value=55):
    return await ex.dispatch(
        "set_inverter_setting",
        {"inverterId": "inv", "setting": "socBackToUtility", "value": value},
    )


def _drop_on_read(session: _ClosingLink, nth: int = 2) -> None:
    """The collector drops `session` at its nth read: after the identity."""
    reads = 0
    original = session.read_registers

    async def read(address, count, timeout_s=5.0):
        nonlocal reads
        reads += 1
        if reads == nth:
            session.closed = True
        return await original(address, count, timeout_s)

    session.read_registers = read


def _reconnecting(first, after) -> EybondSmgSettingsExecutor:
    ex = EybondSmgSettingsExecutor(
        hub=_ReconnectingHub(first, after), inverter_serial="unit", inverter_id="inv"
    )
    ex._reconnect_wait_s = 0.1
    return ex


async def test_a_command_lost_to_a_reconnect_runs_once_more_on_the_new_session():
    # 2026-12-20, ANJ-11KW: the collector dialled in again mid-command and
    # nothing was written. The command repeats once on the new session.
    first, second = _closing_anj(), _closing_anj()
    _drop_on_read(first)
    result = await _send_soc(_reconnecting(first, second))
    assert result["ok"] is True, result
    assert first.writes == []
    assert second.writes == [(647, 55)]


async def test_a_second_loss_or_another_unit_is_refused():
    first, second, third = _closing_anj(), _closing_anj(), _closing_anj()
    _drop_on_read(first)
    _drop_on_read(second)
    hub_ex = _reconnecting(first, second)
    hub_ex._hub._after = second
    with pytest.raises(TransactionFailed):
        await _send_soc(hub_ex)
    assert second.writes == [] and third.writes == []

    first = _closing_anj()
    _drop_on_read(first)
    other = _closing_anj(DeviceIdentity(4, 0x8402, "unit", "test"))
    with pytest.raises(TransactionFailed):
        await _send_soc(_reconnecting(first, other))
    assert other.writes == []


async def test_no_repeat_once_a_write_went_out():
    first, second = _closing_anj(), _closing_anj()
    original = first.write_register

    async def write_then_drop(address, value, timeout_s=5.0):
        await original(address, value, timeout_s)
        first.closed = True
        raise TransactionFailed("collector disconnected")

    first.write_register = write_then_drop
    with pytest.raises(TransactionFailed):
        await _send_soc(_reconnecting(first, second))
    assert second.writes == []


async def test_a_refused_647_at_or_above_648_names_the_pair():
    # 2026-12-20, ANJ-11KW: 647 = 50, 648 = 51, and 52 on 647 got exception
    # 0x03. Another unit holds 30 / 20, so nothing checks the order before
    # the write; the refusal names the pair when the write breaks it.
    from tests.test_smg_write_refusals import RefusingLink

    session = RefusingLink(
        {184: 4, 637: 560, 652: 560, 638: 544, 631: 630, 647: 50, 648: 51, 650: 10},
        code=3,
        reason="out_of_range",
    )
    session.identity = DeviceIdentity(4, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )
    result = await _send_soc(ex, 52)
    assert result["ok"] is False
    assert result["message"] == (
        "writeRefusedOutOfRange:the inverter refused: back to grid must stay below back to "
        "battery on this unit (back to grid 52 %, back to battery 51 %)"
    )
    assert result["refusal"] == "out_of_range"
    # The order holds: the device's own text stays.
    other = await _send_soc(ex, 45)
    assert other["message"] == "refused"


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        (
            DeviceIdentity(11, 0x7803, "unit", "7803_A6260126v1"),
            {"deviceType": 0x7803, "firmware": "7803_A6260126v1"},
        ),
        (DeviceIdentity(11, 0x7804, "unit", ""), {"deviceType": 0x7804}),
        (DeviceIdentity(4, 0x8401, "unit", "8401"), {}),
        (DeviceIdentity(11, 0x7803, "other", "7803"), {}),
        (None, {}),
    ],
)
async def test_reads_and_snapshots_carry_only_matching_session_identity(identity, expected):
    class Session(FakeLink):
        async def read_registers(self, address, count, timeout_s=5.0):
            assert address not in (171, 186, 626)
            return await super().read_registers(address, count, timeout_s)

    session = Session(_collector_registers())
    session.identity = identity
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")

    for body in (await ex.dispatch("read_inverter_settings", {}), await ex.read_sync_body()):
        assert body["protocolNumber"] == 11
        assert body["blocks"]
        assert {k: body[k] for k in ("deviceType", "firmware", "serial") if k in body} == expected


@pytest.mark.parametrize("new_protocol", [1, 7])
async def test_read_rejects_a_protocol_change_before_returning_the_first_menu(new_protocol):
    class Session(FakeLink):
        async def read_registers(self, address, count, timeout_s=5.0):
            words = await super().read_registers(address, count, timeout_s)
            if address == 184:
                self.registers[184] = new_protocol
            return words

    session = Session(_collector_registers())
    session.identity = DeviceIdentity(11, 0x7803, "unit", "7803_A6260126v1")
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    with pytest.raises(ValueError, match=f"protocol changed from 11 to {new_protocol}"):
        await ex.dispatch("read_inverter_settings", {})


async def test_reads_and_writes_over_the_session_the_hub_holds_for_its_own_serial():
    mine = FakeLink(_collector_registers())
    someone_else = FakeLink(_collector_registers())
    hub = FakeHub({"99432604107106": mine, "00000000000000": someone_else})
    ex = EybondSmgSettingsExecutor(hub=hub, inverter_serial="99432604107106")

    result = await ex.dispatch("read_inverter_settings", {})
    assert hub.asked == ["99432604107106"]
    assert result["protocolNumber"] == smg_ii_protocol_number
    assert result["settings"]["buzzerMode"] == 3

    write = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 0})
    assert write["ok"] is True
    assert mine.writes == [(303, 0)]
    assert someone_else.writes == [], "a write must never land on another inverter's session"


async def test_refuses_every_command_when_no_collector_is_connected():
    """The collector comes and goes. With no live session there is nothing to
    read and nothing to write to, and saying so is the whole point: an executor
    that quietly returned ok would report a setpoint applied to a device it
    never reached."""
    session = FakeLink(_collector_registers())
    hub = FakeHub({"someone-else": session})
    ex = EybondSmgSettingsExecutor(hub=hub, inverter_serial="99432604107106")

    with pytest.raises(NoCollectorConnected):
        await ex.dispatch("read_inverter_settings", {})
    with pytest.raises(NoCollectorConnected):
        await ex.dispatch("set_inverter_setting", {"setting": "maxChargeVoltage", "value": 29.0})
    assert session.writes == []


async def test_refuses_when_the_inverter_has_no_serial_to_resolve():
    ex = EybondSmgSettingsExecutor(hub=FakeHub({}), inverter_serial=None)
    with pytest.raises(NoCollectorConnected):
        await ex.dispatch("read_inverter_settings", {})


async def test_rereads_the_protocol_number_on_every_dispatch():
    """Register 184 selects the register map, and the collector can reconnect
    to a DIFFERENT unit between commands. Trusting the number from the last
    command is how the SMG II map gets applied to registers that mean something
    else -- on a write path whose six DC setpoints are protective."""
    link = FakeLink(_collector_registers())
    hub = FakeHub({"99432604107106": link})
    ex = EybondSmgSettingsExecutor(hub=hub, inverter_serial="99432604107106")

    first = await ex.dispatch("read_inverter_settings", {})
    assert first["protocolNumber"] == smg_ii_protocol_number
    assert first["settings"], "the SMG II catalogue publishes for protocol 11"

    # The collector is now talking to a unit on a different map.
    link.registers[184] = 7

    second = await ex.dispatch("read_inverter_settings", {})
    assert second["protocolNumber"] == 7
    assert second["settings"] == {}, "an unrecognised protocol publishes nothing"

    write = await ex.dispatch(
        "set_inverter_setting", {"setting": "floatChargeVoltage", "value": 27.0}
    )
    assert write["ok"] is False
    assert link.writes == []


async def test_publishes_nothing_when_the_protocol_register_does_not_answer():
    """A short read of register 184 yields no words. Unknown protocol, not
    protocol 11: fail closed."""
    registers = _collector_registers()
    del registers[184]
    link = FakeLink(registers)
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"99432604107106": link}), inverter_serial="99432604107106"
    )

    result = await ex.dispatch("read_inverter_settings", {})
    assert result["protocolNumber"] == 0
    assert result["settings"] == {}

    write = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 0})
    assert write["ok"] is False
    assert link.writes == []


# ── The read carries the raw sync spans (D-2013) ──────────────────────────────
#
# On a Home Assistant host in cloud mode no settings mirror reaches the app:
# SMG settings arrive only as this command's result. The app's menu shows
# every program of the inverter's own screen, most of them outside the
# catalogue, so the read also carries the raw sync spans for the app to decode.


async def test_the_read_carries_the_raw_sync_spans():
    session = FakeLink(_collector_registers())
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"99432604107106": session}), inverter_serial="99432604107106"
    )

    result = await ex.dispatch("read_inverter_settings", {})

    starts = [b["startRegister"] for b in result["blocks"]]
    assert starts[:2] == [303, 313], "the required blocks come first"
    assert result["settings"]["buzzerMode"] == 3, "the catalogue values are still answered"


async def test_protocol_one_carries_lcd_modes_and_full_spans():
    session = FakeLink({**_collector_registers(), 184: 1, 305: 1, 306: 0})
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"99432604107106": session}), inverter_serial="99432604107106"
    )

    result = await ex.dispatch("read_inverter_settings", {})

    assert result["protocolNumber"] == 1
    assert result["settings"] == {"backlight": 1, "autoReturn": 0}
    assert [b["startRegister"] for b in result["blocks"]][:2] == [303, 313]


async def test_a_failed_span_read_leaves_the_blocks_out_but_answers_the_settings():
    class RequiredBlockFails(FakeLink):
        """Answers the catalogue read, then goes quiet on the sync span's
        required block 313, which the catalogue read also covers."""

        seen_313 = 0

        async def read_registers(self, address, count, timeout_s=5.0):
            if address == 313:
                self.seen_313 += 1
                if self.seen_313 > 1:
                    raise TimeoutError("collector went quiet")
            return await super().read_registers(address, count, timeout_s=timeout_s)

    session = RequiredBlockFails(_collector_registers())
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"99432604107106": session}), inverter_serial="99432604107106"
    )

    result = await ex.dispatch("read_inverter_settings", {})

    assert "blocks" not in result
    assert result["settings"]["buzzerMode"] == 3


@pytest.mark.parametrize(
    "change",
    [
        {"protocolNumber": 6},
        {"protocolNumber": 4.0},
        {"deviceType": 0x8000},
        {"deviceType": True},
        {"firmware": "previous"},
        {"firmware": None},
    ],
)
async def test_panel_write_checks_the_viewed_identity_before_touching_a_register(change):
    session = FakeLink({184: 4, 679: 0})
    session.identity = DeviceIdentity(4, 0x8401, "unit", "8401_test")
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    payload = {
        "setting": "backlight",
        "value": 1,
        "protocolNumber": 4,
        "deviceType": 0x8401,
        "firmware": "8401_test",
    }
    result = await ex.dispatch("set_inverter_setting", payload | change)
    assert not result["ok"]
    assert not session.writes
    assert (await ex.dispatch("set_inverter_setting", payload))["readBack"] == 1


async def test_panel_write_cannot_confirm_a_type_missing_on_the_new_connection():
    session = FakeLink({184: 4, 679: 0})
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    result = await ex.dispatch(
        "set_inverter_setting", {"setting": "backlight", "value": 1, "deviceType": 0x8401}
    )
    assert not result["ok"]
    assert not session.writes


@pytest.mark.parametrize(("key", "value"), [("outputVoltage", 225), ("outputFrequency", 55)])
async def test_7804_does_not_accept_intermediate_output_ratings(key, value):
    session = FakeLink(_collector_registers())
    session.identity = DeviceIdentity(11, 0x7804, "unit", "7804_A6260126v1")
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    result = await ex.dispatch("set_inverter_setting", {"setting": key, "value": value})
    assert not result["ok"]
    assert not session.writes


# svitgrid D-4092 (R-105): no public source backs the general protocol 11 rows
# on device type 0x7804. Only 320 and 321 stay writable there.
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("maxChargeCurrent", 30),
        ("maxMainsChargeCurrent", 30),
        ("socBackToUtility", 20),
        ("backlight", 1),
        ("autoReturn", 1),
        ("equalizationEnabled", 1),
        ("maxChargeVoltage", 28.2),
        ("lowVoltageCutoffOffGrid", 21),
    ],
)
@pytest.mark.parametrize("firmware", ["7804_A6260126v1", "7804_A6251208v1", ""])
async def test_7804_refuses_a_row_with_no_public_source(key, value, firmware):
    session = FakeLink(_collector_registers())
    session.identity = DeviceIdentity(11, 0x7804, "unit", firmware)
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    result = await ex.dispatch("set_inverter_setting", {"setting": key, "value": value})
    assert not result["ok"]
    assert result["message"].startswith("no_public_source:")
    assert not session.writes


async def test_7804_keeps_output_voltage_and_frequency():
    session = FakeLink(_collector_registers())
    session.identity = DeviceIdentity(11, 0x7804, "unit", "7804_A6260126v1")
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    read = await ex.dispatch("read_inverter_settings", {})
    assert set(read["settings"]) >= {"outputVoltage", "outputFrequency"}
    assert "maxChargeCurrent" not in read["settings"]
    assert (await ex.dispatch("set_inverter_setting", {"setting": "outputVoltage", "value": 220}))[
        "ok"
    ]
    assert (await ex.dispatch("set_inverter_setting", {"setting": "outputFrequency", "value": 60}))[
        "ok"
    ]


@pytest.mark.parametrize(
    ("command", "payload"),
    [
        (
            "set_battery_charge_current",
            {"setting": "maxChargeCurrent", "batteryChargeCurrentA": 40},
        ),
        ("set_grid_charge_current", {"setting": "maxMainsChargeCurrent", "currentA": 40}),
        (
            "set_smg_soc_thresholds",
            {
                "backToGridSetting": "socBackToUtility",
                "backToBatterySetting": "socBackToBattery",
                "backToGridSoc": 25,
                "backToBatterySoc": 40,
            },
        ),
    ],
)
async def test_7804_refuses_every_rule_write(command, payload):
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    session = FakeLink({**_collector_registers(), 322: 8})
    session.identity = DeviceIdentity(11, 0x7804, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv-1"
    )
    with pytest.raises(SmgRuleRefused, match="no_public_source"):
        await ex.dispatch(
            command, {"inverterId": "inv-1", "protocolNumber": 11, "deviceType": 0x7804, **payload}
        )
    # The island scheduler names no identity: the live type still decides.
    island = {k: v for k, v in payload.items() if not k.endswith("etting")}
    with pytest.raises(SmgRuleRefused, match="no_public_source"):
        await ex.dispatch(command, island)
    assert not session.writes


@pytest.mark.parametrize("named", [True, False])
async def test_7804_still_restores_the_prior_value(named):
    """svitgrid D-4092: the lock refuses new writes only. A restore writes back
    the unit's own prior value, so no rule active at ship time is stranded."""
    session = FakeLink({**_collector_registers(), 322: 8, 332: 400})
    session.identity = DeviceIdentity(11, 0x7804, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv-1"
    )
    payload = {"batteryChargeCurrentA": 60, "expectedBatteryChargeCurrentA": 40}
    if named:
        payload |= {
            "inverterId": "inv-1",
            "protocolNumber": 11,
            "deviceType": 0x7804,
            "setting": "maxChargeCurrent",
        }
    await ex.dispatch("restore_battery_charge_current", payload)
    assert session.registers[332] == 600


async def test_7804_refuses_non_string_setting_without_writing():
    session = FakeLink(_collector_registers())
    session.identity = DeviceIdentity(11, 0x7804, "unit", "7804_A6260126v1")
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    result = await ex.dispatch("set_inverter_setting", {"setting": ["outputVoltage"], "value": 220})
    assert not result["ok"]
    assert not session.writes


@pytest.mark.parametrize("protocol", [4, 6])
@pytest.mark.parametrize(
    "key,address,value",
    [("op2OutputA11", 609, 1), ("op2OnHourA11", 610, 0), ("op2OffHourA11", 611, 23)],
)
async def test_op2_verified_and_available_on_complete_map(protocol, key, address, value):
    session = FakeLink({184: protocol, 609: 0, 610: 6, 611: 20, 678: 1})
    session.identity = DeviceIdentity(protocol, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert settings[key] == session.registers[address]
    payload = {
        "setting": key,
        "value": value,
        "protocolNumber": protocol,
        "deviceType": 0x8401,
        "inverterId": "inv",
    }
    for change in [
        {"value": True},
        {"value": -1},
        {"value": 0.5},
        {"value": 2 if address == 609 else 24},
        {"value": "1"},
        {"deviceType": 1},
        {"protocolNumber": 5},
        {"firmware": "old"},
        {"inverterId": "other"},
    ]:
        assert not (await ex.dispatch("set_inverter_setting", payload | change))["ok"]
    for missing in ("inverterId", "protocolNumber", "deviceType"):
        assert not (
            await ex.dispatch(
                "set_inverter_setting", {k: v for k, v in payload.items() if k != missing}
            )
        )["ok"]
    assert not session.writes
    for _ in range(2):
        assert (await ex.dispatch("set_inverter_setting", payload))["readBack"] == value
    assert session.writes == [(address, value)]
    session.read_only = {address}
    result = await ex.dispatch(
        "set_inverter_setting", payload | {"value": 1 if address != 609 else 0}
    )
    assert not result["ok"] and result["readBack"] == value


@pytest.mark.parametrize(
    "protocol,words",
    [
        (3, [0, 0, 23]),
        (5, [0, 0, 23]),
        (11, [0, 0, 23]),
        (4, [0, 0]),
        (6, [2, 0, 23]),
        (4, [0, 0, 24]),
        (6, [0, 65535, 23]),
    ],
)
async def test_op2_absent_or_invalid_on_this_map(protocol, words):
    session = FakeLink({184: protocol, **dict(enumerate(words, 609)), 678: 1})
    session.identity = DeviceIdentity(protocol, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert "op2OutputA11" not in settings
    if protocol != 11:
        assert settings["buzzerModeA11"] == 1
    payload = {
        "setting": "op2OutputA11",
        "value": 1,
        "inverterId": "inv",
        "protocolNumber": protocol,
        "deviceType": 0x8401,
    }
    assert not (await ex.dispatch("set_inverter_setting", payload))["ok"]
    assert not session.writes


async def test_op2_needs_matching_handshake_and_a_successful_pre_read():
    class MissingBlock(FakeLink):
        async def read_registers(self, address, count, timeout_s=5.0):
            if address == 609:
                raise TransactionFailed("OP2 unavailable")
            return await super().read_registers(address, count, timeout_s)

    session = MissingBlock({184: 4, 678: 1})
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )
    payload = {
        "setting": "op2OutputA11",
        "value": 1,
        "inverterId": "inv",
        "protocolNumber": 4,
        "deviceType": 0x8401,
    }
    assert not (await ex.dispatch("set_inverter_setting", payload))["ok"]
    session.identity = DeviceIdentity(4, 0x8401, "unit", "test")
    assert (await ex.dispatch("read_inverter_settings", {}))["settings"] == {"buzzerModeA11": 1}
    with pytest.raises(TransactionFailed):
        await ex.dispatch("set_inverter_setting", payload)
    assert not session.writes


@pytest.mark.parametrize(
    "address,key,low,high,maps",
    [
        (608, "op2OverloadWarningA11", 10, 100, (4, 6)),
        (677, "acInputRangeA11", 0, 2, (3, 4, 5, 6)),
        (682, "overloadRestartA11", 0, 1, (3, 4, 5, 6)),
        (683, "overTempRestartA11", 0, 1, (3, 4, 5, 6)),
        (684, "overloadBypassA11", 0, 1, (3, 4, 5, 6)),
        (689, "dryContactModeA11", 0, 1, (3, 4, 5, 6)),
        (690, "autoMainsOutputA11", 0, 1, (3, 4, 5, 6)),
    ],
)
@pytest.mark.parametrize("protocol", [1, 2, 3, 4, 5, 6, 11])
async def test_manual_a11_range_and_identity(address, key, low, high, maps, protocol):
    session = FakeLink({184: protocol, address: low, 678: 1})
    session.identity = DeviceIdentity(protocol, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )
    payload = {
        "inverterId": "inv",
        "protocolNumber": protocol,
        "deviceType": 0x8401,
        "setting": key,
        "value": high,
    }
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]

    async def refused(change):
        assert not (await ex.dispatch("set_inverter_setting", payload | change))["ok"]
        assert not session.writes

    if protocol not in maps:
        assert key not in settings
        await refused({})
        return
    assert settings[key] == low
    if address >= 682:
        await refused({})
        payload["firmware"] = "test"
    for value in (low - 1, high + 1, low + 0.5, str(low), True):
        await refused({"value": value})
    for change in (
        {"deviceType": 0},
        {"deviceType": None},
        {"deviceType": 65535},
        {"protocolNumber": 3 if protocol != 3 else 4},
        {"deviceType": 0x7803},
        {"protocolNumber": None},
        {"inverterId": "another"},
        {"firmware": "other"},
    ):
        await refused(change)
    for raw in (low - 1, high + 1, 65535, None):
        session.registers[address] = raw
        await refused({})
        assert key not in (await ex.dispatch("read_inverter_settings", {}))["settings"]
    session.registers[address] = low
    for value in [high, high, low]:
        result = await ex.dispatch("set_inverter_setting", payload | {"value": value})
        assert result["ok"] and result["readBack"] == value
    assert session.writes == [(address, high), (address, low)]
    session.read_only = {address}
    result = await ex.dispatch("set_inverter_setting", payload)
    assert not result["ok"] and result["readBack"] == low


@pytest.mark.parametrize(
    "missing,key,other",
    [
        (608, "op2OverloadWarningA11", "acInputRangeA11"),
        (677, "acInputRangeA11", "op2OverloadWarningA11"),
        (682, "overloadRestartA11", "overTempRestartA11"),
        (683, "overTempRestartA11", "overloadBypassA11"),
        (684, "overloadBypassA11", "dryContactModeA11"),
        (689, "dryContactModeA11", "autoMainsOutputA11"),
        (690, "autoMainsOutputA11", "overloadRestartA11"),
    ],
)
async def test_optional_a11_registers_read_independently(missing, key, other):
    class MissingWord(FakeLink):
        async def read_registers(self, address, count, timeout_s=5.0):
            if address <= missing < address + count:
                raise TransactionFailed("unsupported")
            return await super().read_registers(address, count, timeout_s)

    session = MissingWord(
        {
            184: 4,
            682: 1,
            683: 1,
            684: 1,
            689: 1,
            690: 1,
            608: 80,
            677: 1,
            678: 1,
            609: 1,
            610: 6,
            611: 23,
        }
    )
    session.identity = DeviceIdentity(4, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert other in settings and settings["buzzerModeA11"] == settings["op2OutputA11"] == 1
    assert key not in settings
    payload = {
        "inverterId": "inv",
        "protocolNumber": 4,
        "deviceType": 0x8401,
        "setting": key,
        "value": 40 if missing == 608 else 0,
        "firmware": "test",
    }
    with pytest.raises(TransactionFailed):
        await ex.dispatch("set_inverter_setting", payload)
    assert not session.writes


@pytest.mark.parametrize("protocol", [1, 2, 3, 4, 5, 6, 11])
@pytest.mark.parametrize(
    "key,address,start,target,prior,word,invalid,invalid_word",
    [
        ("outputVoltageA11", 606, 220, 230, 2200, 2300, 225, 2250),
        ("outputVoltageA11", 606, 230, 240, 2300, 2400, 200, 2000),
        ("outputFrequencyA11", 607, 50, 60, 5000, 6000, 55, 5500),
        ("bulkTimeA11", 639, 0, 900, 0, 900, 901, 901),
        # Com A11 battery rows (D-2304).
        ("maxDischargeCurrentA11", 642, 0, 500, 0, 500, 501, 501),
        ("equalizationEnabledA11", 651, 0, 1, 0, 1, 2, 2),
        ("equalizationMinutesA11", 653, 60, 900, 60, 900, 901, 901),
        ("equalizationTimeoutA11", 654, 120, 0, 120, 0, 901, 901),
        ("equalizationIntervalA11", 655, 30, 1, 30, 1, 0, 0),
        ("lithiumAutoActivationA11", 858, 0, 1, 0, 1, 2, 2),
    ],
)
async def test_a11_rating_or_timer(
    protocol, key, address, start, target, prior, word, invalid, invalid_word
):
    session = FakeLink({184: protocol, address: prior})
    session.identity = DeviceIdentity(protocol, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )
    payload = {
        "inverterId": "inv",
        "setting": key,
        "protocolNumber": protocol,
        "deviceType": 0x8401,
        "value": target,
    }

    async def send(change):
        return await ex.dispatch("set_inverter_setting", payload | change)

    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert not (await send({}))["ok"]
    payload["firmware"] = "test"
    if protocol not in (3, 4, 5, 6):
        assert key not in settings
        assert not (await send({}))["ok"]
        assert not session.writes
        return
    assert settings[key] == start
    for value in (target - 0.001, invalid, True, str(target), word if word != target else -1):
        assert not (await send({"value": value}))["ok"]
    for bad in (invalid_word, None):
        session.registers[address] = bad
        assert not (await send({}))["ok"]
        assert key not in (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert not session.writes
    session.registers[address] = prior
    for value in (target, target, start):
        result = await send({"value": value})
        assert result["ok"] and result["readBack"] == value
    assert session.writes == [(address, word), (address, prior)]


@pytest.mark.parametrize(
    "key,address,maximum",
    [
        ("overloadRestartP1", 308, 1),
        ("overTempRestartP1", 309, 1),
        ("overloadBypassP1", 310, 1),
        ("acInputRangeP1", 302, 2),
        ("buzzerModeP1", 303, 3),
        ("autoMainsOutputP1", 338, 1),
    ],
)
async def test_p1_control_requires_observed_identity_and_preimage(key, address, maximum):
    link = FakeLink(
        {
            184: 1,
            address: 1,
            171: 0x3501,
            **dict(enumerate([13109, 12337, 24385, 13874, 13616, 13106, 12918, 12544], 626)),
        }
    )
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )
    payload = {
        "inverterId": "inv",
        "setting": key,
        "value": 0,
        "protocolNumber": 1,
        "deviceType": 0x3501,
        "firmware": "3501_A6250322v1",
    }

    async def send(**change):
        return await ex.dispatch("set_inverter_setting", payload | change)

    for number, device, fw in [
        (11, 0x3501, payload["firmware"]),
        (1, 0x3501, ""),
        (1, 0x3501, "3501_A6260601v1"),
        (1, 0x3501, "3501_A6250322v1 "),
        (1, 0x3502, payload["firmware"]),
    ]:
        link.registers[184] = number
        link.identity = DeviceIdentity(number, device, "unit", fw)
        assert key not in (await ex.dispatch("read_inverter_settings", {}))["settings"]
        assert not (await send())["ok"]
        assert not (await send(protocolNumber=number, deviceType=device, firmware=fw))["ok"]
    link.identity = DeviceIdentity(1, 0x3501, "unit", payload["firmware"])
    for bad in [None, False, maximum + 1, 65535]:
        link.registers[address] = bad
        assert not (await send())["ok"]
    link.registers[address] = 1
    for bad in [None, True, maximum + 1, -1, 0.1]:
        assert not (await send(value=bad))["ok"]
    link.registers[626] = 0
    assert not (await send())["ok"]
    link.registers[626] = 13109
    assert not (await send(firmware=None))["ok"]
    assert not link.writes
    assert (await ex.dispatch("read_inverter_settings", {}))["settings"][key] == 1
    for value in [0, 0, *range(1, maximum + 1)]:
        result = await send(value=value)
        assert result["ok"] and result["readBack"] == value
    assert link.writes == [(address, value) for value in range(maximum + 1)]


@pytest.mark.parametrize(
    "key,address,maximum",
    [
        ("acInputRangeP2", 302, 2),
        ("buzzerModeP2", 303, 3),
        ("powerSavingP2", 307, 1),
        ("overloadRestartP2", 308, 1),
        ("overTempRestartP2", 309, 1),
        ("overloadBypassP2", 310, 1),
    ],
)
async def test_p2_control_requires_observed_identity_and_preimage(key, address, maximum):
    link = FakeLink(
        {
            184: 2,
            address: 1,
            171: 0x2300,
            **dict(enumerate([12851, 12336, 24386, 12338, 13616, 13362, 13936, 12544], 626)),
        }
    )
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )
    payload = {
        "inverterId": "inv",
        "setting": key,
        "value": 0,
        "protocolNumber": 2,
        "deviceType": 0x2300,
        "firmware": "2300_B0250426p1",
    }

    async def send(**change):
        return await ex.dispatch("set_inverter_setting", payload | change)

    for number, device, fw in [
        (11, 0x2300, payload["firmware"]),
        (2, 0x2300, ""),
        (2, 0x2300, "2300_B0250426p2"),
        (2, 0x2300, "2300_B0250426p1 "),
        (2, 0x2301, payload["firmware"]),
    ]:
        link.registers[184] = number
        link.identity = DeviceIdentity(number, device, "unit", fw)
        assert key not in (await ex.dispatch("read_inverter_settings", {}))["settings"]
        assert not (await send())["ok"]
        assert not (await send(protocolNumber=number, deviceType=device, firmware=fw))["ok"]
    link.identity = DeviceIdentity(2, 0x2300, "unit", payload["firmware"])
    for bad in [None, False, maximum + 1, 65535]:
        link.registers[address] = bad
        assert not (await send())["ok"]
    link.registers[address] = 1
    for bad in [None, True, maximum + 1, -1, 0.1]:
        assert not (await send(value=bad))["ok"]
    link.registers[626] = 0
    assert not (await send())["ok"]
    link.registers[626] = 12851
    assert not (await send(firmware=None))["ok"]
    assert not link.writes
    assert (await ex.dispatch("read_inverter_settings", {}))["settings"][key] == 1
    for value in [0, 0, *range(1, maximum + 1)]:
        result = await send(value=value)
        assert result["ok"] and result["readBack"] == value
    assert link.writes == [(address, value) for value in range(maximum + 1)]


@pytest.mark.parametrize("protocol", [3, 4, 5, 6])
@pytest.mark.parametrize("group,base,limit", [("Output", 602, 3), ("Charge", 633, 4)])
async def test_manual_secondary_window(protocol, group, base, limit):
    link = FakeLink({184: protocol, 171: 0x8401, base: 0, base + 1: 830, base + 2: 1715})
    link.identity = DeviceIdentity(protocol, 0x8401, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )

    async def send(field, value, **override):
        return await ex.dispatch(
            "set_inverter_setting",
            dict(
                inverterId="inv",
                protocolNumber=protocol,
                deviceType=0x8401,
                setting=f"secondary{group}{field}A11",
                value=value,
                expectedMode=0,
                expectedStart=830,
                expectedEnd=1715,
            )
            | override,
        )

    for bad in [60, 1260, 2400, -1, True, 12.1, "900", float("inf"), float("nan")]:
        assert not (await send("Start", bad))["ok"]
    for bad in [None, 831, False, 830.0]:
        assert not (await send("Mode", 1, expectedStart=bad))["ok"]
    assert not (await send("Mode", 1, expectedMode=0.0))["ok"]
    assert not (await send("Mode", 1, expectedEnd=1715.0))["ok"]
    assert not (await send("Mode", limit + 1))["ok"]
    link.registers[171] = 0x8402
    assert not (await send("Mode", 1))["ok"]
    link.registers[171] = 0x8401
    assert not link.writes
    assert (await send("Start", 900.0))["readBack"] == 900
    assert not (await send("End", 1800))["ok"]
    assert (await send("End", 1800, expectedStart=900))["readBack"] == 1800
    assert (await send("Mode", float(limit), expectedStart=900, expectedEnd=1800))[
        "readBack"
    ] == limit
    # An hour changes while the mode is on. The mode stays.
    on = dict(expectedMode=limit, expectedStart=900, expectedEnd=1800)
    assert not (await send("Start", 1800, **on))["ok"]
    assert not (await send("End", 900, **on))["ok"]
    assert (await send("Start", 845, **on))["readBack"] == 845
    assert (await send("Start", 900, **on | {"expectedStart": 845}))["readBack"] == 900
    assert link.registers[base] == limit
    assert link.writes == [
        (base + 1, 900),
        (base + 2, 1800),
        (base, limit),
        (base + 1, 845),
        (base + 1, 900),
    ]
    # The app opens the hours only for a host that says so.
    assert (await ex.dispatch("read_inverter_settings", {}))["hoursWhileOn"] is True
    assert all(type(value) is int for _, value in link.writes)
    # An empty window (start = end) cannot be switched on.
    link.registers.update({base: 1, base + 2: 900})
    assert (await send("Mode", 0, expectedMode=1, expectedStart=900, expectedEnd=900))["ok"]
    assert not (await send("Mode", 1, expectedStart=900, expectedEnd=900))["ok"]


@pytest.mark.parametrize("protocol", [3, 4, 5, 6])
@pytest.mark.parametrize("group,base,mode", [("Output", 602, 1), ("Charge", 633, 2)])
async def test_an_overnight_secondary_window_turns_off_and_on_again(protocol, group, base, mode):
    # real-1 (protocol 4, 0x8401) holds both windows 23:00-07:00 switched on,
    # and its inverter accepts them. A window whose start is after its end
    # crosses midnight; once switched off it must switch on again.
    link = FakeLink({184: protocol, 171: 0x8401, base: mode, base + 1: 2300, base + 2: 700})
    link.identity = DeviceIdentity(protocol, 0x8401, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )

    async def send(value, expected_mode):
        return await ex.dispatch(
            "set_inverter_setting",
            dict(
                inverterId="inv",
                protocolNumber=protocol,
                deviceType=0x8401,
                setting=f"secondary{group}ModeA11",
                value=value,
                expectedMode=expected_mode,
                expectedStart=2300,
                expectedEnd=700,
            ),
        )

    assert (await send(0, mode))["readBack"] == 0
    assert (await send(mode, 0))["readBack"] == mode
    assert link.writes == [(base, 0), (base, mode)]


async def test_secondary_window_rejects_changed_sibling_after_write():
    class Changed(FakeLink):
        async def write_register(self, address, value, timeout_s=5.0):
            await super().write_register(address, value, timeout_s=timeout_s)
            self.registers[604] = 2300

    link = Changed({184: 4, 171: 0x8401, 602: 0, 603: 800, 604: 1600})
    link.identity = DeviceIdentity(4, 0x8401, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )
    result = await ex.dispatch(
        "set_inverter_setting",
        dict(
            inverterId="inv",
            protocolNumber=4,
            deviceType=0x8401,
            setting="secondaryOutputModeA11",
            value=1,
            expectedMode=0,
            expectedStart=800,
            expectedEnd=1600,
        ),
    )
    assert link.writes == [(602, 1)]
    assert not result["ok"] and result["readBack"] is None


@pytest.mark.parametrize(
    "key,address,value,raw,invalid,other",
    [
        ("outputVoltageP1", 320, 240.0, 2400, 225, 321),
        ("outputFrequencyP1", 321, 60, 6000, 55, 320),
    ],
)
@pytest.mark.parametrize(
    "protocol,device,firmware", [(1, 0x3501, "3501_A6250322v1"), (2, 0x2300, "2300_B0250426p1")]
)
async def test_classic_rating_checks_standby_last_and_verifies_the_pair(
    key, address, value, raw, invalid, other, protocol, device, firmware
):
    key = key.replace("P1", f"P{protocol}")
    fw = firmware.encode() + bytes(1)

    class RatingLink(FakeLink):
        disturb = False
        drop_ack = False
        reads = []

        async def read_registers(self, address, count, timeout_s=5.0):
            self.reads.append((address, count))
            return await super().read_registers(address, count, timeout_s)

        async def write_register(self, address, value, timeout_s=5.0):
            assert self.reads[-1] == (201, 1)
            assert type(value) is int
            await super().write_register(address, value, timeout_s)
            if self.disturb:
                self.registers[other] = 2300 if other == 320 else 6000
            if self.drop_ack:
                raise TimeoutError()
            return value

    registers = {
        184: protocol,
        171: device,
        201: 1,
        320: 2200,
        321: 5000,
        **dict(enumerate([int.from_bytes(fw[i : i + 2], "big") for i in range(0, 16, 2)], 626)),
    }
    link = RatingLink(registers)
    link.identity = DeviceIdentity(protocol, device, "unit", firmware)
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )

    async def send(**change):
        return await ex.dispatch(
            "set_inverter_setting",
            dict(
                inverterId="inv",
                protocolNumber=protocol,
                deviceType=device,
                firmware=firmware,
                setting=key,
                value=value,
            )
            | change,
        )

    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert (
        settings[f"outputVoltageP{protocol}"] == 220
        and settings[f"outputFrequencyP{protocol}"] == 50
    )
    for bad in [invalid, raw, 1.5, True, str(value), None]:
        assert not (await send(value=bad))["ok"]
    for change in [
        dict(protocolNumber=11),
        dict(deviceType=0x3700),
        dict(firmware="3501_A6250322v1 "),
    ]:
        assert not (await send(**change))["ok"]
    for reg, wrong in [
        (626, 0),
        (171, 0x3700),
        (184, 11),
        (201, 0),
        (201, 2),
        (201, True),
        (201, None),
        (320, 2250),
        (321, 5500),
        (other, None),
    ]:
        link.registers[reg] = wrong
        assert not (await send())["ok"]
        if reg in (320, 321):
            assert key not in (await ex.dispatch("read_inverter_settings", {}))["settings"]
        link.registers[reg] = registers[reg]
    assert not link.writes
    link.drop_ack = True
    assert (await send())["readBack"] == value
    assert (await send())["ok"]
    assert link.writes == [(address, raw)]
    link.registers.update(registers)
    link.disturb = True
    assert not (await send())["ok"]
    assert link.writes == [(address, raw)] * 2


def test_p1_ratings_are_independent_of_the_battery_pack():
    assert not any(s.is_measured_pack_setpoint for s in P1_RATINGS)


async def test_p1_bulk_verifies_user_mode_time_and_readback():
    class BulkLink(FakeLink):
        last_read = None
        disturb = False

        async def read_registers(self, address, count, timeout_s=5.0):
            self.last_read = (address, count)
            return await super().read_registers(address, count, timeout_s)

        async def write_register(self, address, value, timeout_s=5.0):
            assert self.last_read == (322, 1)
            await super().write_register(address, value, timeout_s)
            if self.disturb:
                self.registers[322] = 1
            return value

    link = BulkLink(
        {
            184: 1,
            171: 0x3501,
            322: 2,
            330: 0,
            **dict(enumerate([13109, 12337, 24385, 13874, 13616, 13106, 12918, 12544], 626)),
        }
    )
    link.identity = DeviceIdentity(1, 0x3501, "unit", "3501_A6250322v1")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )

    async def send(value):
        return await ex.dispatch(
            "set_inverter_setting",
            dict(
                inverterId="inv",
                protocolNumber=1,
                deviceType=0x3501,
                firmware="3501_A6250322v1",
                setting="bulkTimeP1",
                value=value,
            ),
        )

    for value in [True, 1, 4, 6, 899, 901, 5.1]:
        assert not (await send(value))["ok"]
    for reg, bad in [(322, 1), (322, 6), (322, None), (330, 6), (330, 65535), (626, 0)]:
        old = link.registers[reg]
        link.registers[reg] = bad
        assert not (await send(5))["ok"]
        link.registers[reg] = old
    assert not link.writes
    result = await ex.dispatch("read_inverter_settings", {})
    assert result["batteryTypeRaw"] == 2 and result["settings"]["bulkTimeP1"] == 0
    for value in [5.0, 900, 0]:
        assert (await send(value))["readBack"] == value
    link.disturb = True
    assert not (await send(10))["ok"]
    assert link.writes == [(330, 5), (330, 900), (330, 0), (330, 10)]


async def test_p1_bulk_fallback_requires_user_not_standby():
    from custom_components.svitgrid.eybond_at.smg_settings import P1_BULK

    link = FakeLink({322: 2, 330: 0})
    executor = SmgSettingsExecutor(link=link, protocol_number=1, nominal_pack_voltage=24)
    executor.settings.append(P1_BULK)
    refusal = await executor.apply("bulkTimeP1", 5)
    assert not refusal.ok and "USER" in refusal.message
    assert not link.writes


@pytest.mark.parametrize(
    "group,mode,start,limit", [("Output", 318, 345, 2), ("Charge", 319, 347, 4)]
)
async def test_p2_window_checks_live_firmware_and_split_words(group, mode, start, limit):
    class Link(FakeLink):
        drift = False

        async def write_register(self, address, value, *, timeout_s):
            await super().write_register(address, value, timeout_s=timeout_s)
            if self.drift:
                self.registers[start + 1] = 1830

    link = Link(
        {
            184: 2,
            171: 0x2300,
            mode: 0,
            start: 830,
            start + 1: 1715,
            **dict(enumerate([12851, 12336, 24386, 12338, 13616, 13362, 13936, 12544], 626)),
        }
    )
    firmware = "2300_B0250426p1"
    link.identity = DeviceIdentity(2, 0x2300, "unit", firmware)
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )

    async def send(field, value, **overrides):
        return await ex.dispatch(
            "set_inverter_setting",
            dict(
                inverterId="inv",
                protocolNumber=2,
                deviceType=0x2300,
                firmware=firmware,
                setting=f"secondary{group}{field}P2",
                value=value,
                expectedMode=0,
                expectedStart=830,
                expectedEnd=1715,
            )
            | overrides,
        )

    for bad in [60, 1260, 2400, True, 12.1]:
        assert not (await send("End", bad))["ok"]
    for change in [
        dict(expectedStart=831),
        dict(expectedMode=False),
        dict(expectedEnd=1715.0),
        dict(firmware="other"),
    ]:
        assert not (await send("Mode", 1, **change))["ok"]
    link.registers[626] = 0
    assert not (await send("Mode", 1))["ok"]
    link.registers[626] = 12851
    for bad in range(limit + 1, 6):
        assert not (await send("Mode", bad))["ok"]
    assert not link.writes
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert settings[f"secondary{group}StartP2"] == 830
    assert (await send("Start", 900.0))["readBack"] == 900
    assert (await send("End", 1800, expectedStart=900))["readBack"] == 1800
    assert (await send("Mode", limit, expectedStart=900, expectedEnd=1800))["readBack"] == limit
    assert not (await send("End", 1900, expectedMode=limit, expectedStart=900, expectedEnd=1800))[
        "ok"
    ]
    assert link.writes == [(start, 900), (start + 1, 1800), (mode, limit)]
    for end in [830, 600]:
        link.registers.update({mode: 4, start: 830, start + 1: end})
        assert (await send("Mode", 0, expectedMode=4, expectedEnd=end))["ok"]
        assert not (await send("Mode", 1, expectedEnd=end))["ok"]
    link.registers[start + 1] = 1715
    link.drift = True
    assert not (await send("Mode", 1))["ok"]


_P1_WORDS = dict(enumerate([13109, 12337, 24385, 13874, 13616, 13106, 12918, 12544], 626))
_P2_WORDS = dict(enumerate([12851, 12336, 24386, 12338, 13616, 13362, 13936, 12544], 626))
_P11_WORDS = dict(enumerate([0x3738, 0x3033, 0x5F41, 0x3632, 0x3630, 0x3132, 0x3676, 0x3100], 626))


# D-2304, R-104: output and charger priority on the identities a public
# source covers. The other words stay read only.
@pytest.mark.parametrize(
    "protocol,device,firmware,words,key,address,codes",
    [
        (1, 0x3501, "3501_A6250322v1", _P1_WORDS, "outputPriorityP1", 301, range(0, 5)),
        (1, 0x3501, "3501_A6250322v1", _P1_WORDS, "chargerPriorityP1", 331, range(1, 4)),
        (2, 0x2300, "2300_B0250426p1", _P2_WORDS, "outputPriorityP2", 301, range(1, 5)),
        (2, 0x2300, "2300_B0250426p1", _P2_WORDS, "chargerPriorityP2", 331, range(1, 5)),
        (4, 0x8401, None, {}, "outputPriorityA11", 601, range(1, 4)),
        (4, 0x8401, None, {}, "chargerPriorityA11", 632, range(1, 5)),
        (11, 0x7803, "7803_A6260126v1", _P11_WORDS, "outputPriorityP11", 301, range(0, 5)),
        (11, 0x7803, "7803_A6260126v1", _P11_WORDS, "chargerPriorityP11", 331, range(1, 4)),
    ],
)
async def test_primary_priority_needs_its_identity_and_reads_back(
    protocol, device, firmware, words, key, address, codes
):
    link = FakeLink({184: protocol, 171: device, address: codes[0], **words})
    link.identity = DeviceIdentity(protocol, device, "unit", firmware or "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )
    identity = dict(inverterId="inv", protocolNumber=protocol, deviceType=device)
    if firmware:
        identity["firmware"] = firmware

    async def send(value, **overrides):
        return await ex.dispatch(
            "set_inverter_setting", identity | dict(setting=key, value=value) | overrides
        )

    settings = (await ex.dispatch("read_inverter_settings", {"includeDisplayModes": True}))[
        "settings"
    ]
    assert settings[key] == codes[0]
    for bad in [codes[0] - 1, codes[-1] + 1, True, 1.5]:
        assert not (await send(bad))["ok"]
    if firmware:
        assert not (await send(codes[-1], firmware="other"))["ok"]
    assert not (await send(codes[-1], deviceType=device + 1))["ok"]
    assert not link.writes
    result = await send(codes[-1])
    assert result["ok"] and result["readBack"] == codes[-1]
    assert link.writes == [(address, codes[-1])]
    # A word outside the sourced codes is not a baseline to write from.
    link.registers[address] = 9
    assert not (await send(codes[0]))["ok"]
    assert link.writes == [(address, codes[-1])]


@pytest.mark.parametrize(
    "protocol,device,words,key",
    [
        (1, 0x3501, {**_P1_WORDS, 626: 0}, "outputPriorityP1"),
        (2, 0x2300, {**_P2_WORDS, 633: 0}, "chargerPriorityP2"),
        (11, 0x7804, _P11_WORDS, "outputPriorityP11"),
        (11, 0x7801, _P11_WORDS, "chargerPriorityP11"),
    ],
)
async def test_primary_priority_stays_read_only_without_a_source(protocol, device, words, key):
    link = FakeLink({184: protocol, 171: device, 301: 2, 331: 2, **words})
    link.identity = DeviceIdentity(protocol, device, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )
    settings = (await ex.dispatch("read_inverter_settings", {"includeDisplayModes": True}))[
        "settings"
    ]
    assert key not in settings
    result = await ex.dispatch(
        "set_inverter_setting",
        dict(inverterId="inv", protocolNumber=protocol, deviceType=device, setting=key, value=2),
    )
    assert not result["ok"]
    assert not link.writes


@pytest.mark.parametrize("protocol", [1, 2, 3, 4, 5, 6, 11])
async def test_soc_thresholds_need_650_below_647(protocol):
    """D-2304: 647 and 648 on protocols 3 to 6, with 650 read-only."""
    # 649 is absent: protocols 3 and 5 do not define it.
    session = FakeLink({184: protocol, 647: 30, 648: 90, 650: 20})
    session.identity = DeviceIdentity(protocol, 0x8401, "unit", "test")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv"
    )

    async def send(key, value):
        return await ex.dispatch(
            "set_inverter_setting", {"inverterId": "inv", "setting": key, "value": value}
        )

    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    if protocol not in (3, 4, 5, 6):
        assert "socBackToUtility" not in settings
        assert not (await send("socBackToUtility", 40))["ok"]
        assert not session.writes
        return
    assert settings["socBackToUtility"] == 30
    assert settings["socBackToBattery"] == 90
    assert settings["socLowDcCutoff"] == 20
    for key, value in (
        ("socBackToUtility", 20),
        ("socBackToUtility", 35.5),
        ("socBackToBattery", 101),
        ("socLowDcCutoff", 5),
    ):
        assert not (await send(key, value))["ok"], (key, value)
    assert not session.writes
    assert (await send("socBackToUtility", 40))["readBack"] == 40
    assert (await send("socBackToBattery", 95))["readBack"] == 95
    assert session.writes == [(647, 40), (648, 95)]
    del session.registers[650]
    assert not (await send("socBackToUtility", 35))["ok"]
    assert session.writes == [(647, 40), (648, 95)]
    # No rule orders 647 before 648 (owner decision, 2026-12-19).
    assert (await send("socBackToBattery", 25))["readBack"] == 25
    assert session.writes[-1] == (648, 25)


def _firmware_words(firmware: str) -> dict[int, int]:
    raw = firmware.encode() + bytes(1)
    return dict(enumerate([int.from_bytes(raw[i : i + 2], "big") for i in range(0, 16, 2)], 626))


# D-2304: words that keep every relation of each variant, on a USER battery.
_BATTERY_CASES = {
    1: (
        DeviceIdentity(1, 0x3501, "unit", "3501_A6250322v1"),
        {
            171: 0x3501,
            **_firmware_words("3501_A6250322v1"),
            **dict(
                zip(
                    [322, 313, 323, 324, 325, 326, 327, 329, 332, 333, 334, 335, 336, 337, 339],
                    [2, 0, 320, 282, 270, 0, 230, 210, 600, 300, 292, 60, 120, 30, 0],
                    strict=True,
                )
            ),
            341: 20,
            342: 95,
            343: 10,
            351: 0,
            644: 2,
        },
        24,
    ),
    2: (
        DeviceIdentity(2, 0x2300, "unit", "2300_B0250426p1"),
        {
            171: 0x2300,
            **_firmware_words("2300_B0250426p1"),
            **dict(
                zip(
                    [322, 313, 323, 324, 325, 326, 327, 329, 330, 332, 333, 334, 335, 336, 337],
                    [2, 0, 640, 564, 540, 0, 460, 420, 0, 600, 300, 584, 60, 120, 30],
                    strict=True,
                )
            ),
            338: 0,
            341: 30,
            342: 95,
            343: 20,
            344: 1000,
            351: 0,
            643: 5500,
            644: 4,
        },
        48,
    ),
    11: (
        DeviceIdentity(11, 0x7801, "unit", ""),
        {
            171: 0x7801,
            322: 2,
            302: 0,
            308: 0,
            309: 0,
            310: 0,
            324: 284,
            326: 0,
            327: 230,
            329: 210,
            330: 0,
            338: 0,
            339: 0,
            343: 20,
            344: 15,
            351: 0,
            352: 220,
            353: 50,
            354: 1,
            644: 2,
        },
        24,
    ),
}
# D-2304 batch 4: the other pack of P1 and P2, and Com A11 on a P4 0x8003.
_BATTERY_CASES[(1, 48)] = (
    _BATTERY_CASES[1][0],
    {**_BATTERY_CASES[1][1], 323: 640, 324: 564, 325: 540, 327: 460, 329: 420, 334: 584, 644: 4},
    48,
)
_BATTERY_CASES[(2, 24)] = (
    _BATTERY_CASES[2][0],
    {**_BATTERY_CASES[2][1], 323: 320, 324: 282, 325: 270, 327: 230, 329: 210, 334: 292, 644: 2},
    24,
)
_A11_WORDS = {
    630: 2, 631: 630, 637: 564, 638: 540, 640: 1000, 641: 800, 643: 0, 644: 460,
    645: 440, 646: 420, 647: 20, 648: 95, 649: 15, 650: 10, 652: 584,
}  # fmt: skip
_BATTERY_CASES[4] = (DeviceIdentity(4, 0x8003, "unit", ""), {171: 0x8003, **_A11_WORDS}, 48)


@pytest.mark.parametrize(
    "protocol,key,address,value,raw,bad_value,relation_value,user_only",
    [
        (1, "socBackToUtilityP1", 341, 25, 25, 51, 9, False),
        (1, "maxChargeVoltageP1", 324, 28.5, 285, 30.1, 26.5, True),
        (1, "equalizationEnabledP1", 313, 1, 1, 2, None, False),
        (2, "maxChargeVoltageP2", 324, 57.0, 570, 62.1, 50.0, True),
        (2, "bulkTimeP2", 330, 10, 10, 7, None, True),
        (11, "op2CutoffSocP11", 344, 12, 12, 31, 25, False),
        (11, "op1CutoffVoltageP11", 352, 21.5, 215, 27.5, 20.5, True),
        # D-2304 batch 4.
        ((1, 48), "maxChargeVoltageP1", 324, 57.0, 570, 62.1, 53.0, True),
        ((1, 48), "backToBatteryVoltageP1", 326, 52.0, 520, 60.1, 55.0, True),
        ((2, 24), "maxChargeVoltageP2", 324, 29.0, 290, 30.1, 26.0, True),
        ((2, 24), "lowVoltageCutoffOnMainsP2", 327, 24.0, 240, 28.7, 27.5, True),
        (2, "autoMainsOutputP2", 338, 1, 1, 2, None, False),
        (2, "pvGridMaxPowerP2", 344, 3000, 3000, 6201, 6000, False),
        (11, "overloadBypassP11", 310, 1, 1, 2, None, False),
        (11, "backToBatteryVoltageP11", 326, 25.0, 250, 29.1, 27.5, True),
        (4, "maxChargeVoltageA11", 637, 57.0, 570, 62.1, 53.0, True),
        (4, "batteryOverVoltageA11", 631, 60.0, 600, 66.1, 57.0, True),
        (4, "backToUtilityVoltageA11", 644, 45.0, 450, 57.3, 44.0, True),
        (4, "op1CutoffVoltageA11", 645, 43.0, 430, 54.1, 41.0, True),
        (4, "lowVoltageCutoffOffGridA11", 646, 41.0, 410, 54.1, 45.0, True),
        (4, "maxMainsChargeCurrentA11", 641, 60, 600, 121, 100, False),
        (4, "op1CutoffSocA11", 649, 18, 18, 31, 20, False),
        (4, "socLowDcCutoffA11", 650, 5, 5, 2, 16, False),
    ],
)
async def test_battery_rows_check_type_relations_and_readback(
    protocol, key, address, value, raw, bad_value, relation_value, user_only
):
    from custom_components.svitgrid.eybond_at.session import WriteRefused

    identity, words, pack = _BATTERY_CASES[protocol]
    protocol = identity.protocol_number
    type_address = 630 if protocol in (3, 4, 5, 6) else 322

    class BatteryLink(FakeLink):
        refuse = False
        drop_ack = False
        disturb = False

        async def write_register(self, address, value, timeout_s=5.0):
            if self.refuse:
                raise WriteRefused(code=3, reason="illegal data value", message="refused")
            await super().write_register(address, value, timeout_s)
            if self.disturb:
                self.registers[type_address] = 6
            if self.drop_ack:
                raise TimeoutError

    link = BatteryLink({184: protocol, **words})
    link.identity = identity
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}),
        inverter_serial="unit",
        inverter_id="inv",
        nominal_pack_voltage=pack,
    )
    target = {
        "inverterId": "inv",
        "protocolNumber": protocol,
        "deviceType": identity.device_type,
        **({"firmware": identity.firmware} if identity.firmware else {}),
        "setting": key,
    }

    async def send(v, **changes):
        return await ex.dispatch("set_inverter_setting", {**target, **changes, "value": v})

    read = await ex.dispatch("read_inverter_settings", {})
    assert read["batteryTypeRaw"] == 2
    row = BATTERY_BY_KEY[key]
    assert read["settings"][key] == row.to_display(link.registers[address])
    # Out of range, off step, wrong identity: nothing reaches the inverter.
    for v in (bad_value, True, None, -1, str(value)):
        assert not (await send(v))["ok"]
    assert not (await send(value, deviceType=0x7804))["ok"]
    if relation_value is not None:
        result = await send(relation_value)
        assert result["message"] == "relation_violated"
    if user_only:
        link.registers[type_address] = 6
        assert (await send(value))["message"].endswith("battery_required")
        link.registers[type_address] = 2
    if row.cells:
        # The rated cell count at 644 must match the pack.
        link.registers[644] = 4 if pack == 24 else 2
        assert (await send(value))["message"] == "cells_mismatch"
        link.registers[644] = pack // 12
    link.registers.pop(address)
    assert not (await send(value))["ok"]
    link.registers[address] = words[address]
    assert not link.writes
    # A Modbus refusal returns at once, with no readback claim.
    link.refuse = True
    result = await send(value)
    assert not result["ok"] and result["refusal"] == "illegal data value"
    link.refuse = False
    # Change, then restore.
    assert (await send(value))["readBack"] == value
    original = words[address]
    assert (await send(row.to_display(original)))["ok"]
    assert link.registers[address] == original
    # A lost reply is reconciled by one readback and never resent.
    link.drop_ack = True
    before = len(link.writes)
    assert (await send(value))["ok"]
    assert len(link.writes) == before + 1
    link.drop_ack = False
    # A battery type that leaves USER under the write fails the confirmation.
    link.registers[address] = original
    if user_only:
        link.disturb = True
        assert not (await send(value))["ok"]


async def test_battery_rows_never_reach_another_pack_or_device():
    identity, words, _ = _BATTERY_CASES[1]
    link = FakeLink({184: 1, **words})
    link.identity = identity
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}),
        inverter_serial="unit",
        inverter_id="inv",
        nominal_pack_voltage=48,
    )
    payload = {
        "inverterId": "inv",
        "protocolNumber": 1,
        "deviceType": 0x3501,
        "firmware": "3501_A6250322v1",
        "setting": "maxChargeVoltageP1",
        "value": 28.5,
    }
    assert not (await ex.dispatch("set_inverter_setting", payload))["ok"]
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert "maxChargeVoltageP1" not in settings and settings["maxChargeCurrentP1"] == 60
    # Only 344 and 351 exist on 0x7803.
    link = FakeLink({184: 11, **_BATTERY_CASES[11][1], 171: 0x7803})
    link.identity = DeviceIdentity(11, 0x7803, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}), inverter_serial="unit", inverter_id="inv"
    )
    base = {"inverterId": "inv", "protocolNumber": 11, "deviceType": 0x7803}
    assert not (
        await ex.dispatch("set_inverter_setting", {**base, "setting": "op2OutputP11", "value": 0})
    )["ok"]
    assert (
        await ex.dispatch(
            "set_inverter_setting", {**base, "setting": "op2CutoffSocP11", "value": 12}
        )
    )["ok"]
    assert link.writes == [(344, 12)]


def _a11_executor(protocol: int, device: int, extra: dict[int, int] | None = None):
    link = FakeLink({184: protocol, 171: device, **_A11_WORDS, **(extra or {})})
    link.identity = DeviceIdentity(protocol, device, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}),
        inverter_serial="unit",
        inverter_id="inv",
        nominal_pack_voltage=48,
    )

    async def send(key, value):
        return await ex.dispatch(
            "set_inverter_setting",
            {
                "inverterId": "inv",
                "protocolNumber": protocol,
                "deviceType": device,
                "setting": key,
                "value": value,
            },
        )

    return ex, link, send


@pytest.mark.parametrize(
    "device,amps",
    [(0x7300, 160), (0x8000, 160), (0x8003, 160), (0x8401, 160), (0x8100, 140), (0x7400, 140)],
)
async def test_a11_charge_current_reaches_160_a_only_on_four_types(device, amps):
    _, link, send = _a11_executor(4, device)
    assert (await send("maxChargeCurrentA11", 150))["ok"] is (amps == 160)
    assert (await send("maxChargeCurrentA11", 161))["ok"] is False


async def test_a11_lib_caps_the_bulk_voltage_at_58_v():
    _, link, send = _a11_executor(4, 0x8003, {630: 8})
    assert (await send("maxChargeVoltageA11", 58.5))["message"] == "battery_type_cap"
    assert not link.writes
    assert (await send("maxChargeVoltageA11", 58.0))["ok"]
    link.registers[630] = 2
    assert (await send("maxChargeVoltageA11", 58.5))["ok"]


async def test_a11_stored_soc_below_3_reads_but_is_never_written():
    ex, link, send = _a11_executor(4, 0x8003, {649: 0, 650: 2})
    settings = (await ex.dispatch("read_inverter_settings", {}))["settings"]
    assert settings["op1CutoffSocA11"] == 0 and settings["socLowDcCutoffA11"] == 2
    assert not (await send("socLowDcCutoffA11", 2))["ok"]
    assert not (await send("socLowDcCutoffA11", 1))["ok"]
    assert (await send("op1CutoffSocA11", 10))["ok"]
    assert (await send("socLowDcCutoffA11", 3))["ok"]


async def test_a11_low_dc_cutoff_goes_back_to_the_0_the_inverter_held():
    # real-1, real-2 and real-7 (protocol 4) hold 650 = 0 %. After a change
    # the owner must be able to put 0 back; 1 and 2 stay refused.
    _, link, send = _a11_executor(4, 0x8401, {647: 50, 648: 51, 649: 15, 650: 0})
    assert (await send("socLowDcCutoffA11", 3))["ok"]
    assert (await send("socLowDcCutoffA11", 0))["ok"]
    assert link.registers[650] == 0
    for bad in (1, 2):
        assert not (await send("socLowDcCutoffA11", bad))["ok"]
    assert link.writes == [(650, 3), (650, 0)]


@pytest.mark.parametrize("protocol", [3, 5])
async def test_a11_p3_and_p5_relate_646_and_650_to_644_and_647(protocol):
    _, _, send = _a11_executor(protocol, 0x7300)
    assert not (await send("op1CutoffVoltageA11", 43.0))["ok"]
    assert (await send("lowVoltageCutoffOffGridA11", 45.0))["ok"]
    assert (await send("lowVoltageCutoffOffGridA11", 46.0))["message"] == "relation_violated"
    assert (await send("socLowDcCutoffA11", 19))["ok"]
    assert (await send("socLowDcCutoffA11", 20))["message"] == "relation_violated"


async def test_a11_ful_643_reads_as_637_minus_half_a_volt():
    _, link, send = _a11_executor(4, 0x8003)
    assert (await send("backToUtilityVoltageA11", 55.8))["ok"]
    assert (await send("backToUtilityVoltageA11", 55.9))["message"] == "relation_violated"
    assert (await send("backToBatteryVoltageA11", 55.8))["message"] == "relation_violated"
    # 643 also stays 0.5 V under 637 (56.4 V): 55.9 V is the top.
    assert (await send("backToBatteryVoltageA11", 56.0))["message"] == "relation_violated"
    assert (await send("backToBatteryVoltageA11", 55.9))["ok"]
    assert (await send("backToBatteryVoltageA11", 0))["ok"]
    assert link.writes[-1] == (643, 0)


# ── An Anenji's rule writes (svitgrid D-3873, executors/smg_rule_write.py) ──


def _rule_executor(overrides: dict[int, int] | None = None):
    session = FakeLink({**_collector_registers(), 322: 8, **(overrides or {})})
    session.identity = DeviceIdentity(11, 0x7803, "unit", "")
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": session}), inverter_serial="unit", inverter_id="inv-1"
    )
    return ex, session


_RULE_ID = {"inverterId": "inv-1", "protocolNumber": 11, "deviceType": 0x7803}


async def test_a_rule_current_is_written_read_back_and_its_prior_reported():
    ex, session = _rule_executor()
    ack = await ex.dispatch(
        "set_battery_charge_current",
        {**_RULE_ID, "setting": "maxChargeCurrent", "batteryChargeCurrentA": 40},
    )
    assert session.registers[332] == 400
    assert ack["settings"] == {"maxChargeCurrent": 40}
    assert ack["prev"] == {"maxChargeCurrent": 60}
    assert ack["prevSmgBatteryChargeCurrentA"] == 60


@pytest.mark.parametrize(
    ("command", "payload", "reason"),
    [
        (
            "set_battery_charge_current",
            {**_RULE_ID, "setting": "socBackToUtility", "batteryChargeCurrentA": 20},
            "setting_not_allowed",
        ),
        (
            "set_battery_charge_current",
            {"inverterId": "inv-1", "setting": "maxChargeCurrent", "batteryChargeCurrentA": 20},
            "identity_required",
        ),
        (
            "set_grid_charge_current",
            {**_RULE_ID, "deviceType": 0x3700, "setting": "maxMainsChargeCurrent", "currentA": 20},
            "identity_mismatch",
        ),
        (
            "set_grid_charge_current",
            {**_RULE_ID, "inverterId": "inv-2", "setting": "maxMainsChargeCurrent", "currentA": 20},
            "identity_mismatch",
        ),
    ],
)
async def test_a_rule_write_outside_its_action_or_unit_writes_nothing(command, payload, reason):
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, session = _rule_executor()
    with pytest.raises(SmgRuleRefused, match=reason):
        await ex.dispatch(command, payload)
    assert session.writes == []


async def test_a_restore_after_a_manual_change_is_superseded():
    ex, session = _rule_executor({332: 550})
    ack = await ex.dispatch(
        "restore_battery_charge_current",
        {
            **_RULE_ID,
            "setting": "maxChargeCurrent",
            "batteryChargeCurrentA": 60,
            "expectedBatteryChargeCurrentA": 40,
        },
    )
    assert ack["skipped"] == "superseded"
    assert session.writes == []


async def test_the_soc_pair_is_written_in_a_safe_order():
    ex, session = _rule_executor()
    soc = {
        **_RULE_ID,
        "backToGridSetting": "socBackToUtility",
        "backToBatterySetting": "socBackToBattery",
    }
    await ex.dispatch(
        "set_smg_soc_thresholds", {**soc, "backToGridSoc": 50, "backToBatterySoc": 60}
    )
    assert [a for a, _ in session.writes] == [342, 341]
    session.writes.clear()
    await ex.dispatch(
        "set_smg_soc_thresholds", {**soc, "backToGridSoc": 16, "backToBatterySoc": 25}
    )
    assert [a for a, _ in session.writes] == [341, 342]


async def test_the_soc_pair_needs_a_lib_battery():
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, session = _rule_executor({322: 2})
    with pytest.raises(SmgRuleRefused, match="battery_not_bms"):
        await ex.dispatch("set_smg_soc_thresholds", {"backToGridSoc": 25, "backToBatterySoc": 40})
    assert session.writes == []


@pytest.mark.parametrize("payload", [{}, _RULE_ID])
async def test_the_soc_pair_refuses_back_to_grid_at_or_below_the_cutoff(payload):
    # The bench unit cuts the battery at 15 % (343), so the unit would never
    # reach a back-to-grid point of 15 % or less. The catalogue's
    # lowDcCutoffBelowBackToUtility constraint refuses it on the block read
    # just before the write, as the cloud's cut-off check does (D-3873).
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, session = _rule_executor()
    soc = {**payload}
    if payload:
        soc |= {"backToGridSetting": "socBackToUtility", "backToBatterySetting": "socBackToBattery"}
    with pytest.raises(SmgRuleRefused, match="lowDcCutoffBelowBackToUtility"):
        await ex.dispatch(
            "set_smg_soc_thresholds", {**soc, "backToGridSoc": 15, "backToBatterySoc": 40}
        )
    assert session.writes == []
    # A cut-off lowered since: the same pair is fine.
    session.registers[343] = 10
    await ex.dispatch(
        "set_smg_soc_thresholds", {**soc, "backToGridSoc": 15, "backToBatterySoc": 40}
    )
    assert session.registers[341] == 15


async def test_the_soc_pair_restore_is_refused_under_a_cutoff_raised_since():
    # The unit would never reach the owner's old back-to-grid point now, so
    # the restore writes nothing and says why.
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, session = _rule_executor({343: 30})
    with pytest.raises(SmgRuleRefused, match="lowDcCutoffBelowBackToUtility"):
        await ex.dispatch(
            "restore_smg_soc_thresholds", {"backToGridSoc": 20, "backToBatterySoc": 40}
        )
    assert session.writes == []


async def test_a_protocol_11_soc_pair_may_put_back_to_grid_above_back_to_battery():
    # No source orders 341 against 342 on protocol 11 (R-105); the owner
    # dropped the rule for single writes and for this action.
    ex, session = _rule_executor()
    soc = {
        **_RULE_ID,
        "backToGridSetting": "socBackToUtility",
        "backToBatterySetting": "socBackToBattery",
    }
    await ex.dispatch(
        "set_smg_soc_thresholds", {**soc, "backToGridSoc": 30, "backToBatterySoc": 20}
    )
    assert (session.registers[341], session.registers[342]) == (30, 20)
    # The island names no identity: the same pair runs there.
    await ex.dispatch("set_smg_soc_thresholds", {"backToGridSoc": 40, "backToBatterySoc": 40})
    assert (session.registers[341], session.registers[342]) == (40, 40)


async def test_the_island_names_values_only_and_the_live_catalogue_picks_the_key():
    ex, session = _rule_executor()
    ack = await ex.dispatch("set_grid_charge_current", {"currentA": 20})
    assert session.registers[333] == 200
    assert ack["prevSmgGridChargeCurrentA"] == 30
    ack = await ex.dispatch("restore_grid_charge_current", {"currentA": 30})
    assert session.registers[333] == 300


# ── Rule writes on protocols 1, 2 and Com A11 (svitgrid D-4097) ─────────────
#
# On these maps the rule keys are D-2304 battery rows. A rule write and its
# restore take the row's manual-edit checks (`_write_battery_row`): identity,
# battery type, pack, relations, one write and a reread.


def _row_rule_executor(case, overrides: dict[int, int] | None = None):
    identity, words, pack = _BATTERY_CASES[case]
    link = FakeLink({184: identity.protocol_number, **words, **(overrides or {})})
    link.identity = identity
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"unit": link}),
        inverter_serial="unit",
        inverter_id="inv",
        nominal_pack_voltage=pack,
    )
    target = {
        "inverterId": "inv",
        "protocolNumber": identity.protocol_number,
        "deviceType": identity.device_type,
        **({"firmware": identity.firmware} if identity.firmware else {}),
    }
    return ex, link, target


async def test_a_protocol_1_rule_current_takes_the_battery_row_checks():
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, link, target = _row_rule_executor(1)
    current = {**target, "setting": "maxChargeCurrentP1"}
    ack = await ex.dispatch("set_battery_charge_current", {**current, "batteryChargeCurrentA": 80})
    assert link.registers[332] == 800
    assert ack["settings"] == {"maxChargeCurrentP1": 80}
    assert ack["prev"] == {"maxChargeCurrentP1": 60}
    assert ack["prevSmgBatteryChargeCurrentA"] == 60
    link.writes.clear()
    # The row's bounds (5 to 100 A) and its relation with the mains current
    # (30 A) refuse before any write.
    for value, reason in ((101, "Invalid battery setting"), (20, "relation_violated")):
        with pytest.raises(SmgRuleRefused, match=reason):
            await ex.dispatch(
                "set_battery_charge_current", {**current, "batteryChargeCurrentA": value}
            )
    assert link.writes == []
    # The restore names what the rule wrote; a manual change since wins.
    restore = {**current, "batteryChargeCurrentA": 60, "expectedBatteryChargeCurrentA": 80}
    link.registers[332] = 700
    assert (await ex.dispatch("restore_battery_charge_current", restore))["skipped"] == "superseded"
    link.registers[332] = 800
    await ex.dispatch("restore_battery_charge_current", restore)
    assert link.registers[332] == 600
    assert link.writes == [(332, 600)]


async def test_a_com_a11_island_rule_writes_640_and_641_through_the_rows():
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, link, _ = _row_rule_executor(4)
    ack = await ex.dispatch("set_grid_charge_current", {"currentA": 60})
    assert link.registers[641] == 600
    assert ack["prevSmgGridChargeCurrentA"] == 80
    ack = await ex.dispatch("set_battery_charge_current", {"batteryChargeCurrentA": 120})
    assert link.registers[640] == 1200
    assert ack["settings"] == {"maxChargeCurrentA11": 120}
    # 0x8003 is a 160 A type; 161 A is outside the row.
    with pytest.raises(SmgRuleRefused):
        await ex.dispatch("set_battery_charge_current", {"batteryChargeCurrentA": 161})
    assert [a for a, _ in link.writes] == [641, 640]


async def test_a_com_a11_soc_pair_needs_a_lib_battery_at_630_and_clears_the_cutoff():
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, link, target = _row_rule_executor(4)
    soc = {
        **target,
        "backToGridSetting": "socBackToUtility",
        "backToBatterySetting": "socBackToBattery",
    }
    # 630 holds 2 (USER): the unit ignores the SOC points.
    with pytest.raises(SmgRuleRefused, match="battery_not_bms"):
        await ex.dispatch(
            "set_smg_soc_thresholds", {**soc, "backToGridSoc": 25, "backToBatterySoc": 40}
        )
    link.registers[630] = 8
    # The low DC cut-off at 650 is 10 %: a back-to-grid point at it is refused.
    with pytest.raises(SmgRuleRefused):
        await ex.dispatch(
            "set_smg_soc_thresholds", {**soc, "backToGridSoc": 10, "backToBatterySoc": 40}
        )
    assert link.writes == []
    ack = await ex.dispatch(
        "set_smg_soc_thresholds", {**soc, "backToGridSoc": 25, "backToBatterySoc": 40}
    )
    assert (link.registers[647], link.registers[648]) == (25, 40)
    assert [a for a, _ in link.writes] == [647, 648]
    assert ack["prevSmgBackToGridSoc"] == 20


async def test_a_protocol_2_soc_pair_takes_the_rows_in_a_safe_order():
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, link, target = _row_rule_executor(2, {322: 8})
    soc = {
        **target,
        "backToGridSetting": "socBackToUtilityP2",
        "backToBatterySetting": "socBackToBatteryP2",
    }
    ack = await ex.dispatch(
        "set_smg_soc_thresholds", {**soc, "backToGridSoc": 40, "backToBatterySoc": 90}
    )
    assert (link.registers[341], link.registers[342]) == (40, 90)
    assert ack["prev"] == {"socBackToUtilityP2": 30, "socBackToBatteryP2": 95}
    assert [a for a, _ in link.writes] == [341, 342]
    # The unit switches on these only with a Lib (BMS) battery type.
    link.registers[322] = 2
    link.writes.clear()
    with pytest.raises(SmgRuleRefused, match="battery_not_bms"):
        await ex.dispatch("set_smg_soc_thresholds", {"backToGridSoc": 35, "backToBatterySoc": 90})
    assert link.writes == []


async def test_a_com_a11_soc_pair_may_put_back_to_grid_above_back_to_battery():
    ex, link, target = _row_rule_executor(4, {630: 8, 650: 0})
    soc = {
        **target,
        "backToGridSetting": "socBackToUtility",
        "backToBatterySetting": "socBackToBattery",
    }
    await ex.dispatch(
        "set_smg_soc_thresholds", {**soc, "backToGridSoc": 30, "backToBatterySoc": 20}
    )
    assert (link.registers[647], link.registers[648]) == (30, 20)


@pytest.mark.parametrize("case", [1, 2])
async def test_a_protocol_1_or_2_soc_pair_keeps_back_to_grid_below_back_to_battery(case):
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, link, target = _row_rule_executor(case, {322: 8})
    suffix = f"P{case}"
    soc = {
        **target,
        "backToGridSetting": f"socBackToUtility{suffix}",
        "backToBatterySetting": f"socBackToBattery{suffix}",
    }
    with pytest.raises(SmgRuleRefused, match="back_to_grid_not_below_back_to_battery"):
        await ex.dispatch(
            "set_smg_soc_thresholds", {**soc, "backToGridSoc": 30, "backToBatterySoc": 20}
        )
    assert link.writes == []


async def test_a_rule_on_an_unevidenced_protocol_1_unit_writes_nothing():
    from custom_components.svitgrid.executors.smg_rule_write import SmgRuleRefused

    ex, link, _ = _row_rule_executor(1, {171: 0x3700})
    link.identity = DeviceIdentity(1, 0x3700, "unit", link.identity.firmware)
    with pytest.raises(SmgRuleRefused, match="no_writable_register"):
        await ex.dispatch("set_battery_charge_current", {"batteryChargeCurrentA": 80})
    assert link.writes == []


# ── Anenji GES48120M250-500P settings on the Sumry/GES map (D-3840) ──────────
#
# Mirrors group 'settings' of `sumry_ges_7530_test.dart` in the monorepo's
# inverter_protocol. The unit refuses every address below 0x7530 with
# exception 02, so nothing here may read register 184. The words are the Dart
# mock's: the PDF defaults 0xA028 = 1, 0xA02E = 2, 0xA089 = 0.

GES_SERIAL = "GES48120SIM0001"


class GesSession:
    """A GES unit behind a collector: refuses reads below 0x7530, takes FC10."""

    def __init__(
        self,
        overrides: dict[int, int] | None = None,
        *,
        refuse_reads_from: int | None = None,
        refuse_writes: int | None = None,
        ignore_writes: bool = False,
        identity: DeviceIdentity | None = None,
    ):
        self.registers = {
            0xC738: 45,
            0xC739: 10,
            0xC768: 220,
            0xA028: 1,
            0xA02E: 2,
            0xA089: 0,
            **(overrides or {}),
        }
        self.refuse_reads_from = refuse_reads_from
        self.refuse_writes = refuse_writes
        self.ignore_writes = ignore_writes
        self.reads: list[tuple[int, int]] = []
        self.writes: list[tuple[int, int]] = []
        self.identity = identity or DeviceIdentity(
            220, 45, GES_SERIAL, "", platform=EybondPlatform.SUMRY_GES
        )

    async def read_registers(self, address, count, timeout_s=5.0):
        self.reads.append((address, count))
        if address < 0x7530:
            raise TransactionRefused(2)
        if self.refuse_reads_from is not None and self.refuse_reads_from <= address < 0xC000:
            raise TransactionRefused(9)
        return [self.registers.get(address + i, 0) for i in range(count)]

    async def write_register(self, address, value, timeout_s=5.0):
        self.writes.append((address, value))
        if self.refuse_writes is not None:
            raise WriteRefused(
                code=self.refuse_writes, reason="device_error", message="write refused"
            )
        if not self.ignore_writes:
            self.registers[address] = value


def _ges_executor(session: GesSession) -> EybondSmgSettingsExecutor:
    return EybondSmgSettingsExecutor(
        hub=FakeHub({GES_SERIAL: session}), inverter_serial=GES_SERIAL, inverter_id="ges-1"
    )


async def _ges_set(session: GesSession, key: str, value) -> dict:
    return await _ges_executor(session).dispatch(
        "set_inverter_setting", {"inverterId": "ges-1", "setting": key, "value": value}
    )


def test_the_ges_catalogue_holds_the_three_settled_rows_only():
    from custom_components.svitgrid.eybond_at.ges_settings import GES_SETTINGS, ges_setting_for

    assert [(s.key, s.address) for s in GES_SETTINGS] == [
        ("gesOutputPriority", 0xA028),
        ("gesChargerPriority", 0xA02E),
        ("gesMaxOnGridPower", 0xA089),
    ]
    by_key = {s.key: s for s in GES_SETTINGS}
    assert by_key["gesOutputPriority"].choices == (0, 1, 2)
    assert by_key["gesChargerPriority"].choices == (0, 1, 2, 3)
    on_grid = by_key["gesMaxOnGridPower"]
    assert on_grid.accepts(15000)
    assert not on_grid.accepts(15050)
    assert not on_grid.accepts(125)
    assert not on_grid.accepts(-50)
    assert not on_grid.accepts(True)
    assert ges_setting_for("gesFeedInEnable") is None
    assert not {0xA088, 0xA038, 0xA039} & {s.address for s in GES_SETTINGS}


async def test_a_ges_read_returns_the_three_registers_without_register_184():
    session = GesSession()
    result = await _ges_executor(session).dispatch("read_inverter_settings", {})
    assert result == {
        "ok": True,
        "platform": "sumry_ges",
        "settings": {"gesOutputPriority": 1, "gesChargerPriority": 2, "gesMaxOnGridPower": 0},
    }
    # One 1-word FC03 per register, and never the SMG identity or map.
    assert session.reads == [(0xA028, 1), (0xA02E, 1), (0xA089, 1)]
    assert session.writes == []


async def test_a_ges_read_refused_with_exception_09_reports_the_lock():
    session = GesSession(refuse_reads_from=0xA000)
    result = await _ges_executor(session).dispatch("read_inverter_settings", {})
    assert result == {"ok": True, "platform": "sumry_ges", "settings": {}, "locked": True}


async def test_a_ges_register_that_fails_to_read_is_absent():
    class Flaky(GesSession):
        async def read_registers(self, address, count, timeout_s=5.0):
            if address == 0xA02E:
                raise TransactionFailed("timed out")
            return await super().read_registers(address, count, timeout_s)

    result = await _ges_executor(Flaky()).dispatch("read_inverter_settings", {})
    assert result["settings"] == {"gesOutputPriority": 1, "gesMaxOnGridPower": 0}
    assert "locked" not in result


async def test_a_ges_write_checks_identity_pre_reads_writes_once_and_reads_back():
    session = GesSession()
    result = await _ges_set(session, "gesOutputPriority", 2)
    assert result["ok"] is True
    assert result["readBack"] == 2
    assert session.writes == [(0xA028, 2)]
    assert session.reads == [(0xC738, 2), (0xC768, 1), (0xA028, 1), (0xA028, 1)]


async def test_a_ges_value_the_register_already_holds_is_not_written():
    session = GesSession()
    result = await _ges_set(session, "gesChargerPriority", 2)
    assert result["ok"] is True
    assert result["readBack"] == 2
    assert session.writes == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("gesOutputPriority", 3),
        ("gesOutputPriority", -1),
        ("gesChargerPriority", 4),
        ("gesMaxOnGridPower", 15001),
        ("gesMaxOnGridPower", 1.5),
        ("gesMaxOnGridPower", "500"),
        ("gesMaxOnGridPower", True),
        ("gesFeedInEnable", 1),
        ("gesUserPassword", 1234),
        ("maxChargeCurrent", 20),
    ],
)
async def test_a_ges_write_refuses_bad_input_without_touching_the_unit(key, value):
    session = GesSession()
    result = await _ges_set(session, key, value)
    assert result["ok"] is False
    assert result["readBack"] is None
    assert session.reads == []
    assert session.writes == []


async def test_a_ges_value_outside_the_table_is_out_of_range():
    result = await _ges_set(GesSession(), "gesMaxOnGridPower", 15001)
    assert result["message"].startswith("writeRefusedOutOfRange:")


async def test_an_integral_float_is_written_as_its_integer():
    session = GesSession()
    result = await _ges_set(session, "gesMaxOnGridPower", 500.0)
    assert result["ok"] is True
    assert session.writes == [(0xA089, 500)]
    assert type(session.writes[0][1]) is int


@pytest.mark.parametrize("overrides", [{0xC738: 44}, {0xC739: 11}, {0xC768: 221}])
async def test_another_identity_refuses_the_ges_write(overrides):
    session = GesSession(overrides)
    result = await _ges_set(session, "gesOutputPriority", 2)
    assert result["ok"] is False
    assert result["message"].startswith("identityMismatch:")
    assert session.writes == []


async def test_exception_09_on_the_ges_write_is_the_password_lock():
    session = GesSession(refuse_writes=9)
    result = await _ges_set(session, "gesMaxOnGridPower", 500)
    assert result["ok"] is False
    assert result["message"].startswith("writeRefusedLocked:")
    assert session.writes == [(0xA089, 500)]


async def test_exception_09_on_the_ges_pre_read_stops_before_any_write():
    session = GesSession(refuse_reads_from=0xA000)
    result = await _ges_set(session, "gesMaxOnGridPower", 500)
    assert result["ok"] is False
    assert result["message"].startswith("writeRefusedLocked:")
    assert session.writes == []


@pytest.mark.parametrize(
    ("code", "token"),
    [(3, "writeRefusedOutOfRange"), (7, "writeRefusedReadOnly"), (8, "writeRefusedWorkingMode")],
)
async def test_a_ges_exception_reads_as_its_own_token(code, token):
    result = await _ges_set(GesSession(refuse_writes=code), "gesChargerPriority", 0)
    assert result["ok"] is False
    assert result["message"].startswith(f"{token}:")


async def test_another_ges_exception_is_a_plain_sentence():
    result = await _ges_set(GesSession(refuse_writes=4), "gesChargerPriority", 0)
    assert result["ok"] is False
    assert ":" not in result["message"].split(" ")[0]
    assert "0x04" in result["message"]


async def test_an_acknowledged_ges_write_the_unit_ignored_is_not_confirmed():
    session = GesSession(ignore_writes=True)
    result = await _ges_set(session, "gesChargerPriority", 0)
    assert result["ok"] is False
    assert result["readBack"] == 2


async def test_a_lost_ges_read_back_is_not_confirmed():
    class LostReadBack(GesSession):
        async def read_registers(self, address, count, timeout_s=5.0):
            if address == 0xA02E and self.writes:
                raise TransactionFailed("timed out")
            return await super().read_registers(address, count, timeout_s)

    result = await _ges_set(LostReadBack(), "gesChargerPriority", 0)
    assert result["ok"] is False
    assert result["readBack"] is None


async def test_an_smg_session_refuses_the_ges_keys_as_before():
    link = FakeLink(_collector_registers())
    ex = EybondSmgSettingsExecutor(
        hub=FakeHub({"99432604107106": link}), inverter_serial="99432604107106"
    )
    result = await ex.dispatch("set_inverter_setting", {"setting": "gesOutputPriority", "value": 1})
    assert result["ok"] is False
    assert result["message"] == 'unknown setting "gesOutputPriority"'
    assert link.writes == []


async def test_a_ges_session_refuses_the_other_smg_commands():
    session = GesSession()
    with pytest.raises(NotImplementedError):
        await _ges_executor(session).dispatch("set_grid_charge_current", {"currentA": 20})
    assert session.writes == []


# ── real snapshots (P-72 follow-up, 2026-12-19) ───────────────────────────
# The last settings read of each Anenji unit in production with a full voltage
# set, anonymised (tests/fixtures/smg-real-snapshots.json, a copy of the
# monorepo's packages/inverter_protocol/test/fixtures/smg-real-snapshots.json).
# The invariant: a check never blocks a write because of a value the inverter
# already holds in registers the write does not touch. The held value, or a
# one- or ten-step change, may be refused for a rule on its own register only,
# and only when the proposed words break it.

import json  # noqa: E402
from pathlib import Path  # noqa: E402

from custom_components.svitgrid.eybond_at.smg_settings import (  # noqa: E402
    constraint_rules_for_testing,
    smg_settings_for,
)

_REAL = json.loads((Path(__file__).parent / "fixtures" / "smg-real-snapshots.json").read_text())[
    "snapshots"
]


def _real_registers(snap: dict) -> tuple[list, dict[int, int]]:
    """The catalogue and the unit's words: each catalogued setting the read
    reported, the catalogue minimum for one it did not report (never a rule's
    word), and 0 for the gaps, so every block reads whole."""
    table = smg_settings_for(
        protocol_number=snap["protocolNumber"], nominal_pack_voltage=snap["packVoltage"]
    )
    rules = constraint_rules_for_testing()
    addresses = [s.address for s in table]
    words = dict.fromkeys(range(min(addresses), max(addresses) + 1), 0)
    words[184] = snap["protocolNumber"]
    seen: set[int] = set()
    for s in table:
        if s.address in seen:
            continue
        seen.add(s.address)
        held = snap["settings"].get(s.key)
        if held is None:
            assert not [r for r in rules if s.address in (r[1], r[2])], (
                f"{snap['label']}: {s.key} is in a rule but was not read"
            )
            words[s.address] = s.raw_min
        else:
            words[s.address] = s.to_raw(held)
    return table, words


async def _real_apply(snap: dict, words: dict[int, int], key: str, value: float) -> dict:
    ex = make_executor(
        registers=dict(words),
        protocol_number=snap["protocolNumber"],
        pack_voltage=snap["packVoltage"],
    )
    return await ex.dispatch("set_inverter_setting", {"setting": key, "value": value})


async def test_real_snapshots_are_never_blocked_by_rules_between_other_registers():
    rules = constraint_rules_for_testing()
    proceeds = 0
    for snap in _REAL:
        table, words = _real_registers(snap)
        for s in table:
            if s.key not in snap["settings"] or s.unit not in ("V", "A", "%"):
                continue
            held = words[s.address]
            for step in (0, -1, 1, -10, 10):
                raw = held + step
                if not s.raw_min <= raw <= s.raw_max:
                    continue
                proposed = {**words, s.address: raw}

                def broken(r, proposed=proposed):
                    low, high = proposed.get(r[1]), proposed.get(r[2])
                    if low is None or high is None:
                        return False
                    return low > high if r[3] == "belowOrEqual" else low >= high

                def on(r, address=s.address):
                    return address in (r[1], r[2])

                own_broken = any(on(r) and broken(r) for r in rules)
                result = await _real_apply(snap, words, s.key, s.to_display(raw))
                message = result.get("message") or ""
                what = (
                    f"{snap['label']} {s.key} {s.to_display(raw)}{s.unit} "
                    f"(holds {s.to_display(held)}): {message or 'ok'}"
                )
                named = (
                    message.split("would break ", 1)[1].split(", ")
                    if "would break " in message
                    else []
                )
                for key in named:
                    assert any(r[0] == key and on(r) and broken(r) for r in rules), what
                if not own_broken:
                    assert named == [], what
                writable = (
                    not s.read_only
                    and s.key not in snap["unconfirmed"]
                    and s.contains(raw)
                    and s.accepts_manual_value(s.to_display(raw))
                )
                if writable and not own_broken:
                    assert result["ok"] is True, what
                    if step:
                        proceeds += 1
    assert proceeds > 40, "most of these writes go through"


async def test_real_units_with_broken_pairs_still_take_their_soc_writes():
    snaps = {s["label"]: s for s in _REAL}

    async def send(label, key, value):
        snap = snaps[label]
        _, words = _real_registers(snap)
        return await _real_apply(snap, words, key, value)

    # real-2: bulk 55.2 V above equalization 54.0 V, and socBackToUtility 30 %
    # above socBackToBattery 20 %, which no rule orders. The add-on reads no
    # protocol 4 voltages.
    r2 = await send("real-2", "socBackToBattery", 35)
    assert r2["ok"] is True, r2
    r2_low = await send("real-2", "socBackToBattery", 21)
    assert r2_low["ok"] is True, r2_low
    # real-4: a 24 V protocol 11 unit, whose voltages the add-on writes.
    r4 = await send("real-4", "floatChargeVoltage", 26.5)
    assert r4["ok"] is True, r4


async def test_back_to_utility_may_sit_at_or_above_back_to_battery():
    # Owner decision, 2026-12-19: no open source states 647 < 648 (Com A11)
    # or 341 < 342 (protocol 11), and real-2's inverter accepted 30 / 20.
    snaps = {s["label"]: s for s in _REAL}

    async def send(label, key, value):
        snap = snaps[label]
        _, words = _real_registers(snap)
        return await _real_apply(snap, words, key, value)

    # real-2 holds 647 = 30, 648 = 20.
    r2 = await send("real-2", "socBackToBattery", 25)
    assert r2["ok"] is True, r2
    # real-1 holds 647 = 50, 648 = 51.
    r1 = await send("real-1", "socBackToUtility", 60)
    assert r1["ok"] is True, r1
    # real-5, protocol 11, holds 341 = 20, 342 = 30.
    r5 = await send("real-5", "socBackToUtility", 40)
    assert r5["ok"] is True, r5
    # The cut-off rule stays: real-1 holds 650 = 0.
    refused = await send("real-1", "socBackToUtility", 0)
    assert refused["message"] == "would break lowDcCutoffBelowBackToUtility"


# svitgrid D-4266: a public write with read-back opens 303 on 0x7804 build
# 7804_A6260126v1 only. Every other build, and an unread one, keeps it closed.
async def test_7804_writes_the_buzzer_on_the_build_the_evidence_names():
    session = FakeLink(_collector_registers())
    session.identity = DeviceIdentity(11, 0x7804, "unit", "7804_A6260126v1")
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    result = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 1})
    assert result["ok"], result
    assert session.writes == [(303, 1)]


@pytest.mark.parametrize("firmware", ["7804_A6251208v1", ""])
async def test_7804_keeps_the_buzzer_closed_on_other_builds(firmware):
    session = FakeLink(_collector_registers())
    session.identity = DeviceIdentity(11, 0x7804, "unit", firmware)
    ex = EybondSmgSettingsExecutor(hub=FakeHub({"unit": session}), inverter_serial="unit")
    result = await ex.dispatch("set_inverter_setting", {"setting": "buzzerMode", "value": 1})
    assert not result["ok"]
    assert result["message"].startswith("no_public_source:")
    assert not session.writes
