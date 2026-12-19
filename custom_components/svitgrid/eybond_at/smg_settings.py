"""The EASUN SMG II configuration block, as a catalogue.

Ported from `packages/inverter_protocol/lib/src/protocol/eybond_at/smg_settings.dart`
in the Flutter repo -- same addresses, same scales, same constraints. See that
file's docstring and `docs/inverter-research/2026-08-20-anenji-smg-ii-register-families.md`
(main svitgrid repo) for the provenance of every number here: serial
99432604107106, cross-checked against `syssi/esphome-smg-ii`.

## Ranges are measured, not assumed

Bounds come from the photographed nameplate (ANJ-4.2KW-24V-W-Pro: 24 VDC, AC
charger DC output 27 V at max 120 A) and from the 24 V lead-acid profile the
unit actually holds. A system voltage nobody has measured publishes NOTHING,
for the same reason an unrecognised protocol number decodes nothing: the 48 V
setpoint scale is unresolved, and a 2x error on a charge voltage is not a
display bug.

## The constraints that matter are between fields

Every value in a damaging configuration can be individually in range. A float
above a bulk never leaves absorption; a bulk above the overvoltage trip
charges straight into it; a low-DC cut-off above the back-to-utility SOC cuts
off before it ever switches. `validate_smg_settings` is where that lives.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path


class SmgRisk(StrEnum):
    """How much damage a wrong value here can do."""

    ROUTINE = "routine"
    """Wrong is annoying: a buzzer, a backlight, an output frequency."""

    PROTECTIVE = "protective"
    """Wrong can flatten or cook a battery pack."""


@dataclass(frozen=True)
class SmgSetting:
    """One writable configuration register."""

    key: str
    address: int

    # Raw register units per display unit. 0.1 means the register holds
    # decivolts and the user sees volts.
    scale: float
    unit: str
    decimals: int

    # Inclusive bounds, in RAW register units.
    raw_min: int
    raw_max: int

    risk: SmgRisk = SmgRisk.ROUTINE

    # True when raw_min/raw_max were scaled from another pack voltage rather
    # than measured. A derived bound is a claim about hardware nobody has
    # read, so it is checked against the device before any write (see
    # SmgSettingsExecutor).
    bounds_derived: bool = False

    # Shown but never written: no source gives its definition and bounds.
    read_only: bool = False

    @property
    def is_measured_pack_setpoint(self) -> bool:
        """A DC setpoint whose bounds were measured on the pack itself."""
        return (
            self.address != 606
            and self.key not in ("outputVoltageP1", "outputVoltageP2")
            and self.unit == "V"
            and self.risk is SmgRisk.PROTECTIVE
            and not self.bounds_derived
        )

    def fits_double_pack(self, raw: int | None) -> bool:
        """Whether `raw` is a setpoint of a pack with twice this one's voltage."""
        return (
            raw is not None
            and not self.contains(raw)
            and self.raw_min * 2 <= raw <= self.raw_max * 2
        )

    def to_display(self, raw: int) -> float:
        return raw * self.scale

    def to_raw(self, display: float) -> int:
        """Rounds rather than truncates.

        `32.4 / 0.1` is 323.99999999999994 in binary floating point, so
        truncating writes 323 -- 32.3 V -- for a setpoint the user typed as
        32.4 V. 18 values across the 24 V and 48 V voltage ranges do this, all
        of them protective DC setpoints, and all of them land 0.1 V LOW rather
        than raising anything. (28.2 V, the bench unit's bulk voltage, happens
        to divide exactly and is NOT an example.)
        """
        return round(display / self.scale)

    def contains(self, raw: int) -> bool:
        if self.key == "bulkTimeP1":
            return type(raw) is int and 0 <= raw <= 900 and raw % 5 == 0
        if self.unit == "HHMM":
            return type(raw) is int and 0 <= raw <= 2359 and raw % 100 < 60
        if self.address == 606 or self.key in ("outputVoltageP1", "outputVoltageP2"):
            return raw in (2200, 2300, 2400)
        if self.address == 607 or self.key in ("outputFrequencyP1", "outputFrequencyP2"):
            return raw in (5000, 6000)
        return self.raw_min <= raw <= self.raw_max

    def accepts_manual_value(self, value: object) -> bool:
        """Only whole display values from the menu, never rounded raw input."""
        return (
            type(value) in (int, float)
            and value
            in range(int(self.to_display(self.raw_min)), int(self.to_display(self.raw_max)) + 1)
            and self.contains(self.to_raw(value))
        )


