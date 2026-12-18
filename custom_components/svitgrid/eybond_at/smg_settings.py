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
from dataclasses import dataclass, field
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
        return target == 0 or (start < end and (base != 318 or target in (1, 2)))
    return mode == 0


# Output and charger source priority, LCD programs 01 and 16 (svitgrid D-2304).
# Decision R-104 opens each map and code a public source supports; the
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


# Battery and HEL setting rows on SmartESS protocols 1, 2 and 11 (D-2304).
# `smg_classic_battery_settings.json` is a verbatim copy of
# `packages/inverter_protocol/smg-classic-battery-settings.json` in the
# svitgrid repository, which the Dart, C and TypeScript hosts also read. A row
# is written only when its identity matches, the battery type at 322 permits
# it and every relation still holds with the new value. The host confirms the
# change from a fresh read of the same words.
BATTERY_ROWS_MIN_S3 = (2, 207, 0)
BATTERY_TYPE_ADDRESS = 322

_DATA = json.loads((Path(__file__).parent / "smg_classic_battery_settings.json").read_text())
_NEEDS: dict[str, tuple[int, ...] | None] = {
    need: None if words is None else tuple(words) for need, words in _DATA["batteryRules"].items()
}


@dataclass(frozen=True)
class BatteryVariant:
    id: str
    protocol: int
    device_types: tuple[int, ...]
    firmware: str | None
    ful_offset: int
    relations: tuple[tuple[int, int, int], ...]


VARIANTS = {
    vid: BatteryVariant(
        vid,
        v["protocol"],
        tuple(v["deviceTypes"]),
        v["firmware"],
        v["fulOffset"],
        tuple((r["low"], r["high"], r["gap"]) for r in v["relations"]),
    )
    for vid, v in _DATA["variants"].items()
}


@dataclass(frozen=True)
class BatteryRow(SmgSetting):
    variant: str = ""
    step: int = 1
    zero_allowed: bool = False
    choices: tuple[int, ...] | None = None
    battery: str = "any"
    pack: int | None = None
    device_types: tuple[int, ...] = field(default=())

    @property
    def spec(self) -> BatteryVariant:
        return VARIANTS[self.variant]

    @property
    def is_measured_pack_setpoint(self) -> bool:
        return False

    def to_display(self, raw: int) -> float:
        value = round(raw * self.scale, self.decimals)
        return int(value) if self.decimals == 0 else value

    def contains(self, raw: int) -> bool:
        if type(raw) is not int:
            return False
        if self.choices is not None:
            return raw in self.choices
        if raw == 0 and self.zero_allowed:
            return True
        return self.raw_min <= raw <= self.raw_max and (raw - self.raw_min) % self.step == 0

    def raw_for(self, value: object) -> int | None:
        """The exact raw word for a display value, or None."""
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return None
        raw = round(value / self.scale)
        if abs(raw * self.scale - value) > 1e-6 or not self.contains(raw):
            return None
        return raw

    def accepts_manual_value(self, value: object) -> bool:
        return self.raw_for(value) is not None

    def applies_to(self, identity: dict) -> bool:
        """Protocol, device type and, for P1 and P2, the exact firmware."""
        spec = self.spec
        device = identity.get("deviceType")
        number = identity.get("protocolNumber")
        return (
            type(number) is int
            and number == spec.protocol
            and type(device) is int
            and device in (self.device_types or spec.device_types)
            and (spec.firmware is None or identity.get("firmware") == spec.firmware)
        )

    def fits_pack(self, nominal_pack_voltage: int | None) -> bool:
        return self.pack is None or nominal_pack_voltage == self.pack

    def battery_allows(self, battery_type: int | None) -> bool:
        need = _NEEDS[self.battery]
        return type(battery_type) is int and (need is None or battery_type in need)

    @property
    def relations(self) -> tuple[tuple[int, int, int], ...]:
        return tuple(r for r in self.spec.relations if self.address in r[:2])

    @property
    def context(self) -> tuple[int, ...]:
        """Every word the guarded edit reads: the row, 322 and the partners."""
        addresses = [self.address, BATTERY_TYPE_ADDRESS]
        for low, high, _ in self.relations:
            addresses += [low, high]
            if 326 in (low, high) and self.spec.ful_offset:
                addresses.append(324)
        return tuple(dict.fromkeys(addresses))

    def refusal(self, words: dict[int, int], raw: int) -> str | None:
        """Why the change from `words` to `raw` is refused, or None."""
        for address in self.context:
            if type(words.get(address)) is not int:
                return "unverified"
        if not self.contains(words[self.address]) or not self.contains(raw):
            return "invalid value"
        battery = raw if self.address == BATTERY_TYPE_ADDRESS else words[BATTERY_TYPE_ADDRESS]
        if not self.battery_allows(battery):
            return (
                "user_battery_required"
                if self.battery == "user"
                else "equalization_battery_required"
            )
        proposed = {**words, self.address: raw}

        def value(address: int) -> int:
            word = proposed[address]
            if address == 326 and word == 0 and self.spec.ful_offset:
                return proposed[324] - self.spec.ful_offset
            return word

        for low, high, gap in self.relations:
            if value(low) + gap > value(high):
                return "relation_violated"
        return None


