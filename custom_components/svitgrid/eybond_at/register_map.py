"""Register maps, keyed by the protocol number the device reports.

── Why this is a dispatch table and not a constant ───────────────────────
Anenji spans at least two register maps. `srne_anenji_12k` is hardware-proven
on the SRNE ASF-HF map; the SmartESS family clones EASUN/ISolar SMG II. And
inside SMG II the map is versioned: register 184 carries a protocol number,
and the meaning of the telemetry block changes with it.

Our bench unit reports **11**. The most complete published SMG II map
documents protocols **3 to 6** and calls register 202 "Total Grid Current" --
which would make an idle inverter draw 238 A. On protocol 11 it is AC
voltage, and reads 228.4 V. Neither source is wrong; they describe different
versions of the same product line.

Protocol 4 (the 8/11 kW units) uses that table. The Anenji expert verified
the Com A11 map on hardware. Protocols 3, 5, and 6 each use the applicable
rows from that map. An unrecognised protocol publishes no readings.

── Confidence is part of the map ─────────────────────────────────────────
The bench unit ran from a wall socket with no battery, no panels, and no
load, so those registers read zero. Zero is **undecidable**, not evidence.
Fields verified against live values on hardware are `CONFIRMED`; fields whose
address comes from a map that matched our hardware everywhere it could be
checked, but which we have not yet exercised, are `IDENTIFIED`.

Source for the addresses: `syssi/esphome-smg-ii`, cross-checked register for
register against our own capture -- including all 18 configuration registers,
which decode as a coherent 24 V lead-acid charge profile. See
`docs/inverter-research/2026-08-20-anenji-smg-ii-register-families.md` in the
main svitgrid repo.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from .modbus_rtu import to_signed

# The collector answered 15-register reads happily and the vendor cloud never
# asked for more than 15 in one go, so 32 is a conservative ceiling.
MAX_BLOCK_REGISTERS = 32
# Registers closer than this are merged into one read: one extra round trip
# costs more than a few wasted words at 9600 baud.
MAX_BLOCK_GAP = 8


class Confidence(Enum):
    CONFIRMED = auto()
    """Verified against a live value on real hardware."""

    IDENTIFIED = auto()
    """Address known from a map that matched our hardware; not yet exercised."""


@dataclass(frozen=True)
class FieldSpec:
    field: str
    address: int
    scale: float = 1.0
    signed: bool = False
    unit: str = ""
    confidence: Confidence = Confidence.IDENTIFIED


class OutputMode(Enum):
    """How this inverter is wired into the installation.

    Read from the device, never configured. Measured values from
    `syssi/esphome-smg-ii` register 300; our bench unit reports SINGLE.

    This is what decides whether three Anenji are three independent units, a
    parallel bank sharing one battery, or one-per-phase of a three-phase
    supply -- and the inverter knows, so nobody has to be asked.
    """

    SINGLE = 0
    PARALLEL = 1
    PHASE_P1 = 2
    PHASE_P2 = 3
    PHASE_P3 = 4
    UNKNOWN = -1

    @classmethod
    def from_raw(cls, value: int | None) -> OutputMode:
        if value is None:
            return cls.UNKNOWN
        try:
            return cls(value)
        except ValueError:
            return cls.UNKNOWN

    @property
    def is_three_phase_member(self) -> bool:
        return self in (self.PHASE_P1, self.PHASE_P2, self.PHASE_P3)

    @property
    def phase_index(self) -> int | None:
        """1, 2 or 3 for a three-phase member; None otherwise."""
        return {self.PHASE_P1: 1, self.PHASE_P2: 2, self.PHASE_P3: 3}.get(self)


@dataclass(frozen=True)
class RegisterMap:
    name: str
    protocol_numbers: tuple[int, ...]
    fields: tuple[FieldSpec, ...]
    # Where this protocol version keeps the output mode. Protocol 11 uses 300;
    # protocols 3-6 document it at 600, so it is per-map rather than a constant.
    topology_register: int | None = None
    max_register_gap: int = MAX_BLOCK_GAP
    # Fields a reading must carry before it is stored, on top of the add-on's
    # CORE_PAYLOAD_FIELDS. Empty on every SMG II map.
    core_fields: frozenset[str] = frozenset()
    # Battery power is volts times the decoded current, rounded half away
    # from zero, because the map has no signed battery-power register.
    battery_power_from_volts_amps: bool = False
    # Grid power is the sum of the gridPowerL1 and gridPowerL2 fields. It is
    # set only when both legs were read.
    grid_power_from_legs: bool = False

    def decode_block(self, base_address: int, words: list[int]) -> dict[str, float]:
        """Decode the fields this block covers. Others are simply absent.

        A partial block yields partial results rather than raising: a short
        read is a transport problem, and inventing zeros for the missing
        fields would publish a reading that looks complete.
        """
        end = base_address + len(words)
        values: dict[str, float] = {}
        for spec in self.fields:
            if not base_address <= spec.address < end:
                continue
            raw = words[spec.address - base_address]
            if spec.signed:
                raw = to_signed(raw)
            # + 0.0 turns the -0.0 of a negative scale into 0.0.
            values[spec.field] = raw * spec.scale + 0.0
        return values

    def read_plan(
        self,
        max_count: int = MAX_BLOCK_REGISTERS,
        max_gap: int = MAX_BLOCK_GAP,
    ) -> list[tuple[int, int]]:
        """Contiguous `(address, count)` reads covering every field."""
        addresses = sorted({spec.address for spec in self.fields})
        if not addresses:
            return []
        plan: list[tuple[int, int]] = []
        start = previous = addresses[0]
        for address in addresses[1:]:
            too_far = address - previous > min(max_gap, self.max_register_gap)
            too_big = address - start + 1 > max_count
            if too_far or too_big:
                plan.append((start, previous - start + 1))
                start = address
            previous = address
        plan.append((start, previous - start + 1))
        return plan


# Protocols 1, 2 and 11 share this layout, each measured on its own hardware.
#
# 11 is the bench ANJ-4.2KW-24V (serial 99432604107106, 2026-08-20/21). 1 is a
# customer's ANJ-5KW (device type 0x3501, serial 99432507102679, 2026-08-29),
# captured by the mobile app's unknown-protocol register sweep: every field
# below decoded to a plausible value and none conflicted -- 200.5 V mains,
# 50.02 Hz, 199.7 V output, 28.8 V battery, 100 % SOC, 28 C.
#
# 2 is a customer's ANJ-6200W-48PL-WIFI (device type 0x2300, serial
# 92632510103538, 2026-11-06), captured the same way and compared with the
# owner's SmartESS screen three minutes later. The protocol-4 map read 0 % SOC
# and 2388 C on it.
#
# Corroborated by the SMG II RS232 map (syssi/esphome-smg-ii), which agrees on
# all 24 registers it assigns. The published 8/11 kW map for protocols 3-6 was
# tested against the same frame and REFUTED -- it puts frequency at 227 (would
# read 0.28 Hz) and temperature at 231 (340 C) -- which is why 3-6 stay absent.
#
# One value is unexplained and deliberately not acted on: register 215 read
# 28.8 V on a unit catalogued as 48 V. It is published as measured; nothing
# here rescales it.
SMG_II_PROTOCOL_11 = RegisterMap(
    name="EASUN/ISolar SMG II, protocols 1, 2 and 11",
    protocol_numbers=(1, 2, 11),
    topology_register=300,
    fields=(
        FieldSpec("runningState", 201),
        FieldSpec("gridVoltageL1", 202, 0.1, unit="V", confidence=Confidence.CONFIRMED),
        FieldSpec("gridFrequency", 203, 0.01, unit="Hz", confidence=Confidence.CONFIRMED),
        FieldSpec("gridPower", 204, unit="W", signed=True),
        FieldSpec("loadVoltageL1", 210, 0.1, unit="V", confidence=Confidence.CONFIRMED),
        FieldSpec("loadPower", 213, unit="W", signed=True),
        FieldSpec("batteryVoltage", 215, 0.1, unit="V"),
        FieldSpec("batteryCurrent", 216, 0.1, signed=True, unit="A"),
        FieldSpec("batteryPower", 217, unit="W", signed=True),
        # PV is published as one AVERAGE triple on this protocol, not per
        # string. There is no pv2Voltage to read.
        FieldSpec("pv1Voltage", 219, 0.1, unit="V"),
        FieldSpec("pv1Current", 220, 0.1, unit="A"),
        FieldSpec("pv1Power", 223, unit="W"),
        FieldSpec("inverterTemperature", 227, unit="°C", confidence=Confidence.CONFIRMED),
        FieldSpec("batterySoc", 229, unit="%"),
    ),
)

# Protocol 4 is the SMG II 8/11 kW "phase-block" layout, ported from
# `smgIiProtocol4` in the svitgrid monorepo (inverter_protocol eybond_at
# register_map.dart); keep the two in step.
#
# Captured 2026-10-25 from a customer's ANJ-11KW (device type 0x8401, serial
# 92B32604100658) by the unknown-protocol sweep, off grid and idle. Registers
# 200-263 matched the per-protocol table in gagara/easun-smg-ii-ha-config word
# for word, including every "not used" gap: 201 = 3 (Off-Grid), 227 = 50.00 Hz,
# 231 = 36 C, 252-255 = the output block, 202-206 = 0 with no mains. That is
# the same table protocol 1 REFUTED, so the layout really does change with the
# protocol number.
#
# Telemetry lives in per-line blocks rather than at 202-229:
#
# * Grid voltage and power come from L1 (338, 340). 202 is grid CURRENT here.
# * Load is the total output active power (254), signed: it read -1 W at idle.
# * PV is two strings (351-353, 389-391), not one average.
# * Battery current is positive while charging, matching protocol 11's 216.
#
# Every field is IDENTIFIED: the capture window did not reach the battery, L1
# or PV blocks, and the values it did carry were never compared with the
# inverter's display. Protocols 3, 5 and 6 share most of this table but no
# device has reported them, so they stay out.
SMG_II_PROTOCOL_4 = RegisterMap(
    name="EASUN/ISolar SMG II 8/11 kW, protocol 4",
    protocol_numbers=(4,),
    topology_register=600,
    fields=(
        FieldSpec("runningState", 201),
        FieldSpec("gridFrequency", 203, 0.01, unit="Hz"),
        FieldSpec("inverterTemperature", 231, unit="°C"),
        FieldSpec("loadPower", 254, unit="W", signed=True),
        FieldSpec("batteryVoltage", 277, 0.1, unit="V"),
        FieldSpec("batteryCurrent", 278, 0.1, signed=True, unit="A"),
        FieldSpec("batteryPower", 279, unit="W", signed=True),
        FieldSpec("batterySoc", 280, unit="%"),
        FieldSpec("gridVoltageL1", 338, 0.1, unit="V"),
        FieldSpec("gridPower", 340, unit="W", signed=True),
        FieldSpec("loadVoltageL1", 346, 0.1, unit="V"),
        FieldSpec("pv1Voltage", 351, 0.1, unit="V"),
        FieldSpec("pv1Current", 352, 0.1, unit="A"),
        FieldSpec("pv1Power", 353, unit="W"),
        FieldSpec("pv2Voltage", 389, 0.1, unit="V"),
        FieldSpec("pv2Current", 390, 0.1, unit="A"),
        FieldSpec("pv2Power", 391, unit="W"),
    ),
)

# Com A11 (Modbus_RTU Communication Description, 2024-11).
_COM_A11_COMMON = (
    FieldSpec("runningState", 201),
    FieldSpec("gridFrequency", 203, 0.01, signed=True, unit="Hz"),
    FieldSpec("inverterTemperature", 231, signed=True, unit="°C"),
    FieldSpec("batteryVoltage", 277, 0.1, signed=True, unit="V"),
    FieldSpec("batteryCurrent", 278, 0.1, signed=True, unit="A"),
    FieldSpec("batteryPower", 279, signed=True, unit="W"),
    FieldSpec("batterySoc", 280, unit="%"),
    FieldSpec("gridVoltageL1", 338, 0.1, signed=True, unit="V"),
    FieldSpec("gridPower", 340, signed=True, unit="W"),
    FieldSpec("loadVoltageL1", 346, 0.1, signed=True, unit="V"),
    FieldSpec("pv1Voltage", 351, 0.1, signed=True, unit="V"),
    FieldSpec("pv1Current", 352, 0.1, signed=True, unit="A"),
    FieldSpec("pv1Power", 353, signed=True, unit="W"),
)
_COM_A11_LOAD_L1 = FieldSpec("loadPower", 348, signed=True, unit="W")

# Register 339 has no applicability, so separate mains voltage and power.
SMG_II_PROTOCOL_3 = RegisterMap(
    name="SMG II, protocol 3",
    protocol_numbers=(3,),
    topology_register=600,
    max_register_gap=1,
    fields=(
        *_COM_A11_COMMON,
        _COM_A11_LOAD_L1,
        FieldSpec("pv2Voltage", 389, 0.1, signed=True, unit="V"),
        FieldSpec("pv2Current", 390, 0.1, signed=True, unit="A"),
        FieldSpec("pv2Power", 391, signed=True, unit="W"),
    ),
)

SMG_II_PROTOCOL_5 = RegisterMap(
    name="SMG II, protocol 5",
    protocol_numbers=(5,),
    topology_register=600,
    max_register_gap=1,
    fields=(*_COM_A11_COMMON, _COM_A11_LOAD_L1),
)

SMG_II_PROTOCOL_6 = RegisterMap(
    name="SMG II, protocol 6",
    protocol_numbers=(6,),
    topology_register=600,
    max_register_gap=1,
    fields=(*_COM_A11_COMMON, FieldSpec("loadPower", 254, signed=True, unit="W")),
)

# Anenji GES48120M250-500P, the Sumry/GES 0x7530 map (svitgrid D-3840).
# Ported from `sumryGes12kw` in the svitgrid monorepo (inverter_protocol
# eybond_at register_map.dart); keep the two in step.
#
# Not in PLATFORMS: register 184 does not select it. `identify` binds it only
# when the unit refuses register 171 and 0xC738 reads model 45 and class 10
# and 0xC768 reads protocol 220.
#
# Every address, scale and sign comes from the community copy of the Modbus
# protocol V2.6.3 (pages 7-8), agreed by the quky ESPHome config and the txau
# fork for this model. The owner's frames in ha-eybond-local issue #49
# corroborate battery, both legs' voltages and the L1 load word. Sources per
# register: `docs/inverter-research/2026-12-18-anenji-ges-open-evidence.md` in
# the main svitgrid repo.
#
# * Battery current is positive for discharge on the wire; the negative scale
#   gives Svitgrid's positive-for-charge. Battery power is volts times that
#   current (quky), because 0x7533 is unsigned charging power in the PDF and
#   signed in the fork. 0x7533 is charge power only and reads 0 while the
#   battery discharges, so it cannot replace volts times amps.
# * Grid power is LinePowerW_A plus LinePowerW_B (0x7574 + 0x7575), signed,
#   positive = drawn from the grid, as Svitgrid counts it. It is a core field
#   since batch 4 of D-3840. Phase C (0x7576) has the reverse sign note and
#   does not exist on this unit; the CT words 0x7584 and 0x7585 are optional
#   hardware. A register gap of 4 keeps all three, and 0x7533, out of every
#   block.
# * Inverter temperature is sampling point 2 (0x757A), as quky and the fork
#   both label it; the PDF leaves placement to the model.
SUMRY_GES_12KW = RegisterMap(
    name="Anenji GES48120M250-500P, Sumry/GES 0x7530 map",
    protocol_numbers=(),
    core_fields=frozenset({"batteryPower", "batteryVoltage", "gridPower", "loadPower"}),
    battery_power_from_volts_amps=True,
    grid_power_from_legs=True,
    max_register_gap=4,
    fields=(
        FieldSpec("batteryVoltage", 0x7530, 0.1, unit="V"),
        FieldSpec("batteryCurrent", 0x7531, -0.1, signed=True, unit="A"),
        FieldSpec("batterySoc", 0x7532, unit="%"),
        FieldSpec("pv1Voltage", 0x753B, 0.1, unit="V"),
        FieldSpec("pv1Current", 0x753C, 0.1, unit="A"),
        FieldSpec("pv1Power", 0x753D, unit="W"),
        FieldSpec("pv2Voltage", 0x753E, 0.1, unit="V"),
        FieldSpec("pv2Current", 0x753F, 0.1, unit="A"),
        FieldSpec("pv2Power", 0x7540, unit="W"),
        FieldSpec("loadPowerL1", 0x754C, signed=True, unit="W"),
        FieldSpec("loadPowerL2", 0x7553, signed=True, unit="W"),
        FieldSpec("loadPower", 0x755E, signed=True, unit="W"),
        FieldSpec("gridVoltageL1", 0x756A, 0.1, unit="V"),
        FieldSpec("gridFrequency", 0x756C, 0.01, unit="Hz"),
        FieldSpec("gridVoltageL2", 0x756D, 0.1, unit="V"),
        FieldSpec("gridPowerL1", 0x7574, signed=True, unit="W"),
        FieldSpec("gridPowerL2", 0x7575, signed=True, unit="W"),
        FieldSpec("inverterTemperature", 0x757A, 0.1, signed=True, unit="°C"),
    ),
)

PLATFORMS: dict[int, RegisterMap] = {
    protocol: register_map
    for register_map in (
        SMG_II_PROTOCOL_11,
        SMG_II_PROTOCOL_3,
        SMG_II_PROTOCOL_4,
        SMG_II_PROTOCOL_5,
        SMG_II_PROTOCOL_6,
    )
    for protocol in register_map.protocol_numbers
}
