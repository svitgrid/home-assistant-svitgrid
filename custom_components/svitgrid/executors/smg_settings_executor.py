"""Reads and writes the SMG II configuration block over a collector session.

Ported from `smg_settings_executor.dart` + `register_writer.dart` in the
Flutter repo (`packages/inverter_protocol/lib/src/protocol/eybond_at/`). Same
semantics: three validation stages before anything reaches the device, a
read-back-verified write, and a group-wide unconfirmed lock over the six
DC voltage setpoints whenever the derivation the six share (doubling the
measured 24 V bounds for a 48 V pack) is contradicted by what the device
actually holds.

`link` is anything with `CollectorSession`'s `read_registers` /
`write_register` signature (`(address, count_or_value, timeout_s=5.0)`). In
production that is a live `CollectorSession`; in tests it is a fake. This
class does not itself resolve a *live* session from a hub -- see
`EybondSmgSettingsExecutor` below, which is what `__init__.py` actually wires
up for an inverter on the EyBond collector transport, and which re-resolves
the current session (and the device's live protocol number) on every
dispatch, because the collector can reconnect -- or connect to a swapped
unit -- between polls.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any, Protocol

from ..eybond_at import smg_identity_allowlist as allowlist
from ..eybond_at.ges_settings import GesSettingsExecutor
from ..eybond_at.identity import (
    FIRMWARE_REGISTERS,
    REG_DEVICE_TYPE,
    REG_FIRMWARE,
    REG_PROTOCOL,
    DeviceIdentity,
)
from ..eybond_at.modbus_rtu import words_to_ascii
from ..eybond_at.read_now import WritesUnderWay
from ..eybond_at.register_map import MAX_BLOCK_GAP, MAX_BLOCK_REGISTERS
from ..eybond_at.session import TransactionFailed, WriteRefused
from ..eybond_at.smg_settings import (
    BATTERY_BY_KEY,
    CLASSIC_RATINGS,
    MANUAL_SMG_BY_KEY,
    NO_PUBLIC_SOURCE,
    NO_PUBLIC_SOURCE_DETAIL,
    OP2_SETTINGS,
    OPTIONAL_MANUAL_WORDS,
    P1_BULK,
    P1_CONTROLS,
    P1_RATINGS,
    P2_CONTROLS,
    P2_RATINGS,
    P2_WORDS,
    P11_PRIORITIES,
    P11_WORDS,
    SOC_A11,
    STRICT_A11_SETTINGS,
    WINDOW_BASE,
    WINDOW_FIELDS,
    WINDOW_GROUPS,
    WINDOW_SETTINGS,
    BatteryRow,
    SmgSetting,
    allowed_settings,
    battery_rows_for,
    matches_p1_controls,
    matches_p2_controls,
    matches_p11_priorities,
    rating_choice,
    smg_no_public_source,
    smg_settings_for,
    unevaluatable_constraints_for,
    valid_manual_smg_target,
    validate_smg_settings,
)
from ..settings_read_plan import SMG_SYNC_SPANS, blocks_body
from .base import BaseExecutor
from .smg_rule_write import (
    SMG_RULE_COMMANDS,
    SmgRuleRefused,
    is_rule_key,
    parse_smg_rule_request,
    run_smg_rule_write,
)

_LOGGER = logging.getLogger(__name__)


class RegisterLink(Protocol):
    async def read_registers(
        self, address: int, count: int, timeout_s: float = 5.0
    ) -> list[int]: ...

    async def write_register(self, address: int, value: int, timeout_s: float = 5.0) -> None: ...


RECONNECT_WAIT_S = 30.0


class _WriteCount:
    count = 0


@contextmanager
def _count_writes(session: Any):
    """Counts the writes handed to `session` while the block runs.

    Shadows the instance's write_register, so the session object stays the
    same and every `session_for(...) is session` check still holds.
    """
    counter = _WriteCount()
    original = session.write_register

    async def counted(*args: Any, **kwargs: Any) -> Any:
        counter.count += 1
        return await original(*args, **kwargs)

    session.write_register = counted
    try:
        yield counter
    finally:
        with suppress(AttributeError):
            del session.write_register
        if getattr(session, "write_register", None) is not original:
            session.write_register = original


def _same_unit(before: Any, after: Any) -> bool:
    """The two sessions report the same protocol, device type and firmware."""
    a = getattr(before, "identity", None)
    b = getattr(after, "identity", None)
    return (
        a is not None
        and b is not None
        and (a.protocol_number, a.device_type, a.firmware)
        == (b.protocol_number, b.device_type, b.firmware)
    )


def soc_back_order_refusal(
    protocol: int, address: int, target: int, snapshot: dict[int, int]
) -> str | None:
    """svitgrid P-72: a Com A11 write of 647 or 648 the inverter refused
    with exception 0x03, when the write would put back to grid (647) at or
    above back to battery (648). Some units refuse that order and others
    accept it, so nothing checks it before the write. None otherwise. The
    S3 and the phone send the same text, with the token the app maps."""
    if not 3 <= protocol <= 6 or address not in (647, 648):
        return None
    to_grid = target if address == 647 else snapshot.get(647)
    to_battery = target if address == 648 else snapshot.get(648)
    if to_grid is None or to_battery is None or to_grid < to_battery:
        return None
    return (
        "writeRefusedOutOfRange:the inverter refused: back to grid must stay below back "
        f"to battery on this unit (back to grid {to_grid} %, back to battery {to_battery} %)"
    )


@dataclass(frozen=True)
class VerifiedWrite:
    """What a verified write actually achieved."""

    # The register holds the requested value.
    ok: bool

    # The register already held it, so nothing was sent.
    skipped: bool

    # The value we asked for (raw register units).
    written: int

    # What the register held afterwards, in raw register units. None when
    # the read-back failed, and None when the device refused outright -- a
    # refusal means nothing was written, so there is nothing to read back.
    read_back: int | None

    message: str

    # Which documented refusal the DEVICE returned, if any: "read_only",
    # "out_of_range", "wrong_mode", or "device_error". None covers both a
    # success and a value our own validation rejected before sending -- our
    # decision is not the device's, and labelling it with a device reason
    # would misattribute it.
    refusal: str | None = None


_PANEL_MODES = {"backlight", "autoReturn", "buzzerModeA11", "powerSavingA11"}
_PANEL_MAX = {305: 1, 306: 1, 678: 3, 679: 1, 680: 1, 681: 1}


_OP2_ADDRESSES = {s.address for s in OP2_SETTINGS}


async def _read_op2(link: RegisterLink, timeout_s: float) -> dict[int, int]:
    words = await link.read_registers(609, 3, timeout_s=timeout_s)
    if len(words) != len(OP2_SETTINGS):
        return {}
    result = {}
    for setting, word in zip(OP2_SETTINGS, words, strict=True):
        if type(word) is not int or not setting.contains(word):
            return {}
        result[setting.address] = word
    return result


async def _read_classic_ratings(
    link: RegisterLink, timeout_s: float, protocol: int
) -> list[int] | None:
    pair = P2_RATINGS if protocol == 2 else P1_RATINGS
    words = await link.read_registers(320, 2, timeout_s=timeout_s)
    if len(words) != 2 or not all(
        type(word) is int and field.contains(word) for field, word in zip(pair, words, strict=True)
    ):
        return None
    return words


async def _read_window(link: RegisterLink, base: int, timeout_s: float) -> list[int]:
    mode, start, _ = WINDOW_GROUPS[base]
    if start.address == mode.address + 1:
        return await link.read_registers(base, 3, timeout_s=timeout_s)
    first = await link.read_registers(base, 1, timeout_s=timeout_s)
    if len(first) != 1:
        return []
    pair = await link.read_registers(start.address, 2, timeout_s=timeout_s)
    return first + pair if len(pair) == 2 else []


async def _read_optional_word(
    link: RegisterLink, setting: SmgSetting, timeout_s: float
) -> list[int]:
    words = await link.read_registers(setting.address, 1, timeout_s=timeout_s)
    if len(words) == 1 and type(words[0]) is int and setting.contains(words[0]):
        return words
    return []


async def write_register_verified(
    link: RegisterLink,
    *,
    address: int,
    value: int,
    timeout_s: float = 5.0,
    reconcile_lost_reply: bool = False,
    protocol_number: int | None = None,
    setting: SmgSetting | None = None,
) -> VerifiedWrite:
    """Writes `value` to `address` and proves it stuck.

    The acknowledgement is not treated as evidence. An FC16 ack proves the
    device PARSED the request -- it carries the quantity of registers
    written, not even the value -- and a register that is read-only in
    practice can acknowledge without raising a Modbus exception. Only a
    read-back distinguishes those cases -- and on this hardware the values in
    question are battery charge setpoints, where "it said OK and did nothing"
    is the failure that costs a pack.

    A write the DEVICE refuses returns `ok=False` with `refusal` naming which
    of the three documented refusals it was, so the caller can tell the user
    something true rather than "it failed". A write that could not be
    attempted at all -- a timeout, a dropped line -- still raises
    `TransactionFailed`: nothing is known about it, and inventing a reason
    would be worse than propagating the failure. A write that lands but
    cannot be verified returns `ok=False` rather than raising: the change may
    well have taken effect, and reporting success for something unconfirmed
    is worse than reporting uncertainty.
    """
    # Register 303 also belongs to the independent protocol 11 catalogue.
    optional = (P2_WORDS if protocol_number == 2 else OPTIONAL_MANUAL_WORDS).get(address)
    if optional in P1_CONTROLS and protocol_number != 1:
        optional = None
    # Protocol 11 priorities share 301 and 331 with protocol 1 (D-2304).
    if protocol_number == 11 and address in P11_WORDS:
        optional = P11_WORDS[address]
    # D-4266: the setting as the identity narrowed it checks the held word.
    if optional is not None and setting is not None and setting == optional:
        optional = setting
    # Skip a write that would change nothing. Fewer writes to an unproven
    # path is strictly better, and it makes an idempotent "apply settings"
    # cheap.
    try:
        if address in _OP2_ADDRESSES:
            op2 = await _read_op2(link, timeout_s)
            if not op2:
                return VerifiedWrite(
                    ok=False,
                    skipped=False,
                    written=value,
                    read_back=None,
                    message="Incomplete or invalid OP2 settings",
                )
            current = [op2[address]]
        elif optional is not None:
            current = await _read_optional_word(link, optional, timeout_s)
            if not current:
                return VerifiedWrite(
                    ok=False,
                    skipped=False,
                    written=value,
                    read_back=None,
                    message="Missing or invalid SMG word",
                )
        else:
            current = await link.read_registers(address, 1, timeout_s=timeout_s)
        if address in _PANEL_MAX and (
            len(current) != 1 or current[0] not in range(_PANEL_MAX[address] + 1)
        ):
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=value,
                read_back=None,
                message="invalid LCD mode",
            )
        if current and current[0] == value:
            return VerifiedWrite(
                ok=True,
                skipped=True,
                written=value,
                read_back=value,
                message=f"register {address} already holds {value}",
            )
    except TransactionFailed:
        if address in _PANEL_MAX or address in _OP2_ADDRESSES or optional is not None:
            raise
        # Could not pre-read. Fall through and attempt the write anyway: the
        # read-back below is what decides the outcome.
        pass

    try:
        await link.write_register(address, value, timeout_s=timeout_s)
    except WriteRefused as err:
        # The device answered and declined. That is a fact worth reporting
        # precisely: "not in this working mode" and "read-only" send the user
        # in opposite directions, and neither is "the write may have worked".
        # Returned rather than raised so the reason survives into the command
        # response the user actually sees.
        return VerifiedWrite(
            ok=False,
            skipped=False,
            written=value,
            read_back=None,
            message=str(err),
            refusal=err.reason,
        )
    except (TransactionFailed, TimeoutError):
        # Recover a lost acknowledgement by reading the same session once.
        if not reconcile_lost_reply:
            raise

    try:
        words = await link.read_registers(address, 1, timeout_s=timeout_s)
        read_back = words[0] if len(words) == 1 and type(words[0]) is int else None
    except (TransactionFailed, TimeoutError) as err:
        return VerifiedWrite(
            ok=False,
            skipped=False,
            written=value,
            read_back=None,
            message=(f"wrote {value} to register {address} but could not read it back: {err}"),
        )

    if read_back == value:
        return VerifiedWrite(
            ok=True,
            skipped=False,
            written=value,
            read_back=read_back,
            message=f"register {address} now holds {value}",
        )

    return VerifiedWrite(
        ok=False,
        skipped=False,
        written=value,
        read_back=read_back,
        message=f"wrote {value} to register {address} but it holds {read_back}",
    )


@dataclass(frozen=True)
class SmgReadResult:
    """One read of the whole configuration block."""

    # Display-unit values keyed by setting name.
    values: dict[str, float | int]

    # Settings whose DERIVED bounds the device's own held value contradicts.
    # These render read-only and refuse writes: a bound nobody measured has
    # just been shown to be wrong, and the register is protective.
    unconfirmed: set[str]


class SmgSettingsExecutor(BaseExecutor):
    """Reads and writes the SMG II configuration block over any register link.

    Transport-agnostic on purpose, matching the Dart original: the mobile
    harvester reaches this inverter through a `CollectorSession`, while every
    other model in the Flutter app is reached through a different client.
    Binding the settings logic to either would mean writing it twice, and the
    half that mattered -- the cross-field validation -- would then exist in
    two places with one of them eventually wrong.
    """

    def __init__(
        self,
        *,
        link: RegisterLink,
        protocol_number: int,
        nominal_pack_voltage: int,
        device_type: int | None = None,
        firmware: str | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self._link = link
        self._timeout_s = timeout_s
        # The device's reported protocol number (register 184), echoed back
        # in read_inverter_settings so a caller building this executor from a
        # live session (rather than a hardcoded constant) can report it
        # alongside a read without keeping a second copy in step.
        self.protocol_number = protocol_number
        # Empty only when the protocol number is not recognised. A pack
        # voltage with no bounds table still yields the pack-independent
        # settings.
        self.settings: list[SmgSetting] = smg_settings_for(
            protocol_number=protocol_number,
            nominal_pack_voltage=nominal_pack_voltage,
            device_type=device_type,
            firmware=firmware,
        )

    def _by_key(self, key: str) -> SmgSetting | None:
        for s in self.settings:
            if s.key == key:
                return s
        return None

    def _unconfirmed(self, raw: dict[int, int]) -> set[str]:
        """Settings whose DERIVED bounds `raw` contradicts.

        All-or-nothing over the pack-dependent group: if ANY `bounds_derived`
        setting holds a value outside its own derived range, EVERY
        `bounds_derived` setting comes back unconfirmed, not just the
        offender. One contradicted bound falsifies the derivation itself, and
        that derivation (doubling the 24 V table) is shared by the whole
        group -- trusting the other five after one has been proven wrong is
        exactly the reasoning this guard exists to prevent.
        """
        # The 24 V table is measured, so a value outside it contradicts nothing.
        # A value that fits the 48 V table instead says the pack is not 24 V:
        # the pack voltage is the picked model's, and it can be wrong (D-2829).
        measured = [s for s in self.settings if s.is_measured_pack_setpoint]
        if any(s.fits_double_pack(raw.get(s.address)) for s in measured):
            return {s.key for s in measured}
        derived = [s for s in self.settings if s.bounds_derived]
        any_contradicted = False
        for s in derived:
            value = raw.get(s.address)
            # A short read (fewer words than requested -- see `_read_raw`,
            # which fills only what actually arrived) leaves this address
            # absent from `raw` rather than zero. Absent means "we don't
            # know", not "the device agrees" -- reading it as agreement is
            # exactly backwards for a guard whose only job is refusing a
            # write it cannot vouch for.
            if value is None or not s.contains(value):
                any_contradicted = True
                break
        if not any_contradicted:
            return set()
        return {s.key for s in derived}

    async def read(self) -> SmgReadResult:
        """Every catalogued setting, in display units, plus which derived
        bounds the device has just contradicted."""
        raw = await self._read_raw(include_display=True)
        values: dict[str, float | int] = {}
        for s in self.settings:
            if s.address in raw:
                values[s.key] = raw[s.address] if s.decimals == 0 else s.to_display(raw[s.address])
        return SmgReadResult(values=values, unconfirmed=self._unconfirmed(raw))

    async def read_all(self) -> dict[str, float | int]:
        """Every catalogued setting, in display units, keyed by setting name."""
        return (await self.read()).values

    async def _read_raw(self, *, include_display: bool = False) -> dict[int, int]:
        """Raw register values, read in contiguous blocks.

        One request is in flight at a time on this transport and there is no
        transaction id, so each round trip costs a full turnaround. Eighteen
        of them is a visibly slow screen; a handful of blocks is not.
        """
        if not self.settings:
            return {}
        display = sorted(s.address for s in self.settings if s.key in ("backlight", "autoReturn"))
        addresses = sorted(
            {s.address for s in self.settings}
            - set(display)
            - {681}
            - _OP2_ADDRESSES
            - {s.address for s in self.settings if s.key in MANUAL_SMG_BY_KEY}
        )
        values: dict[int, int] = {}
        if include_display:
            for setting in self.settings:
                if setting in WINDOW_SETTINGS or setting in CLASSIC_RATINGS:
                    continue
                if (
                    setting in P2_CONTROLS
                    or setting in P11_PRIORITIES
                    or setting == OPTIONAL_MANUAL_WORDS.get(setting.address)
                ):
                    with suppress(TransactionFailed, TimeoutError):
                        words = await _read_optional_word(self._link, setting, self._timeout_s)
                        if words:
                            values[setting.address] = words[0]
        if include_display and any(r in self.settings for r in CLASSIC_RATINGS):
            with suppress(TransactionFailed, TimeoutError):
                ratings = await _read_classic_ratings(
                    self._link, self._timeout_s, self.protocol_number
                )
                if ratings:
                    values.update(enumerate(ratings, 320))
        if include_display:
            for base, group in WINDOW_GROUPS.items():
                if group[0] not in self.settings:
                    continue
                with suppress(TransactionFailed, TimeoutError):
                    words = await _read_window(self._link, base, self._timeout_s)
                    if len(words) == 3 and all(
                        type(v) is int and s.contains(v) for s, v in zip(group, words, strict=True)
                    ):
                        values.update(
                            (field.address, v) for field, v in zip(group, words, strict=True)
                        )
        if include_display and self.protocol_number in (4, 6):
            # A missing OP2 block must not hide the other settings.
            with suppress(TransactionFailed, TimeoutError):
                values.update(await _read_op2(self._link, self._timeout_s))
        if include_display and display:
            try:
                words = await self._link.read_registers(
                    display[0], len(display), timeout_s=self._timeout_s
                )
                values.update(zip(display, words, strict=False))
            except (TransactionFailed, TimeoutError):
                if not addresses:
                    raise
        if include_display and any(s.address == 681 for s in self.settings):
            try:
                words = await self._link.read_registers(681, 1, timeout_s=self._timeout_s)
                if len(words) == 1:
                    values[681] = words[0]
            except (TransactionFailed, TimeoutError):
                # A refusal at 681 must not hide the LCD modes at 679 and 680.
                pass
        if not addresses:
            return values
        start = previous = addresses[0]
        for address in [*addresses[1:], -1]:
            break_here = (
                address < 0
                # Protocols 3 and 5 do not define 649: read 650 on its own.
                or previous == 648
                or address - previous > MAX_BLOCK_GAP
                or address - start + 1 > MAX_BLOCK_REGISTERS
            )
            if break_here:
                count = previous - start + 1
                words = await self._link.read_registers(start, count, timeout_s=self._timeout_s)
                for i, word in enumerate(words):
                    values[start + i] = word
                start = address
            previous = address
        return values

    async def apply(self, key: str, display_value: float) -> VerifiedWrite:
        """Applies one setting, in display units.

        Validates in three stages, and nothing reaches the device until all
        three pass: the key is known, the value is inside the published
        range, and the resulting combination satisfies every cross-field
        constraint.

        The combination is checked against what the device is holding RIGHT
        NOW, re-read for the purpose. A cached copy goes stale the moment
        somebody changes a value at the inverter's own panel, and the failure
        that follows is a pack-damaging combination that our validation
        approved.
        """
        setting = self._by_key(key)
        if setting in CLASSIC_RATINGS or setting == P1_BULK:
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=0,
                read_back=None,
                message="A live USER battery check is required"
                if setting == P1_BULK
                else "A live standby check is required",
            )
        if setting in WINDOW_SETTINGS:
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=0,
                read_back=None,
                message="Review the complete schedule before writing",
            )
        if setting is None:
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=0,
                read_back=None,
                message=f'unknown setting "{key}"',
            )

        if setting.read_only:
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=0,
                read_back=None,
                message=f"{key} is read-only",
            )
        # The SOC words hold whole percent. Never round a fraction into one.
        if setting in SOC_A11 and not setting.accepts_manual_value(display_value):
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=0,
                read_back=None,
                message=f"Expected a whole percent from {setting.raw_min} to {setting.raw_max}.",
            )
        if (key in _PANEL_MODES or key in MANUAL_SMG_BY_KEY) and not setting.accepts_manual_value(
            display_value
        ):
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=0,
                read_back=None,
                message=f"Expected a mode from {setting.raw_min} to {setting.raw_max}.",
            )
        raw = setting.to_raw(float(display_value))
        if not setting.contains(raw):
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=raw,
                read_back=None,
                message=(
                    f"{key} {display_value}{setting.unit} is outside the permitted "
                    f"range {setting.to_display(setting.raw_min)}"
                    f"–{setting.to_display(setting.raw_max)}{setting.unit}"
                ),
            )

        if key in _PANEL_MODES or key in MANUAL_SMG_BY_KEY:
            return await write_register_verified(
                self._link,
                address=setting.address,
                value=raw,
                timeout_s=self._timeout_s,
                reconcile_lost_reply=True,
                protocol_number=self.protocol_number,
                setting=setting,
            )

        current = dict(await self._read_raw())
        unconfirmed = self._unconfirmed(current)
        if key in unconfirmed:
            # Name the ACTUAL offender, not `setting`: under the group rule
            # this may not be the same register. floatChargeVoltage can be
            # refused while its own held value sits fine inside its own
            # derived range -- it is unconfirmed because a DIFFERENT setpoint
            # in the group falsified the shared derivation.
            offender: SmgSetting | None = None
            for s in self.settings:
                if (
                    s.key in unconfirmed
                    and s.address in current
                    and not s.contains(current[s.address])
                ):
                    offender = s
                    break
            if offender is None:
                # No `settings` entry currently out of its derived range,
                # even though `key in unconfirmed` guarantees SOME
                # bounds_derived setting is -- that guarantee lives in a
                # second, separately-evaluated method. A future edit could
                # desync them, and this is a protective-register guard path
                # -- it must degrade to a still-true, if less specific,
                # message rather than assume an invariant that just broke.
                message = (
                    f"{key} has unconfirmed bounds for this pack: the derivation "
                    "shared by this group is contradicted by the device. "
                    "Refusing to write."
                )
            else:
                message = (
                    f"{key} has unconfirmed bounds for this pack: {offender.key} "
                    f"holds {offender.to_display(current[offender.address])}"
                    f"{offender.unit}, outside the range of this pack -- that "
                    "falsifies the derivation shared by the whole group. Refusing "
                    "to write."
                )
            return VerifiedWrite(
                ok=False, skipped=False, written=raw, read_back=None, message=message
            )

        # Every unconfirmed setting shares one falsified derivation (see
        # _unconfirmed), so none of their raw values can be trusted for a
        # cross-field comparison against ANY other setting either. Drop them
        # all before validating: validate_smg_settings already skips a
        # constraint whose fields are not both present, so removal is enough
        # to express "unknown, don't check" without silently blocking an
        # unrelated write.
        for_validation = dict(current)
        for s in self.settings:
            if s.key in unconfirmed:
                for_validation.pop(s.address, None)
        for_validation[setting.address] = raw

        # Refuse a write whose cross-field constraints cannot all be
        # EVALUATED, not just the ones it would break. validate_smg_settings
        # skips a constraint whose partner register is absent, so a short read
        # -- fewer words than requested, which CollectorSession.read_registers
        # passes through without ever comparing against the count asked for --
        # makes the protective comparison vanish instead of failing. At 24 V
        # nothing is bounds_derived, so the unconfirmed group lock above
        # returns an empty set no matter how little of the block arrived, and
        # this is the only thing standing between a truncated read and an
        # unvalidated write to a battery charge setpoint.
        unevaluatable = unevaluatable_constraints_for(setting.address, for_validation)
        if unevaluatable:
            detail = ", ".join(
                f"{constraint_key} needs register {partner}"
                for constraint_key, partner in unevaluatable
            )
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=raw,
                read_back=None,
                message=(
                    f"{key} cannot be checked against what the device holds: "
                    f"{detail}. Refusing to write."
                ),
            )

        # Only the rules on the written address: a rule already broken between
        # two other registers is not this write's fault (ANJ-11KW, 2026-12-19).
        violations = validate_smg_settings(for_validation, only=setting.address)
        if violations:
            return VerifiedWrite(
                ok=False,
                skipped=False,
                written=raw,
                read_back=None,
                message=f"would break {', '.join(v.key for v in violations)}",
            )

        write = await write_register_verified(
            self._link,
            address=setting.address,
            value=raw,
            timeout_s=self._timeout_s,
        )
        pair = (
            soc_back_order_refusal(self.protocol_number, setting.address, raw, current)
            if write.refusal == "out_of_range"
            else None
        )
        if pair is None:
            return write
        return VerifiedWrite(
            ok=False,
            skipped=False,
            written=write.written,
            read_back=write.read_back,
            message=pair,
            refusal=write.refusal,
        )

    # ── BaseExecutor / dispatch contract ────────────────────────────────

    async def set_battery_charge(self, payload: dict[str, Any]) -> dict[str, Any]:
        # This executor does not implement the legacy set_battery_charge
        # entry point; it only serves the two commands below.
        raise NotImplementedError("SmgSettingsExecutor does not support set_battery_charge")

    async def dispatch(
        self,
        command_name: str,
        payload: dict[str, Any],
        *,
        signing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if command_name == "read_inverter_settings":
            result = await self.read()
            return {
                "protocolNumber": self.protocol_number,
                "settings": dict(result.values),
                "unconfirmed": sorted(result.unconfirmed),
            }
        if command_name == "set_inverter_setting":
            key = payload["setting"]
            value = payload["value"]
            setting = self._by_key(key)
            vw = await self.apply(key, value)
            read_back_display: float | int | None
            if vw.read_back is None:
                read_back_display = None
            elif setting is not None:
                read_back_display = (
                    vw.read_back if setting.decimals == 0 else setting.to_display(vw.read_back)
                )
            else:
                # Unknown key: nothing to convert against, and read_back is
                # always None on that path anyway (see apply()).
                read_back_display = vw.read_back
            return {
                "ok": vw.ok,
                "readBack": read_back_display,
                "message": vw.message or None,
                "refusal": vw.refusal,
            }
        raise NotImplementedError(f"SmgSettingsExecutor does not support command {command_name!r}")


class _RuleExecutor:
    """The rule write's view of a unit whose rule keys are battery rows
    (svitgrid D-4097): the rows come first in the catalogue, read word by
    word, and write through `_write_battery_row` with the group lock the
    caller holds. Any other key goes to the catalogue executor."""

    def __init__(self, owner, session: RegisterLink, inner: SmgSettingsExecutor, rows):
        self._owner = owner
        self._session = session
        self._inner = inner
        self._rows = {row.key: row for row in rows}
        self.settings = [*rows, *inner.settings]

    async def read(self) -> SmgReadResult:
        result = await self._inner.read()
        values = dict(result.values)
        for row in self._rows.values():
            with suppress(TransactionFailed, TimeoutError):
                word = await self._session.read_registers(
                    row.address, 1, timeout_s=self._owner._timeout_s
                )
                # A word outside the row's range stays unread, as on the S3.
                if len(word) == 1 and row.contains(word[0]):
                    values[row.key] = row.to_display(word[0])
        return SmgReadResult(values=values, unconfirmed=result.unconfirmed)

    async def apply(self, key: str, display_value: float) -> VerifiedWrite:
        row = self._rows.get(key)
        if row is None:
            return await self._inner.apply(key, display_value)
        result = await self._owner._write_battery_row(self._session, row, display_value, held=True)
        raw = row.raw_for(display_value)
        ok = bool(result.get("ok")) and raw is not None
        return VerifiedWrite(
            ok=ok,
            skipped=False,
            written=raw if raw is not None else 0,
            read_back=raw if ok else None,
            message="" if ok else str(result.get("message") or "write_failed"),
            refusal=result.get("refusal"),
        )


class SmgProtocolChanged(ValueError):
    """The raw sweep found a different inverter layout after the catalogue read."""


async def read_smg_sync_body(
    link: RegisterLink, timeout_s: float = 5.0, *, expected_protocol: int | None = None
) -> dict | None:
    """The SMG II settings snapshot body: ``{"protocolNumber", "blocks"}``.

    The body the edge firmware posts to the cloud's ``sync-settings`` route
    (``smg_settings_sync.c``), read over ``link``. Register 184 is read first
    and picks the blocks (``SMG_SYNC_SPANS``). Returns None for a protocol
    number with no blocks, and for a required block that comes back short:
    the app refuses a partial body as a whole, so none is built. A transport
    failure on a required block raises, as ``read_registers`` does.

    An optional block that fails (a timeout, a Modbus exception or a short
    reply) is left out of the body, never zero-filled, and the read goes on:
    an inverter that refuses every optional block still posts what it posted
    before they existed.

    Not ``SmgSettingsExecutor.read_all``: that reads the catalogue's
    addresses and returns display values, while the app maps the raw blocks
    the cloud would receive.
    """
    protocol_words = await link.read_registers(REG_PROTOCOL, 1, timeout_s=timeout_s)
    protocol_number = protocol_words[0] if protocol_words else None
    if (
        expected_protocol is not None
        and protocol_number is not None
        and protocol_number != expected_protocol
    ):
        raise SmgProtocolChanged(
            f"SMG protocol changed from {expected_protocol} to {protocol_number}"
        )
    spans = SMG_SYNC_SPANS.get(protocol_number)
    if spans is None:
        return None
    arrived = []
    words: dict[int, int] = {}
    for start, count, optional in spans:
        try:
            read = await link.read_registers(start, count, timeout_s=timeout_s)
        except (TransactionFailed, TimeoutError) as err:
            if not optional:
                raise
            _LOGGER.debug("SMG optional block %d+%d not read: %s", start, count, err)
            continue
        if len(read) != count:
            if not optional:
                return None
            _LOGGER.debug("SMG optional block %d+%d came back short", start, count)
            continue
        arrived.append((start, count))
        for i, word in enumerate(read):
            words[start + i] = word
    return {"protocolNumber": protocol_number, "blocks": blocks_body(arrived, words)}


# Register 322 on protocol 11 and its Lib (BMS) value.
SMG_BATTERY_TYPE_REGISTER = 322
# Com A11 (SmartESS 3 to 6) keeps the battery type here (D-4097).
SMG_A11_BATTERY_TYPE_REGISTER = 630
SMG_BATTERY_LIB = 8


class NoCollectorConnected(Exception):
    """No live CollectorSession for this inverter's serial right now."""