# Settings whose meaning and bounds do not depend on pack voltage: currents in
# amps, SOC thresholds in percent, equalisation timers, the AC output, and the
# buzzer. Correct for every pack on this map.
_PACK_INDEPENDENT: tuple[SmgSetting, ...] = (
    # Nameplate: AC charger DC output 27 V, max 120 A (default 30 A).
    SmgSetting(
        key="maxChargeCurrent",
        address=332,
        scale=0.1,
        unit="A",
        decimals=1,
        raw_min=0,
        raw_max=1200,  # 600 = 60.0 A
    ),
    SmgSetting(
        key="maxMainsChargeCurrent",
        address=333,
        scale=0.1,
        unit="A",
        decimals=1,
        raw_min=0,
        raw_max=1200,  # 300 = 30.0 A
    ),
    # -- protection ----------------------------------------------------------
    SmgSetting(
        key="socBackToUtility",
        address=341,
        scale=1.0,
        unit="%",
        decimals=0,
        raw_min=0,
        raw_max=100,
        risk=SmgRisk.PROTECTIVE,  # 20
    ),
    SmgSetting(
        key="socBackToBattery",
        address=342,
        scale=1.0,
        unit="%",
        decimals=0,
        raw_min=0,
        raw_max=100,
        risk=SmgRisk.PROTECTIVE,  # 30
    ),
    SmgSetting(
        key="socLowDcCutoff",
        address=343,
        scale=1.0,
        unit="%",
        decimals=0,
        raw_min=0,
        raw_max=100,
        risk=SmgRisk.PROTECTIVE,  # 15
    ),
    # -- equalization ----------------------------------------------------------
    SmgSetting(
        key="equalizationEnabled",
        address=313,
        scale=1.0,
        unit="",
        decimals=0,
        raw_min=0,
        raw_max=1,  # 0 = disabled
    ),
    SmgSetting(
        key="equalizationMinutes",
        address=335,
        scale=1.0,
        unit="min",
        decimals=0,
        raw_min=5,
        raw_max=900,  # 60
    ),
    SmgSetting(
        key="equalizationTimeoutMinutes",
        address=336,
        scale=1.0,
        unit="min",
        decimals=0,
        raw_min=5,
        raw_max=900,  # 120
    ),
    SmgSetting(
        key="equalizationIntervalDays",
        address=337,
        scale=1.0,
        unit="d",
        decimals=0,
        raw_min=0,
        raw_max=90,  # 30
    ),
    # -- output ----------------------------------------------------------
    SmgSetting(
        key="outputVoltage",
        address=320,
        scale=0.1,
        unit="V",
        decimals=1,
        raw_min=2000,
        raw_max=2400,  # 2300 = 230.0 V
    ),
    SmgSetting(
        key="outputFrequency",
        address=321,
        scale=0.01,
        unit="Hz",
        decimals=2,
        raw_min=5000,
        raw_max=6000,  # 5000 = 50.00 Hz
    ),
    # -- device ----------------------------------------------------------
    SmgSetting(
        key="buzzerMode",
        address=303,
        scale=1.0,
        unit="",
        decimals=0,
        raw_min=0,
        raw_max=3,  # 3 = faults only
    ),
)

# The six DC voltage setpoints, measured on the 24 V bench unit. Bench values
# in comments are what the unit held.
_PACK_DEPENDENT_24V: tuple[SmgSetting, ...] = (
    # -- charge profile ----------------------------------------------------------
    SmgSetting(
        key="maxChargeVoltage",
        address=324,
        scale=0.1,
        unit="V",
        decimals=1,
        raw_min=240,
        raw_max=320,
        risk=SmgRisk.PROTECTIVE,  # 282 = 28.2 V
    ),
    SmgSetting(
        key="floatChargeVoltage",
        address=325,
        scale=0.1,
        unit="V",
        decimals=1,
        raw_min=240,
        raw_max=300,
        risk=SmgRisk.PROTECTIVE,  # 270 = 27.0 V
    ),
    # -- protection ----------------------------------------------------------
    SmgSetting(
        key="batteryOverVoltage",
        address=323,
        scale=0.1,
        unit="V",
        decimals=1,
        raw_min=260,
        raw_max=340,
        risk=SmgRisk.PROTECTIVE,  # 320 = 32.0 V
    ),
    SmgSetting(
        key="lowVoltageCutoffOnMains",
        address=327,
        scale=0.1,
        unit="V",
        decimals=1,
        raw_min=190,
        raw_max=260,
        risk=SmgRisk.PROTECTIVE,  # 230 = 23.0 V
    ),
    SmgSetting(
        key="lowVoltageCutoffOffGrid",
        address=329,
        scale=0.1,
        unit="V",
        decimals=1,
        raw_min=180,
        raw_max=250,
        risk=SmgRisk.PROTECTIVE,  # 210 = 21.0 V
    ),
    # -- equalization ----------------------------------------------------------
    SmgSetting(
        key="equalizationVoltage",
        address=334,
        scale=0.1,
        unit="V",
        decimals=1,
        raw_min=240,
        raw_max=320,
        risk=SmgRisk.PROTECTIVE,  # 292 = 29.2 V
    ),
)

# Register 184 reports the protocol number. 11 is the EASUN/ISolar SMG II map,
# which is what the bench unit reads and what this catalogue describes.
smg_ii_protocol_number = 11

# Addresses of the six pack-dependent DC setpoints, for the doubling below.
_PACK_DEPENDENT_ADDRESSES = tuple(s.address for s in _PACK_DEPENDENT_24V)


def _scaled_from_24v(multiplier: int) -> tuple[SmgSetting, ...]:
    """The 24 V table restated for another pack, by scaling the bounds.

    The SCALE is not touched: register 324 holds 282 for 28.2 V on the bench
    unit, so this map is true volts at 0.1 V/LSB and stays that way. Only the
    accepted RANGE moves with the pack. (The 12 V-equivalent encoding belongs
    to the SRNE/EyBond map, a different protocol number on the same brand --
    do not carry that finding here.)
    """
    return tuple(
        SmgSetting(
            key=s.key,
            address=s.address,
            scale=s.scale,
            unit=s.unit,
            decimals=s.decimals,
            raw_min=s.raw_min * multiplier,
            raw_max=s.raw_max * multiplier,
            risk=s.risk,
            bounds_derived=True,
        )
        for s in _PACK_DEPENDENT_24V
    )


def _pack_dependent_for(nominal_pack_voltage: int) -> tuple[SmgSetting, ...]:
    if nominal_pack_voltage == 24:
        return _PACK_DEPENDENT_24V
    if nominal_pack_voltage == 48:
        return _scaled_from_24v(2)
    return ()