BATTERY_ROWS: tuple[BatteryRow, ...] = tuple(
    BatteryRow(
        key=r["key"],
        address=r["address"],
        scale=r["scale"],
        unit=r["unit"],
        decimals=r["decimals"],
        raw_min=r["rawMin"],
        raw_max=r["rawMax"],
        risk=SmgRisk(r["risk"]),
        variant=r["variant"],
        step=r["step"],
        zero_allowed=r["zeroAllowed"],
        choices=None if r["choices"] is None else tuple(r["choices"]),
        battery=r["battery"],
        pack=r["pack"],
        device_types=tuple(r["deviceTypes"] or ()),
    )
    for r in _DATA["rows"]
)
BATTERY_BY_KEY = {row.key: row for row in BATTERY_ROWS}


def battery_rows_for(identity: dict, nominal_pack_voltage: int | None) -> list[BatteryRow]:
    return [
        row
        for row in BATTERY_ROWS
        if row.applies_to(identity) and row.fits_pack(nominal_pack_voltage)
    ]


class BatteryNeed:
    """The mirror check for 322: the stored battery type must permit the row."""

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


def smg_settings_for(*, protocol_number: int, nominal_pack_voltage: int) -> list[SmgSetting]:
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
    return [*classic_display, *_PACK_INDEPENDENT, *pack_dependent]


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


@dataclass(frozen=True)
class _Constraint:
    key: str
    low: int
    high: int
    # True when the values are acceptable.
    ok: Callable[[int, int], bool]


_CONSTRAINTS: tuple[_Constraint, ...] = (
    # Float must sit below bulk, or the pack never leaves absorption.
    _Constraint("floatBelowBulk", 325, 324, _strictly_below),
    # Bulk must sit below the overvoltage trip, or charging trips protection.
    _Constraint("bulkBelowOverVoltage", 324, 323, _strictly_below),
    # Equalization is a deliberate overcharge: above bulk, below the trip.
    _Constraint("bulkBelowEqualization", 324, 334, _strictly_below),
    _Constraint("equalizationBelowOverVoltage", 334, 323, _strictly_below),
    # Off-grid may run the pack lower than on mains, never higher.
    _Constraint("offGridCutoffBelowMainsCutoff", 329, 327, _strictly_below),
    # Cut off below the point we would have switched to utility, not above it.
    _Constraint("lowDcCutoffBelowBackToUtility", 343, 341, _strictly_below),
    # Return to battery only above the point we left it.
    _Constraint("backToUtilityBelowBackToBattery", 341, 342, _strictly_below),
)
# The same two SOC rules at the SmartESS addresses (protocols 3 to 6). The
# address ranges are disjoint, so a snapshot of one map skips the other's.
_SMARTESS_CONSTRAINTS: tuple[_Constraint, ...] = (
    _Constraint("lowDcCutoffBelowBackToUtility", 650, 647, _strictly_below),
    _Constraint("backToUtilityBelowBackToBattery", 647, 648, _strictly_below),
)


def validate_smg_settings(values: dict[int, int]) -> list[SmgConstraintViolation]:
    """Every cross-field constraint `values` violates.

    `values` is keyed by register address and holds RAW values. A constraint
    whose fields are not both present is skipped rather than failed, so a
    partial apply is validated on what it actually carries.

    Returns ALL violations rather than stopping at the first: these fields are
    interdependent, the write path is slow, and fixing them one at a time is a
    poor way to spend it.
    """
    violations: list[SmgConstraintViolation] = []
    for c in (*_CONSTRAINTS, *_SMARTESS_CONSTRAINTS):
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