class EybondSmgSettingsExecutor(BaseExecutor):
    """The executor `__init__.py` wires up for an inverter on the EyBond
    collector transport.

    `SmgSettingsExecutor` above is a faithful, transport-agnostic port of the
    Dart original: it takes a fixed link and a fixed protocol number at
    construction, exactly like the mobile app's short-lived instance built
    once a settings screen opens. This add-on's executors, by contrast, are
    built once at config-entry setup and live for the lifetime of the entry,
    while the collector connection they depend on comes and goes -- the same
    problem `run_eybond_harvest_loop` solves by re-fetching
    `hub.session_for(serial)` every tick rather than holding one session
    forever (see `eybond_at/harvest.py`).

    So this class holds no session and no protocol number. On every dispatch
    it resolves the CURRENT session from the hub, reads register 184 fresh
    (the collector may have reconnected to a different unit since the last
    command), and builds a throwaway `SmgSettingsExecutor` around both. That
    is one extra register read per command -- negligible next to the 18
    already needed for the read it is about to do -- for the alternative of
    silently trusting a protocol number that may no longer be true.
    """

    def __init__(
        self,
        *,
        hub,
        inverter_serial: str | None,
        inverter_id: str | None = None,
        nominal_pack_voltage: int = 24,
        timeout_s: float = 5.0,
    ) -> None:
        self._group_lock = asyncio.Lock()
        # A reading on request waits for these.
        self.writes = WritesUnderWay()
        self._hub = hub
        self._inverter_id = inverter_id
        self._inverter_serial = inverter_serial
        self._nominal_pack_voltage = nominal_pack_voltage
        self._timeout_s = timeout_s
        # svitgrid P-72: how long a command lost to a reconnect waits for the
        # collector to dial in again. It drops a silent session after ~20 s.
        self._reconnect_wait_s = RECONNECT_WAIT_S

    async def set_battery_charge(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError("EybondSmgSettingsExecutor does not support set_battery_charge")

    async def run_probe(self, command_name: str, payload: dict[str, Any]) -> tuple[bool, dict]:
        """Runs one of the operator probe's unsigned read-only commands.

        For svitgrid D-4285: ``read_inverter_settings``, ``scan_registers``
        or ``register_dump``. Every read goes through a
        ``settings_dump.ReadOnlyWindow``, which has no write method, and the
        command lock is held, so it never runs beside another command.
        Returns ``(success, result)`` in the ED-1 board's shape. Raises
        ``NoCollectorConnected`` while no collector reports the serial.
        """
        from ..settings_dump import (
            ALL_REGISTERS,
            CollectorDumpError,
            ReadOnlyWindow,
            dump_collector_registers,
            scan_collector_registers,
        )

        async with self._group_lock:
            session = self._hub.session_for(self._inverter_serial)
            if session is None:
                raise NoCollectorConnected(
                    f"no collector connected for serial {self._inverter_serial!r}"
                )
            window = ReadOnlyWindow(session, ALL_REGISTERS)
            if command_name == "scan_registers":
                fc = payload.get("functionCode")
                return True, await scan_collector_registers(
                    window,
                    payload["startRegister"],
                    payload["count"],
                    fc if isinstance(fc, int) else None,
                    timeout_s=self._timeout_s,
                )
            if command_name == "register_dump":
                identity = getattr(session, "identity", None)
                if isinstance(identity, DeviceIdentity):
                    protocol = identity.protocol_number
                else:
                    protocol = (
                        await window.read_registers(REG_PROTOCOL, 1, timeout_s=self._timeout_s)
                    )[0]
                try:
                    pairs = await dump_collector_registers(
                        window, protocol, timeout_s=self._timeout_s
                    )
                except CollectorDumpError as err:
                    return False, {"code": err.code, "error": err.message}
                return True, {
                    "registers": {str(a): v for a, v in pairs.items()},
                    "count": len(pairs),
                    "transport": "eybond_at",
                }
            return True, await self._dispatch_on(window, "read_inverter_settings", payload)

    async def _session_after_loss(self, lost: RegisterLink) -> RegisterLink | None:
        """The identified session that replaced `lost`, or None in time."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._reconnect_wait_s
        while True:
            session = self._hub.session_for(self._inverter_serial)
            if session is not None and session is not lost and getattr(session, "identity", None):
                return session
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            wait = getattr(self._hub, "wait_for_change", None)
            if wait is not None:
                await wait(min(remaining, 1.0))
            else:
                await asyncio.sleep(min(remaining, 0.05))

    def _add_session_identity(self, session: RegisterLink, body: dict) -> None:
        """Use the hub's handshake only when the fresh protocol still matches."""
        identity = getattr(session, "identity", None)
        if (
            isinstance(identity, DeviceIdentity)
            and identity.serial == self._inverter_serial
            and identity.protocol_number == body["protocolNumber"]
        ):
            body["deviceType"] = identity.device_type
            if identity.firmware.strip():
                # The classic switches require an exact match, including padding.
                body["firmware"] = (
                    identity.firmware
                    if identity.device_type in (0x3501, 0x2300)
                    else identity.firmware.strip()
                )

    async def _live_identity(
        self, session: RegisterLink, *, firmware: bool = True
    ) -> tuple[int, str | None] | None:
        """The device type and, when asked, the firmware text read just now,
        or None when a word is missing or malformed."""
        device = await session.read_registers(REG_DEVICE_TYPE, 1, timeout_s=self._timeout_s)
        build = None
        if firmware:
            words = await session.read_registers(
                REG_FIRMWARE, FIRMWARE_REGISTERS, timeout_s=self._timeout_s
            )
            if len(words) != FIRMWARE_REGISTERS or not all(
                type(w) is int and 0 <= w <= 0xFFFF for w in words
            ):
                return None
            build = words_to_ascii(words)
        if len(device) != 1 or type(device[0]) is not int:
            return None
        return device[0], build

    async def _live_allows(
        self, session: RegisterLink, protocol: int, key: str
    ) -> allowlist.AllowedKey | None:
        """The allowlist entry for `key` on the identity read just now
        (svitgrid D-4266): the device type and the firmware words."""
        live = await self._live_identity(session)
        return None if live is None else allowlist.allows(protocol, live[0], live[1], key)

    async def _write_classic_group(
        self, session: RegisterLink, setting: SmgSetting, value: float
    ) -> dict:
        """Read the live prerequisite last and verify the whole group after writing."""
        bulk = setting == P1_BULK
        protocol = 2 if setting in P2_RATINGS else 1
        pack = self._nominal_pack_voltage

        async def read_group():
            words = await session.read_registers(REG_PROTOCOL, 1, timeout_s=self._timeout_s)
            if words != [protocol] or type(words[0]) is not int:
                return None
            # D-4266: the key must be open on the identity read just now, and
            # each held word of the group must be one its key allows.
            live = await self._live_identity(session)
            if live is None or allowlist.allows(protocol, *live, setting.key) is None:
                return None
            if bulk:
                group = await _read_optional_word(session, setting, self._timeout_s)
                fields = (setting,)
            else:
                group = await _read_classic_ratings(session, self._timeout_s, protocol)
                fields = P2_RATINGS if protocol == 2 else P1_RATINGS
            for field, word in zip(fields, group or (), strict=False):
                allowed = allowlist.allows(protocol, *live, field.key)
                if allowed is not None and not allowed.accepts(word, pack=pack):
                    return None
            return group if self._hub.session_for(self._inverter_serial) is session else None

        async def ready():
            address, required = (322, 2) if bulk else (201, 1)
            words = await session.read_registers(address, 1, timeout_s=self._timeout_s)
            return (
                words == [required]
                and type(words[0]) is int
                and self._hub.session_for(self._inverter_serial) is session
            )

        async with self._group_lock:
            before = await read_group()
            if not before:
                return {"ok": False, "readBack": None, "message": "Unconfirmed inverter settings"}
            raw = setting.to_raw(value)
            target = before.copy()
            target[0 if bulk else setting.address - 320] = raw
            if not await ready():
                return {
                    "ok": False,
                    "readBack": None,
                    "message": "USER battery required" if bulk else "Standby required",
                }
            if before != target:
                try:
                    await session.write_register(setting.address, raw, timeout_s=self._timeout_s)
                except WriteRefused as err:
                    return {
                        "ok": False,
                        "readBack": None,
                        "message": str(err),
                        "refusal": err.reason,
                    }
                except (TransactionFailed, TimeoutError):
                    # A missing reply is inconclusive. Never resend the write.
                    pass
                if await read_group() != target or (bulk and not await ready()):
                    return {
                        "ok": False,
                        "readBack": None,
                        "message": "Unconfirmed setting change",
                    }
            return {"ok": True, "readBack": setting.to_display(raw)}

    async def _write_battery_row(
        self, session: RegisterLink, row: BatteryRow, value: float, *, held: bool = False
    ) -> dict:
        """Check identity, battery type and relations, write one word, then reread.

        A lost reply gets one readback and never a second write.
        """
        spec = row.spec
        pack = self._nominal_pack_voltage

        async def identity() -> tuple[int, int, allowlist.AllowedKey | None] | None:
            """The live protocol and device type when the row applies to
            them, with the allowlist entry that opens the row there."""
            number = await session.read_registers(REG_PROTOCOL, 1, timeout_s=self._timeout_s)
            device = await session.read_registers(REG_DEVICE_TYPE, 1, timeout_s=self._timeout_s)
            if (
                len(number) != 1
                or type(number[0]) is not int
                or number[0] not in row.row_protocols
                or len(device) != 1
                or type(device[0]) is not int
            ):
                return None
            allowed = None
            if allowlist.governs(number[0]):
                # D-4266: the allowlist decides, against the type and the
                # firmware read just now.
                build = None
                if allowlist.needs_firmware(number[0], row.key, device[0]):
                    live = await self._live_identity(session)
                    if live is None or live[0] != device[0]:
                        return None
                    build = live[1]
                allowed = allowlist.allows(number[0], device[0], build, row.key)
                if allowed is None:
                    return None
            elif not row.allows_device_type(device[0]):
                return None
            elif spec.firmware is not None:
                live = await self._live_identity(session)
                if live is None or live != (device[0], spec.firmware):
                    return None
            if self._hub.session_for(self._inverter_serial) is not session:
                return None
            return number[0], device[0], allowed

        async def read_words(protocol: int) -> dict[int, int]:
            words: dict[int, int] = {}
            for address in row.context(protocol):
                got = await session.read_registers(address, 1, timeout_s=self._timeout_s)
                if len(got) == 1 and type(got[0]) is int:
                    words[address] = got[0]
            return words

        raw = row.raw_for(value)
        if raw is None or not row.fits_pack(pack):
            return {"ok": False, "readBack": None, "message": "Invalid battery setting"}
        if held:
            return await self._battery_row_held(session, row, raw, identity, read_words)
        async with self._group_lock:
            return await self._battery_row_held(session, row, raw, identity, read_words)

    async def _battery_row_held(
        self, session: RegisterLink, row: BatteryRow, raw: int, identity, read_words
    ) -> dict:
        """`_write_battery_row` with the group lock held."""
        spec = row.spec
        pack = self._nominal_pack_voltage
        try:
            live = await identity()
            if live is None:
                return {"ok": False, "readBack": None, "message": "Inverter identity changed"}
            protocol, device, allowed = live
            before = await read_words(protocol)
        except (TransactionFailed, TimeoutError):
            return {"ok": False, "readBack": None, "message": "Unconfirmed inverter settings"}
        reason = row.refusal(before, raw, protocol=protocol, pack=pack, device_type=device)
        # D-4266: the identity's own codes or bounds, for the new and the
        # held word.
        if (
            reason is None
            and allowed is not None
            and not (
                allowed.accepts(raw, pack=pack) and allowed.accepts(before[row.address], pack=pack)
            )
        ):
            reason = "invalid value"
        if reason is not None:
            return {"ok": False, "readBack": None, "message": reason}
        if before[row.address] != raw:
            try:
                await session.write_register(row.address, raw, timeout_s=self._timeout_s)
            except WriteRefused as err:
                return {
                    "ok": False,
                    "readBack": None,
                    "message": str(err),
                    "refusal": err.reason,
                }
            except (TransactionFailed, TimeoutError):
                # A missing reply is inconclusive. Never resend the write.
                pass
            try:
                after = await read_words(protocol)
                same = await identity() == live
            except (TransactionFailed, TimeoutError):
                after, same = {}, False
            if (
                not same
                or after.get(row.address) != raw
                or not row.battery_allows(after.get(spec.battery_type_address))
            ):
                return {"ok": False, "readBack": None, "message": "Unconfirmed setting change"}
        return {"ok": True, "readBack": row.to_display(raw)}

    async def _write_window(self, session: RegisterLink, payload: dict) -> dict:
        """Serialize the three-word comparison, one-word edit and full readback."""
        setting = MANUAL_SMG_BY_KEY[payload["setting"]]
        base = WINDOW_BASE[setting.key]
        expected = [payload[field] for field in WINDOW_FIELDS]
        target = expected.copy()
        # The phone can sign an integral double. Convert only the validated
        # target to a Modbus word and leave the signed payload untouched.
        word = setting.to_raw(payload["value"])
        target[WINDOW_GROUPS[base].index(setting)] = word

        async def matches(values):
            words = await _read_window(session, base, self._timeout_s)
            if setting in P2_CONTROLS and await self._live_allows(session, 2, setting.key) is None:
                return False
            protocol = await session.read_registers(REG_PROTOCOL, 1, timeout_s=self._timeout_s)
            device = await session.read_registers(REG_DEVICE_TYPE, 1, timeout_s=self._timeout_s)
            return (
                self._hub.session_for(self._inverter_serial) is session
                and protocol == [payload["protocolNumber"]]
                and device == [payload["deviceType"]]
                and all(type(word) is int for word in words)
                and words == values
            )

        async with self._group_lock:
            if not await matches(expected):
                return {"ok": False, "readBack": None, "message": "Schedule or inverter changed"}
            if target != expected:
                try:
                    await session.write_register(setting.address, word, timeout_s=self._timeout_s)
                except WriteRefused as err:
                    return {
                        "ok": False,
                        "readBack": None,
                        "message": str(err),
                        "refusal": err.reason,
                    }
                except (TransactionFailed, TimeoutError):
                    # Reconcile a lost acknowledgement without sending another write.
                    pass
                if not await matches(target):
                    return {"ok": False, "readBack": None, "message": "Unconfirmed schedule change"}
            return {"ok": True, "readBack": word}

    async def _rule_write(
        self, session: RegisterLink, current: dict, command_name: str, payload: dict
    ) -> dict[str, Any]:
        """An Anenji rule write (svitgrid D-3873, ``smg_rule_write.py``).

        A cloud payload names this inverter and the unit the session reports
        now; a restore never lands on a replaced unit. The island scheduler
        names neither: it runs beside the unit.
        """
        request = parse_smg_rule_request(command_name, payload)
        if "inverterId" in payload and (
            not self._inverter_id or payload["inverterId"] != self._inverter_id
        ):
            raise SmgRuleRefused("identity_mismatch")
        if request.keys is not None:
            if "deviceType" not in current:
                raise SmgRuleRefused("identity_unknown")
            for field in ("protocolNumber", "deviceType", "firmware"):
                if field in payload and payload[field] != current.get(field):
                    raise SmgRuleRefused("identity_mismatch")
        if current["protocolNumber"] == 11 and "deviceType" not in current:
            # The island names no identity: read the type the rule is for.
            device = await session.read_registers(REG_DEVICE_TYPE, 1, timeout_s=self._timeout_s)
            if len(device) == 1 and type(device[0]) is int:
                current["deviceType"] = device[0]
        keys = request.keys or tuple(request.kind.bases)
        # svitgrid D-4092 (R-105): no public source backs these rows on 0x7804.
        # A restore writes back the unit's own prior value, so it still runs.
        if not request.restore and any(
            smg_no_public_source(
                current["protocolNumber"], current.get("deviceType"), key, current.get("firmware")
            )
            for key in keys
        ):
            raise SmgRuleRefused(NO_PUBLIC_SOURCE)
        if (
            command_name.endswith("_smg_soc_thresholds")
            and current["protocolNumber"] in (1, 2)
            and not request.values[0] < request.values[1]
        ):
            # Protocols 1 and 2 keep 343 < 341 < 342 from their vendor tables.
            # Com A11 and protocol 11 have no source for that order (R-105),
            # and a real protocol 4 unit holds 30 / 20 (svitgrid P-72).
            raise SmgRuleRefused("back_to_grid_not_below_back_to_battery")
        if command_name.endswith("_smg_soc_thresholds"):
            # The unit switches on these only with a Lib (BMS) battery type;
            # on any other type they do nothing (the cloud's battery_not_bms).
            # Com A11 keeps the type at 630 (D-4097).
            type_register = (
                SMG_A11_BATTERY_TYPE_REGISTER
                if current["protocolNumber"] in (3, 4, 5, 6)
                else SMG_BATTERY_TYPE_REGISTER
            )
            battery_type = await session.read_registers(type_register, 1, timeout_s=self._timeout_s)
            if battery_type != [SMG_BATTERY_LIB]:
                raise SmgRuleRefused("battery_not_bms")
        inner = SmgSettingsExecutor(
            link=session,
            protocol_number=current["protocolNumber"],
            nominal_pack_voltage=self._nominal_pack_voltage,
            # A restore needs the rows the source lock drops from the catalogue.
            device_type=None if request.restore else current.get("deviceType"),
            firmware=None if request.restore else current.get("firmware"),
            timeout_s=self._timeout_s,
        )
        # D-4097: on protocols 1, 2 and Com A11 the rule keys are battery
        # rows. They take the manual edit's checks, as on the S3.
        rows = [
            row
            for row in battery_rows_for(current, self._nominal_pack_voltage)
            if is_rule_key(row.key)
        ]
        executor = _RuleExecutor(self, session, inner, rows) if rows else inner
        async with self._group_lock:
            return await run_smg_rule_write(executor, request)

    async def read_sync_body(self) -> dict | None:
        """The settings snapshot body from the collector connected right now.

        Raises ``NoCollectorConnected`` while no collector reports this
        inverter's serial. See ``read_smg_sync_body`` for the rest.
        """
        session = self._hub.session_for(self._inverter_serial)
        if session is None:
            raise NoCollectorConnected(
                f"no collector connected for serial {self._inverter_serial!r}"
            )
        body = await read_smg_sync_body(session, timeout_s=self._timeout_s)
        if body is not None:
            self._add_session_identity(session, body)
        return body

    def _is_sumry_ges(self, session: RegisterLink) -> bool:
        """Whether the hub identified this session as the Anenji GES (D-3840).

        That unit refuses register 184 with exception 02, so it never reaches
        the SMG II path below. Its own executor re-reads the GES identity
        before every write.
        """
        identity = getattr(session, "identity", None)
        return (
            isinstance(identity, DeviceIdentity)
            and identity.is_sumry_ges
            and identity.serial == self._inverter_serial
        )

    async def _dispatch_ges(
        self, session: RegisterLink, command_name: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """The two settings commands on the Sumry/GES map, and nothing else.

        SMG II keys are unknown here, and every SMG II rule command is refused:
        the unit has no priority profile and no SMG II register.
        """
        ges = GesSettingsExecutor(session, timeout_s=self._timeout_s)
        async with self._group_lock:
            if command_name == "read_inverter_settings":
                return await ges.read()
            if command_name == "set_inverter_setting":
                return await ges.write(payload.get("setting"), payload.get("value"))
        raise NotImplementedError(f"command {command_name!r} is not supported on the Sumry/GES map")

    async def dispatch(
        self,
        command_name: str,
        payload: dict[str, Any],
        *,
        signing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if command_name == "read_inverter_settings":
            return await self._dispatch(command_name, payload)
        with self.writes.running():
            return await self._dispatch(command_name, payload)

    async def _dispatch(self, command_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        session = self._hub.session_for(self._inverter_serial)
        if session is None:
            raise NoCollectorConnected(
                f"no collector connected for serial {self._inverter_serial!r}"
            )
        # svitgrid P-72: the collector can dial in again mid-command. Every
        # transaction on the old session then fails. When nothing was
        # written and the new session serves the same unit, run the command
        # once more from the start, on the new session only. As on the S3.
        with _count_writes(session) as writes:
            try:
                return await self._dispatch_on(session, command_name, payload)
            except (TransactionFailed, TimeoutError):
                if writes.count:
                    raise
                failure = sys.exc_info()
        fresh = await self._session_after_loss(session)
        if fresh is None or not _same_unit(session, fresh):
            raise failure[1].with_traceback(failure[2])
        _LOGGER.warning("SMG %s: the collector reconnected; repeating once", command_name)
        return await self._dispatch_on(fresh, command_name, payload)

    async def _dispatch_on(
        self, session: RegisterLink, command_name: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if self._is_sumry_ges(session):
            return await self._dispatch_ges(session, command_name, payload)
        protocol_words = await session.read_registers(REG_PROTOCOL, 1, timeout_s=self._timeout_s)
        protocol_number = protocol_words[0] if protocol_words else 0
        current: dict[str, Any] = {"protocolNumber": protocol_number}
        self._add_session_identity(session, current)
        if command_name in SMG_RULE_COMMANDS:
            return await self._rule_write(session, current, command_name, payload)
        if command_name == "set_inverter_setting":
            key = payload.get("setting")
            if not isinstance(key, str):
                return {"ok": False, "readBack": None, "message": "Unknown setting"}
            # svitgrid D-4092 (R-105): the live device type decides, before any read.
            if smg_no_public_source(
                protocol_number, current.get("deviceType"), key, current.get("firmware")
            ):
                return {"ok": False, "readBack": None, "message": NO_PUBLIC_SOURCE_DETAIL}
            if key in MANUAL_SMG_BY_KEY and (
                not self._inverter_id
                or payload.get("inverterId") != self._inverter_id
                or not valid_manual_smg_target(payload)
            ):
                return {
                    "ok": False,
                    "readBack": None,
                    "message": "Invalid SMG setting or target",
                }
            if MANUAL_SMG_BY_KEY.get(key) in STRICT_A11_SETTINGS and (
                ("firmware" in payload) != ("firmware" in current)
            ):
                return {"ok": False, "readBack": None, "message": "Inverter identity changed"}
            # Compare with the session used below. Older clients omit these
            # fields. A supplied identity must be verifiable on this link.
            for field in ("protocolNumber", "deviceType", "firmware"):
                if field in payload and (
                    field not in current
                    or type(payload[field]) is not type(current[field])
                    or payload[field] != current[field]
                ):
                    return {"ok": False, "readBack": None, "message": "Inverter identity changed"}
            if key in WINDOW_BASE:
                return await self._write_window(session, payload)
            if key in BATTERY_BY_KEY:
                return await self._write_battery_row(session, BATTERY_BY_KEY[key], payload["value"])
            # D-4266: where the identity allows fewer words than the
            # catalogue (EyeBond 1972 lists discrete ratings for 0x7804),
            # a value outside them is refused before any read.
            choice = rating_choice(
                protocol_number, current.get("deviceType"), self._nominal_pack_voltage, key
            )
            if choice is not None and not choice.accepts_manual_value(payload.get("value")):
                return {
                    "ok": False,
                    "readBack": None,
                    "message": "writeRefusedOutOfRange:unsupported rating",
                }
        inner = SmgSettingsExecutor(
            link=session,
            protocol_number=protocol_number,
            nominal_pack_voltage=self._nominal_pack_voltage,
            device_type=current.get("deviceType"),
            firmware=current.get("firmware"),
            timeout_s=self._timeout_s,
        )
        # D-4266: each control joins the catalogue only where the allowlist
        # opens it on this identity, narrowed to its codes and bounds, and is
        # written only after the identity read just now opens it again.
        pack = self._nominal_pack_voltage
        if matches_p2_controls(current):
            if command_name == "set_inverter_setting" and MANUAL_SMG_BY_KEY.get(key) in P2_RATINGS:
                return await self._write_classic_group(
                    session, MANUAL_SMG_BY_KEY[key], payload["value"]
                )
            if (
                command_name == "set_inverter_setting"
                and MANUAL_SMG_BY_KEY.get(key) in P2_CONTROLS
                and await self._live_allows(session, 2, key) is None
            ):
                return {"ok": False, "readBack": None, "message": "Inverter identity changed"}
            inner.settings.extend(allowed_settings(current, P2_CONTROLS, pack))
        if matches_p1_controls(current):
            if command_name == "set_inverter_setting" and MANUAL_SMG_BY_KEY.get(key) in P1_CONTROLS:
                setting = MANUAL_SMG_BY_KEY[key]
                if setting in CLASSIC_RATINGS or setting == P1_BULK:
                    return await self._write_classic_group(session, setting, payload["value"])
                if await self._live_allows(session, 1, key) is None:
                    return {"ok": False, "readBack": None, "message": "Inverter identity changed"}
            inner.settings.extend(allowed_settings(current, P1_CONTROLS, pack))
        if matches_p11_priorities(current):
            # Read the type again: the allowlist opens the priority codes on
            # the types a public profile names them for.
            if command_name == "set_inverter_setting" and MANUAL_SMG_BY_KEY.get(key) in (
                P11_PRIORITIES
            ):
                live = await self._live_identity(session, firmware=False)
                # svitgrid D-4266: an entry that opens the priority for one
                # build needs the build read just now.
                if live is not None and allowlist.needs_firmware(protocol_number, key, live[0]):
                    live = await self._live_identity(session)
                if live is None or allowlist.allows(protocol_number, *live, key) is None:
                    return {"ok": False, "readBack": None, "message": "Inverter identity changed"}
            inner.settings.extend(allowed_settings(current, P11_PRIORITIES, pack))
        result = await inner.dispatch(command_name, payload)
        if command_name == "read_inverter_settings":
            # In cloud mode no settings mirror reaches the app, so the raw sync
            # spans travel with the read: the app's menu shows every program of
            # the inverter's own screen, most of them outside the catalogue. A
            # span read that fails leaves them out; the settings still answer.
            try:
                body = await read_smg_sync_body(
                    session, timeout_s=self._timeout_s, expected_protocol=protocol_number
                )
            except SmgProtocolChanged:
                # The catalogue also belongs to the previous layout.
                raise
            except Exception:  # noqa: BLE001 — the catalogue answer stands on its own
                body = None
            self._add_session_identity(session, result)
            if matches_p1_controls(current):
                with suppress(TransactionFailed, TimeoutError):
                    battery = await session.read_registers(322, 1, timeout_s=self._timeout_s)
                    if len(battery) == 1 and type(battery[0]) is int and 0 <= battery[0] <= 8:
                        result["batteryTypeRaw"] = battery[0]
                if result.get("batteryTypeRaw") != 2:
                    result["settings"].pop(P1_BULK.key, None)
            rows = battery_rows_for(current, self._nominal_pack_voltage)
            if rows:
                with suppress(TransactionFailed, TimeoutError):
                    battery = await session.read_registers(
                        rows[0].spec.battery_type_address, 1, timeout_s=self._timeout_s
                    )
                    if len(battery) == 1 and type(battery[0]) is int and 0 <= battery[0] <= 8:
                        result.setdefault("batteryTypeRaw", battery[0])
            for row in rows:
                # A word outside the row's range stays hidden, as on the S3.
                with suppress(TransactionFailed, TimeoutError):
                    word = await session.read_registers(row.address, 1, timeout_s=self._timeout_s)
                    if len(word) == 1 and row.contains(word[0]):
                        result["settings"][row.key] = row.to_display(word[0])
            # The app opens the hours of a second priority that is on only for
            # a host that says it writes them.
            if protocol_number in (3, 4, 5, 6):
                result["hoursWhileOn"] = True
            if body is not None:
                result["blocks"] = body["blocks"]
        return result