# Com A11 lists these three words only on maps 4 and 6.
OP2_SETTINGS = (
    SmgSetting("op2OutputA11", 609, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("op2OnHourA11", 610, 1, "h", 0, 0, 23, SmgRisk.PROTECTIVE),
    SmgSetting("op2OffHourA11", 611, 1, "h", 0, 0, 23, SmgRisk.PROTECTIVE),
)
# These words are independent of the 609–611 block and of each other.
_OVERLOAD = SmgSetting("op2OverloadWarningA11", 608, 1, "%", 0, 10, 100, SmgRisk.PROTECTIVE)
_INPUT = SmgSetting("acInputRangeA11", 677, 1, "", 0, 0, 2, SmgRisk.PROTECTIVE)
# Com A11 defines these five independent switches on protocols 3 through 6.
# Register 690 controls mains output with the power button off.
PROTECTION_A11_SETTINGS = (
    SmgSetting("overloadRestartA11", 682, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("overTempRestartA11", 683, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("overloadBypassA11", 684, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("dryContactModeA11", 689, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("autoMainsOutputA11", 690, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
)
OUTPUT_AND_TIME_A11 = (
    SmgSetting("outputVoltageA11", 606, 0.1, "V", 1, 2200, 2400, SmgRisk.PROTECTIVE),
    SmgSetting("outputFrequencyA11", 607, 0.01, "Hz", 2, 5000, 6000, SmgRisk.PROTECTIVE),
    SmgSetting("bulkTimeA11", 639, 1, "min", 0, 0, 900, SmgRisk.PROTECTIVE),
)
# GM6200 protocol 2 stores each mode separately from its decimal HHMM pair.
WINDOW_FIELDS = ("expectedMode", "expectedStart", "expectedEnd")
WINDOW_GROUPS = {
    mode: (
        SmgSetting(f"secondary{group}Mode{family}", mode, 1, "", 0, 0, limit, SmgRisk.PROTECTIVE),
        SmgSetting(
            f"secondary{group}Start{family}", start, 1, "HHMM", 0, 0, 2359, SmgRisk.PROTECTIVE
        ),
        SmgSetting(
            f"secondary{group}End{family}", start + 1, 1, "HHMM", 0, 0, 2359, SmgRisk.PROTECTIVE
        ),
    )
    for group, family, mode, start, limit in (
        ("Output", "A11", 602, 603, 3),
        ("Charge", "A11", 633, 634, 4),
        ("Output", "P2", 318, 345, 4),
        ("Charge", "P2", 319, 347, 4),
    )
}
A11_WINDOWS = (*WINDOW_GROUPS[602], *WINDOW_GROUPS[633])
P2_WINDOWS = (*WINDOW_GROUPS[318], *WINDOW_GROUPS[319])
WINDOW_BASE = {s.key: base for base, group in WINDOW_GROUPS.items() for s in group}
WINDOW_SETTINGS = tuple(s for group in WINDOW_GROUPS.values() for s in group)


def valid_window_change(setting: SmgSetting, payload: dict) -> bool:
    base = WINDOW_BASE[setting.key]
    values = [payload.get(field) for field in WINDOW_FIELDS]
    if not all(
        type(v) is int and s.contains(v) for s, v in zip(WINDOW_GROUPS[base], values, strict=True)
    ):
        return False
    mode, start, end = values
    target = payload.get("value")
    if not setting.accepts_manual_value(target):
        return False
    if setting.address == base:
        # Read SUF and ZEC but never enable export or assume a CT is installed.
        # A Com A11 window whose start is after its end crosses midnight: a
        # protocol 4 unit holds 23:00-07:00 switched on (svitgrid P-72). The
        # protocol 2 windows keep start before end; no unit shows a crossing.
        if target == 0:
            return True
        if base in (602, 633):
            return start != end
        return start < end and (base != 318 or target in (1, 2))
    return mode == 0


# Output and charger source priority, LCD programs 01 and 16 (svitgrid D-2304).
# Decision R-105 opens each map and code a public source supports; the
# sources are in svitgrid's docs/inverter-research/2026-12-17-anenji-ha-evidence.md.
# Com A11: 601 is 1 SUB, 2 SBU, 3 SUF and 632 is 1 SOF, 2 SNU, 3 OSO, 4 SOR.
A11_PRIORITIES = (
    SmgSetting("outputPriorityA11", 601, 1, "", 0, 1, 3, SmgRisk.PROTECTIVE),
    SmgSetting("chargerPriorityA11", 632, 1, "", 0, 1, 4, SmgRisk.PROTECTIVE),
)
# Com A11 battery rows on protocols 3 to 6 (D-2304). The ranges are the
# Com A11 ones: 642 0-500 A, 651 and 858 off or on, 653 and 654 0-900 min,
# 655 1-90 days.
BATTERY_A11 = (
    SmgSetting("maxDischargeCurrentA11", 642, 1, "A", 0, 0, 500, SmgRisk.PROTECTIVE),
    SmgSetting("equalizationEnabledA11", 651, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("equalizationMinutesA11", 653, 1, "min", 0, 0, 900, SmgRisk.PROTECTIVE),
    SmgSetting("equalizationTimeoutA11", 654, 1, "min", 0, 0, 900, SmgRisk.PROTECTIVE),
    SmgSetting("equalizationIntervalA11", 655, 1, "d", 0, 1, 90, SmgRisk.PROTECTIVE),
    SmgSetting("lithiumAutoActivationA11", 858, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
)
# SOC thresholds with the bounds of Svitgrid's protocol 4 catalogue. Com A11
# gives 650 no definition, so it is read for the constraints only.
SOC_A11 = (
    SmgSetting("socBackToUtility", 647, 1, "%", 0, 0, 100, SmgRisk.PROTECTIVE),
    SmgSetting("socBackToBattery", 648, 1, "%", 0, 0, 100, SmgRisk.PROTECTIVE),
    SmgSetting("socLowDcCutoff", 650, 1, "%", 0, 0, 100, SmgRisk.PROTECTIVE, read_only=True),
)
STRICT_A11_SETTINGS = (
    *OUTPUT_AND_TIME_A11,
    *PROTECTION_A11_SETTINGS,
    *BATTERY_A11,
    *A11_WINDOWS,
    *A11_PRIORITIES,
)
_SHARED_A11 = (_INPUT, *STRICT_A11_SETTINGS)
# Owner report and support archives in groove-max/ha-eybond-local#88.
# Other models share 0x3501. Match all three fields before offering a write.
P1_SWITCHES = (
    SmgSetting("overloadRestartP1", 308, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("overTempRestartP1", 309, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("overloadBypassP1", 310, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
)
P1_MODES = (
    SmgSetting("acInputRangeP1", 302, 1, "", 0, 0, 2, SmgRisk.PROTECTIVE),
    SmgSetting("buzzerModeP1", 303, 1, "", 0, 0, 3),
    SmgSetting("autoMainsOutputP1", 338, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
)
# LCD programs 08 and 09 in groove-max/ha-eybond-local's anenji_4200_protocol_1
# profile. Protocol 11 also uses 320 and 321 with a different catalogue.
P1_RATINGS = (
    SmgSetting("outputVoltageP1", 320, 0.1, "V", 1, 2200, 2400, SmgRisk.PROTECTIVE),
    SmgSetting("outputFrequencyP1", 321, 0.01, "Hz", 2, 5000, 6000, SmgRisk.PROTECTIVE),
)
P1_BULK = SmgSetting("bulkTimeP1", 330, 1, "min", 0, 0, 900, SmgRisk.PROTECTIVE)
P1_USER = SmgSetting("batteryTypeRaw", 322, 1, "", 0, 2, 2)
# 301 is 0 UTI, 1 SOL, 2 SBU, 3 SUB, 4 SUF and 331 is 1 CSO, 2 SNU, 3 OSO.
P1_PRIORITIES = (
    SmgSetting("outputPriorityP1", 301, 1, "", 0, 0, 4, SmgRisk.PROTECTIVE),
    SmgSetting("chargerPriorityP1", 331, 1, "", 0, 1, 3, SmgRisk.PROTECTIVE),
)
P1_CONTROLS = (*P1_SWITCHES, *P1_MODES, *P1_RATINGS, P1_BULK, *P1_PRIORITIES)
P1_FIRMWARE = "3501_A6250322v1"


def matches_p1_controls(identity: dict) -> bool:
    return (
        type(identity.get("protocolNumber")) is int
        and identity["protocolNumber"] == 1
        and type(identity.get("deviceType")) is int
        and identity["deviceType"] == 0x3501
        and identity.get("firmware") == P1_FIRMWARE
    )


# GM6200 protocol 2 uses some P1 addresses but has a separate catalogue.
P2_FIRMWARE = "2300_B0250426p1"
P2_RATINGS = (
    SmgSetting("outputVoltageP2", 320, 0.1, "V", 1, 2200, 2400, SmgRisk.PROTECTIVE),
    SmgSetting("outputFrequencyP2", 321, 0.01, "Hz", 2, 5000, 6000, SmgRisk.PROTECTIVE),
)
CLASSIC_RATINGS = (*P1_RATINGS, *P2_RATINGS)
# 301 is 1 SUB, 2 SBU, 3 SUF, 4 ZEC and 331 is 1 SOF, 2 SNU, 3 OSO, 4 SOR.
P2_PRIORITIES = (
    SmgSetting("outputPriorityP2", 301, 1, "", 0, 1, 4, SmgRisk.PROTECTIVE),
    SmgSetting("chargerPriorityP2", 331, 1, "", 0, 1, 4, SmgRisk.PROTECTIVE),
)
P2_CONTROLS = (
    *P2_WINDOWS,
    *P2_PRIORITIES,
    *P2_RATINGS,
    SmgSetting("acInputRangeP2", 302, 1, "", 0, 0, 2, SmgRisk.PROTECTIVE),
    SmgSetting("buzzerModeP2", 303, 1, "", 0, 0, 3),
    SmgSetting("powerSavingP2", 307, 1, "", 0, 0, 1),
    SmgSetting("overloadRestartP2", 308, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("overTempRestartP2", 309, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
    SmgSetting("overloadBypassP2", 310, 1, "", 0, 0, 1, SmgRisk.PROTECTIVE),
)
P2_WORDS = {s.address: s for s in P2_CONTROLS}


def matches_p2_controls(identity: dict) -> bool:
    return (
        type(identity.get("protocolNumber")) is int
        and identity["protocolNumber"] == 2
        and type(identity.get("deviceType")) is int
        and identity["deviceType"] == 0x2300
        and identity.get("firmware") == P2_FIRMWARE
    )


# Protocol 11 names these codes only on type 0x7803: 301 is 0 UTI, 1 SOL,
# 2 SBU, 3 SUB, 4 SUF and 331 is 1 CSO, 2 SNU, 3 OSO.
P11_PRIORITY_DEVICE_TYPE = 0x7803
P11_PRIORITIES = (
    SmgSetting("outputPriorityP11", 301, 1, "", 0, 0, 4, SmgRisk.PROTECTIVE),
    SmgSetting("chargerPriorityP11", 331, 1, "", 0, 1, 3, SmgRisk.PROTECTIVE),
)
P11_WORDS = {s.address: s for s in P11_PRIORITIES}
PRIMARY_PRIORITIES = (*P1_PRIORITIES, *P2_PRIORITIES, *A11_PRIORITIES, *P11_PRIORITIES)


def matches_p11_priorities(identity: dict) -> bool:
    return (
        type(identity.get("protocolNumber")) is int
        and identity["protocolNumber"] == smg_ii_protocol_number
        and type(identity.get("deviceType")) is int
        and identity["deviceType"] == P11_PRIORITY_DEVICE_TYPE
    )


# Battery and HEL setting rows on SmartESS protocols 1, 2, 3 to 6 and 11
# (D-2304). `smg_classic_battery_settings.json` is a verbatim copy of
# `packages/inverter_protocol/smg-classic-battery-settings.json` in the
# svitgrid repository, which the Dart, C and TypeScript hosts also read. A row
# is written only when its identity matches, the battery type (322, or 630 on
# Com A11) permits it, the rated cell count at 644 matches the pack when the
# row needs it, and every relation still holds with the new value. The host
# confirms the change from a fresh read of the same words.
BATTERY_ROWS_MIN_S3 = (2, 207, 0)
BATTERY_TYPE_ADDRESS = 322

_DATA = json.loads((Path(__file__).parent / "smg_classic_battery_settings.json").read_text())
_NEEDS: dict[str, tuple[int, ...] | None] = {
    need: None if words is None else tuple(words) for need, words in _DATA["batteryRules"].items()
}
_NEED_REFUSALS = {
    "any": "unverified",
    "equalization": "equalization_battery_required",
    "user": "user_battery_required",
    "userOrLib": "user_or_lib_battery_required",
}


def _per_pack(values: dict | None) -> dict[int, object]:
    return {} if values is None else {int(pack): value for pack, value in values.items()}


@dataclass(frozen=True)
class BatteryRelation:
    """`low + gap <= high` in raw words, on some protocols only."""

    low: int
    high: int
    gap: int
    pack_gap: dict[int, int] = field(default_factory=dict, hash=False)
    protocols: tuple[int, ...] | None = None

    def gap_for(self, pack: int | None) -> int:
        return self.pack_gap.get(pack, self.gap)

    def holds_on(self, protocol: int) -> bool:
        return self.protocols is None or protocol in self.protocols


@dataclass(frozen=True)
class BatteryVariant:
    id: str
    protocols: tuple[int, ...]
    # Empty: any readable device type.
    device_types: tuple[int, ...]
    firmware: str | None
    battery_type_address: int
    cells_address: int | None
    # `ful_address` holds 0 for FUL, read as ful_base - ful_offset[pack].
    ful_address: int
    ful_base: int
    ful_offset: dict[int, int] = field(hash=False)
    relations: tuple[BatteryRelation, ...]


VARIANTS = {
    vid: BatteryVariant(
        vid,
        tuple(v["protocols"]),
        tuple(v["deviceTypes"]),
        v["firmware"],
        v["batteryTypeAddress"],
        v["cellsAddress"],
        v["fulAddress"],
        v["fulBase"],
        _per_pack(v["fulOffset"]),
        tuple(
            BatteryRelation(
                r["low"],
                r["high"],
                r["gap"],
                _per_pack(r["packGap"]),
                None if r["protocols"] is None else tuple(r["protocols"]),
            )
            for r in v["relations"]
        ),
    )
    for vid, v in _DATA["variants"].items()
}


@dataclass(frozen=True)
class BatteryRow(SmgSetting):
    """One row. The catalogue row accepts the words of every pack and type it
    lists; `for_target` gives the row with one pack's and type's bounds."""

    variant: str = ""
    step: int = 1
    zero_allowed: bool = False
    choices: tuple[int, ...] | None = None
    battery: str = "any"
    packs: dict[int, tuple[int, int]] | None = field(default=None, hash=False)
    cells: bool = False
    device_types: tuple[int, ...] = field(default=())
    protocols: tuple[int, ...] = field(default=())
    type_max: tuple[tuple[int, ...], int] | None = None
    battery_cap: tuple[tuple[int, ...], int] | None = None
    stored_min: int | None = None
    # True once raw_min and raw_max belong to one pack and device type.
    bound: bool = False

    @property
    def spec(self) -> BatteryVariant:
        return VARIANTS[self.variant]

    @property
    def row_protocols(self) -> tuple[int, ...]:
        return self.protocols or self.spec.protocols

    @property
    def row_device_types(self) -> tuple[int, ...]:
        return self.device_types or self.spec.device_types

    @property
    def is_measured_pack_setpoint(self) -> bool:
        return False

    def to_display(self, raw: int) -> float:
        value = round(raw * self.scale, self.decimals)
        return int(value) if self.decimals == 0 else value

    def bounds(self, pack: int | None, device_type: int | None) -> tuple[int, int] | None:
        """Raw bounds for one pack and device type, or None when the row has none."""
        low, high = self.raw_min, self.raw_max
        if self.packs is not None:
            if pack not in self.packs:
                return None
            low, high = self.packs[pack]
        if self.type_max is not None and device_type in self.type_max[0]:
            high = self.type_max[1]
        return low, high

    def _all_bounds(self) -> list[tuple[int, int]]:
        if self.bound:
            return [(self.raw_min, self.raw_max)]
        packs = list(self.packs) if self.packs is not None else [None]
        raised = self.type_max[0][0] if self.type_max is not None else None
        return [self.bounds(pack, raised) for pack in packs]

    def accepts(self, raw: object, *, stored: bool) -> bool:
        """`raw` within the bounds; a stored word may also sit at or above stored_min."""
        if type(raw) is not int:
            return False
        if self.choices is not None:
            return raw in self.choices
        if raw == 0 and self.zero_allowed:
            return True
        for low, high in self._all_bounds():
            floor = self.stored_min if stored and self.stored_min is not None else low
            if floor <= raw <= high and (raw < low or (raw - low) % self.step == 0):
                return True
        return False

    def contains(self, raw: int) -> bool:
        return self.accepts(raw, stored=True)

    def raw_for(self, value: object) -> int | None:
        """The exact raw word for a new display value, or None."""
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return None
        raw = round(value / self.scale)
        if abs(raw * self.scale - value) > 1e-6 or not self.accepts(raw, stored=False):
            return None
        return raw

    def accepts_manual_value(self, value: object) -> bool:
        return self.raw_for(value) is not None

    def allows_device_type(self, device: object) -> bool:
        if type(device) is not int:
            return False
        types = self.row_device_types
        return 0 < device < 0xFFFF if not types else device in types

    def applies_to(self, identity: dict) -> bool:
        """Protocol, device type and, for P1 and P2, the exact firmware."""
        spec = self.spec
        number = identity.get("protocolNumber")
        return (
            type(number) is int
            and number in self.row_protocols
            and self.allows_device_type(identity.get("deviceType"))
            and (spec.firmware is None or identity.get("firmware") == spec.firmware)
        )

    def for_target(self, pack: int | None, device_type: int | None) -> BatteryRow | None:
        """This row with the bounds of `pack` and `device_type`, or None."""
        bounds = self.bounds(pack, device_type)
        if bounds is None:
            return None
        return replace(self, raw_min=bounds[0], raw_max=bounds[1], bound=True)

    def fits_pack(self, nominal_pack_voltage: int | None) -> bool:
        return self.packs is None or nominal_pack_voltage in self.packs

    def battery_allows(self, battery_type: int | None) -> bool:
        need = _NEEDS[self.battery]
        return type(battery_type) is int and (need is None or battery_type in need)

    def relations(self, protocol: int) -> tuple[BatteryRelation, ...]:
        spec = self.spec
        touched = {self.address}
        if self.address == spec.ful_base:
            touched.add(spec.ful_address)
        return tuple(
            r
            for r in spec.relations
            if r.holds_on(protocol) and (r.low in touched or r.high in touched)
        )

    def context(self, protocol: int) -> tuple[int, ...]:
        """Every word the guarded edit reads: the row, the battery type, the
        rated cell count when needed and the partners."""
        spec = self.spec
        addresses = {self.address, spec.battery_type_address}
        if self.cells and spec.cells_address is not None:
            addresses.add(spec.cells_address)
        for r in self.relations(protocol):
            addresses |= {r.low, r.high}
        if spec.ful_address in addresses:
            addresses.add(spec.ful_base)
        return tuple(sorted(addresses))

    def refusal(
        self,
        words: dict[int, int],
        raw: int,
        *,
        protocol: int,
        pack: int | None,
        device_type: int | None,
    ) -> str | None:
        """Why the change from `words` to `raw` is refused, or None."""
        spec = self.spec
        for address in self.context(protocol):
            if type(words.get(address)) is not int:
                return "unverified"
        if (
            self.cells
            and spec.cells_address is not None
            and (pack is None or words[spec.cells_address] * 12 != pack)
        ):
            return "cells_mismatch"
        target = self.for_target(pack, device_type)
        if target is None:
            return "invalid value"
        if not target.accepts(words[self.address], stored=True) or not target.accepts(
            raw, stored=False
        ):
            return "invalid value"
        battery = (
            raw if self.address == spec.battery_type_address else words[spec.battery_type_address]
        )
        if not self.battery_allows(battery):
            return _NEED_REFUSALS[self.battery]
        if (
            self.battery_cap is not None
            and battery in self.battery_cap[0]
            and raw > self.battery_cap[1]
        ):
            return "battery_type_cap"
        proposed = {**words, self.address: raw}
        full = spec.ful_offset.get(pack, 0)

        def value(address: int) -> int:
            word = proposed[address]
            if address == spec.ful_address and word == 0:
                return proposed[spec.ful_base] - full
            return word

        for r in self.relations(protocol):
            if value(r.low) + r.gap_for(pack) > value(r.high):
                return "relation_violated"
        return None


def _row(r: dict) -> BatteryRow:
    packs = None if r["packs"] is None else {int(p): tuple(b) for p, b in r["packs"].items()}
    low, high = (r["rawMin"], r["rawMax"]) if packs is None else packs[min(packs)]
    cap = lambda c: None if c is None else (tuple(c["types"]), c["rawMax"])  # noqa: E731
    return BatteryRow(
        key=r["key"],
        address=r["address"],
        scale=r["scale"],
        unit=r["unit"],
        decimals=r["decimals"],
        raw_min=low,
        raw_max=high,
        risk=SmgRisk(r["risk"]),
        variant=r["variant"],
        step=r["step"],
        zero_allowed=r["zeroAllowed"],
        choices=None if r["choices"] is None else tuple(r["choices"]),
        battery=r["battery"],
        packs=packs,
        cells=r["cells"],
        device_types=tuple(r["deviceTypes"] or ()),
        protocols=tuple(r["protocols"] or ()),
        type_max=cap(r["typeMax"]),
        battery_cap=cap(r["batteryCap"]),
        stored_min=r["storedMin"],
    )


BATTERY_ROWS: tuple[BatteryRow, ...] = tuple(_row(r) for r in _DATA["rows"])
BATTERY_BY_KEY = {row.key: row for row in BATTERY_ROWS}


def battery_rows_for(identity: dict, nominal_pack_voltage: int | None) -> list[BatteryRow]:
    """The rows for this identity, each with its pack's and type's bounds."""
    rows = []
    for row in BATTERY_ROWS:
        if row.applies_to(identity):
            target = row.for_target(nominal_pack_voltage, identity.get("deviceType"))
            if target is not None:
                rows.append(target)
    return rows


class BatteryNeed:
    """The mirror check for the battery type: the stored type must permit the row."""

    def __init__(self, row: BatteryRow):
        self._row = row

    def contains(self, raw: int) -> bool:
        return self._row.battery_allows(raw)


OPTIONAL_MANUAL_WORDS = {s.address: s for s in (_OVERLOAD, *_SHARED_A11, *P1_CONTROLS)}
MANUAL_SMG_BY_KEY = {
    s.key: s
    for s in (
        *OP2_SETTINGS,
        *OPTIONAL_MANUAL_WORDS.values(),
        *P2_CONTROLS,
        *P11_PRIORITIES,
        *BATTERY_ROWS,
    )
}


def is_manual_smg_write(command: str, payload: dict) -> bool:
    """Only the signed LAN settings route may dispatch these writes."""
    key = payload.get("setting")
    return command == "set_inverter_setting" and isinstance(key, str) and key in MANUAL_SMG_BY_KEY


def valid_manual_smg_target(payload: dict) -> bool:
    number = payload.get("protocolNumber")
    device = payload.get("deviceType")
    value = payload.get("value")
    setting = MANUAL_SMG_BY_KEY[payload["setting"]]
    if isinstance(setting, BatteryRow):
        return setting.applies_to(payload) and setting.accepts_manual_value(value)
    if setting in P2_CONTROLS:
        return matches_p2_controls(payload) and (
            valid_window_change(setting, payload)
            if setting in P2_WINDOWS
            else setting.accepts_manual_value(value)
        )
    if setting in P1_CONTROLS:
        return matches_p1_controls(payload) and setting.accepts_manual_value(value)
    if setting in P11_PRIORITIES:
        return matches_p11_priorities(payload) and setting.accepts_manual_value(value)
    return (
        type(number) is int
        and number in ((3, 4, 5, 6) if setting in _SHARED_A11 else (4, 6))
        and type(device) is int
        and 0 < device < 65535
        and (
            valid_window_change(setting, payload)
            if setting in WINDOW_SETTINGS
            else setting.accepts_manual_value(value)
        )
    )


# svitgrid D-4092 (R-105): protocol 11 device types on which no public source
# backs the general settings rows. The research records no write or readback
# of those rows on 0x7804; EyeBond lists only the 320 and 321 choices for it.
# 0x7801, 0x7901 and 0x7903 have the same gap and are not decided yet. The
# API, the app and the S3 hold the same rule.
P11_UNSOURCED_DEVICE_TYPES = frozenset({0x7804})
_P11_SOURCED_KEYS = frozenset({"outputVoltage", "outputFrequency"})
NO_PUBLIC_SOURCE = "no_public_source"
NO_PUBLIC_SOURCE_DETAIL = (
    "no_public_source:No public source confirms this setting on this model yet"
)


def smg_no_public_source(protocol_number: object, device_type: object, key: object) -> bool:
    """Whether no public source backs *key* on this unit. Only a known device
    type answers True."""
    return (
        type(protocol_number) is int
        and protocol_number == smg_ii_protocol_number
        and type(device_type) is int
        and device_type in P11_UNSOURCED_DEVICE_TYPES
        and isinstance(key, str)
        and key not in _P11_SOURCED_KEYS
    )


def smg_settings_for(
    *, protocol_number: int, nominal_pack_voltage: int, device_type: int | None = None
) -> list[SmgSetting]:
    """The writable catalogue for a device, or an empty list when we cannot say.

    Gated on the PROTOCOL NUMBER, not the model or the pack: register 184 is
    what selects the register map at runtime, and picking a map by brand or
    model name is what produced a wrong map for this family once already.

    A pack voltage with no bounds table still gets every pack-independent
    setting, because those are correct regardless of what the battery is.
    """
    classic_display = [
        SmgSetting("backlight", 305, 1, "", 0, 0, 1),
        SmgSetting("autoReturn", 306, 1, "", 0, 0, 1),
    ]
    if protocol_number in (1, 2):
        return classic_display
    # Com A11 lists only 0 (timed off) and 1 (always on) for register 679.
    if protocol_number in (3, 4, 5, 6):
        return [
            *((_OVERLOAD, *OP2_SETTINGS) if protocol_number in (4, 6) else ()),
            *_SHARED_A11,
            SmgSetting("buzzerModeA11", 678, 1, "", 0, 0, 3),
            SmgSetting("backlight", 679, 1, "", 0, 0, 1),
            SmgSetting("autoReturn", 680, 1, "", 0, 0, 1),
            SmgSetting("powerSavingA11", 681, 1, "", 0, 0, 1),
            *SOC_A11,
        ]
    if protocol_number != smg_ii_protocol_number:
        return []
    pack_dependent = _pack_dependent_for(nominal_pack_voltage)
    return [
        s
        for s in (*classic_display, *_PACK_INDEPENDENT, *pack_dependent)
        if not smg_no_public_source(protocol_number, device_type, s.key)
    ]


@dataclass(frozen=True)
class SmgConstraintViolation:
    """A combination the device would accept but a battery would not survive."""

    # The registers involved, so the UI can mark both.
    addresses: tuple[int, int]
    key: str

    def __str__(self) -> str:  # pragma: no cover - debug aid only
        return f"SmgConstraintViolation({self.key}, registers {self.addresses})"


def _strictly_below(a: int, b: int) -> bool:
    return a < b


def _below_or_equal(a: int, b: int) -> bool:
    return a <= b


@dataclass(frozen=True)
class _Constraint:
    key: str
    low: int
    high: int
    # True when the values are acceptable.
    ok: Callable[[int, int], bool]
    # The fixture's name for `ok`: "strictlyBelow" or "belowOrEqual".
    rule: str = "strictlyBelow"


_CONSTRAINTS: tuple[_Constraint, ...] = (
    # Float must sit below bulk, or the pack never leaves absorption.
    _Constraint("floatBelowBulk", 325, 324, _strictly_below),
    # Bulk must sit below the overvoltage trip, or charging trips protection.
    _Constraint("bulkBelowOverVoltage", 324, 323, _strictly_below),
    # Equalization is a deliberate overcharge: at or above bulk, below the
    # trip. Equal to bulk is the normal "no equalization" state: an ANJ-11KW
    # on a lithium type holds the same voltage in both (2026-12-19).
    _Constraint("bulkBelowEqualization", 324, 334, _below_or_equal, "belowOrEqual"),
    _Constraint("equalizationBelowOverVoltage", 334, 323, _strictly_below),
    # Off-grid may run the pack lower than on mains, never higher.
    _Constraint("offGridCutoffBelowMainsCutoff", 329, 327, _strictly_below),
    # Cut off below the point we would have switched to utility, not above it.
    _Constraint("lowDcCutoffBelowBackToUtility", 343, 341, _strictly_below),
    # No rule orders back-to-utility (341) before back-to-battery (342): no
    # open source states it on protocol 11 (R-105), owner decision 2026-12-19.
)
# The cut-off rule at the SmartESS addresses (protocols 3 to 6). The address
# ranges are disjoint, so a snapshot of one map skips the other's. 647 and 648
# have no order rule either: a real protocol 4 unit holds 30 / 20.
_SMARTESS_CONSTRAINTS: tuple[_Constraint, ...] = (
    _Constraint("lowDcCutoffBelowBackToUtility", 650, 647, _strictly_below),
)


def validate_smg_settings(
    values: dict[int, int], *, only: int | None = None
) -> list[SmgConstraintViolation]:
    """Every cross-field constraint `values` violates.

    `values` is keyed by register address and holds RAW values. A constraint
    whose fields are not both present is skipped rather than failed, so a
    partial apply is validated on what it actually carries.

    Returns ALL violations rather than stopping at the first: these fields are
    interdependent, the write path is slow, and fixing them one at a time is a
    poor way to spend it.

    With `only`, checks only the constraints that involve that address. A
    write answers only for the rules on the register it changes: a rule
    already broken between two other registers is not its fault, and must not
    block it (ANJ-11KW, 2026-12-19).
    """
    violations: list[SmgConstraintViolation] = []
    for c in (*_CONSTRAINTS, *_SMARTESS_CONSTRAINTS):
        if only is not None and only not in (c.low, c.high):
            continue
        low = values.get(c.low)
        high = values.get(c.high)
        if low is None or high is None:
            continue
        if not c.ok(low, high):
            violations.append(SmgConstraintViolation(addresses=(c.low, c.high), key=c.key))
    return violations


def unevaluatable_constraints_for(address: int, values: dict[int, int]) -> list[tuple[str, int]]:
    """`(constraint key, missing register)` for every constraint involving
    `address` that `values` cannot evaluate.

    `validate_smg_settings` SKIPS a constraint whose two fields are not both
    present. That is right for describing a partial snapshot and wrong for
    authorising a write: the skipped comparison is precisely the one protecting
    the pack, and a short read makes it disappear silently. A caller about to
    write `address` uses this to refuse instead of proceeding on constraints
    that were never checked.

    Reports every missing partner rather than the first, for the same reason
    `validate_smg_settings` reports every violation: the write path is slow.
    """
    missing: list[tuple[str, int]] = []
    for c in (*_CONSTRAINTS, *_SMARTESS_CONSTRAINTS):
        if c.low == address:
            partner = c.high
        elif c.high == address:
            partner = c.low
        else:
            continue
        if partner not in values:
            missing.append((c.key, partner))
    return missing


def constraint_address_pairs_for_testing() -> list[tuple[int, int]]:
    """The `(low, high)` register-address pair behind every constraint.

    Exists only for `test_smg_settings.py`, which asserts none of these pairs
    crosses the pack-dependent (the six DC voltage setpoints) / pack-independent
    boundary. That partition is why `SmgSettingsExecutor.apply` can safely strip
    unconfirmed pack-dependent addresses before calling `validate_smg_settings`:
    a pack-independent write can never combine with a stripped value to hide a
    real hazard, because no constraint here expresses such a combination. If a
    future constraint ever spans both groups, that stripping would make it
    silently unevaluatable while the group is unconfirmed -- exactly when it
    matters most -- and this test is what is meant to catch that before it
    ships.
    """
    return [(c.low, c.high) for c in _CONSTRAINTS]


def constraint_rules_for_testing() -> list[tuple[str, int, int, str]]:
    """`(key, low, high, rule)` for every constraint, classic map first, for
    the conformance test against the fixture."""
    return [(c.key, c.low, c.high, c.rule) for c in (*_CONSTRAINTS, *_SMARTESS_CONSTRAINTS)]
