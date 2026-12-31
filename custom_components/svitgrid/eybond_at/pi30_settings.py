"""What may be written to an Anern EVO, and how (svitgrid D-3743).

Pure. The catalogue is the monorepo's `anern-evo-settings.json`, copied by
`scripts/sync-pi30-fixtures.sh`, and the checks and their order are those of
the phone's `pi30_write_plan.dart`. One setting at a time: what a rule or an
event may do with them is in `pi30_rules.py`.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from .modbus_rtu import crc16
from .pi30_identity import evo_of_fields
from .pi30_line import CollectorFraming
from .spi import SPI_MODEL

CATALOGUE_PATH = Path(__file__).parent / "anern_evo_settings.json"
_CATALOGUE = json.loads(CATALOGUE_PATH.read_text())

# Never written, whatever the other lists say. No real reply of these is known.
READ_ONLY_MODELS = frozenset(_CATALOGUE["readOnlyModels"])
# Only an ED board reads these, through its cable. No reply of a real one is
# known, so no ratings name one, and nothing here reads one.
CABLE_ONLY_MODELS = frozenset(_CATALOGUE["cableOnlyModels"])
# In the catalogue, and closed here until a preset offers them. To open one,
# take it out of this list: every other place follows from it.
NOT_OPEN_YET: frozenset[str] = frozenset()
# No write, rule or mode, on a stick, on a cable or behind an ED board.
# An SPI speaks no PI30 and has nothing to write, so it is in no list but this
# one and `STICK_ONLY_MODELS`.
CLOSED_MODELS = READ_ONLY_MODELS | NOT_OPEN_YET | {SPI_MODEL}
ANERN_MODELS = frozenset(_CATALOGUE["models"]) - CLOSED_MODELS
# Their settings are read. Whether one is written is for `ANERN_MODELS` to say.
READABLE_MODELS = (ANERN_MODELS | READ_ONLY_MODELS) - CABLE_ONLY_MODELS
# No write without a stick of its own, where one would be taken for an Anenji or
# for an inverter with a register spec.
STICK_ONLY_MODELS = frozenset(_CATALOGUE["models"]) | {SPI_MODEL}
LOCKED = "pi30_locked"
ANERN_QMN = "VMII-NXPW5KW"
REFUSAL_CODES = frozenset(_CATALOGUE["refusalCodes"])

# Which of the `bounds` a model has: four models share one battery voltage.
_RANGE_CLASS = _CATALOGUE["rangeClass"]
_PROGRAMS = {p["key"]: p for p in _CATALOGUE["programs"]}
_ORDER = _CATALOGUE["constraints"][0]["keys"]
_EPS_V = _CATALOGUE["orderingEpsilonV"]
_USER_ONLY = "editableWhenUserBattery"
WRITABLE = frozenset(key for key, p in _PROGRAMS.items() if p["access"] in ("editable", _USER_ONLY))

_MIN_FIELDS = 25
_RATED_WATTS, _RATED_VOLTS, _BATTERY_TYPE = 7, 8, 13
_USER_BATTERY = 2
_BMS = _CATALOGUE["bmsControls"]
_READ_FIELDS = {_RATED_WATTS, _RATED_VOLTS} | {
    p["read"]["field"] for p in _PROGRAMS.values() if p["read"] and "field" in p["read"]
}
_FLOAT_EPS = 1e-6
_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)")


def parse_qflag(reply: str) -> dict[str, bool] | None:
    """Letter to enabled. None for a cut reply: it must not read as "all off"."""
    match = re.fullmatch(r"E([a-z]*)D([a-z]*)", reply.strip())
    if match is None:
        return None
    on, off = match.groups()
    if len(set(on + off)) != len(on + off):
        return None
    return {letter: letter in on for letter in on + off}


@dataclass(frozen=True)
class UnitView:
    """One fresh read of the inverter."""

    fields: tuple[float, ...]
    flags: dict[str, bool] | None
    framing: CollectorFraming

    @classmethod
    def of(cls, qpiri: str, qflag: str | None, framing: CollectorFraming) -> UnitView | None:
        """None when a field that a setting reads is missing or no number."""
        tokens = qpiri.split()
        if len(tokens) < _MIN_FIELDS:
            return None
        fields = [float(t) if _NUMBER.fullmatch(t) else math.nan for t in tokens]
        if any(math.isnan(fields[place - 1]) for place in _READ_FIELDS):
            return None
        return cls(tuple(fields), parse_qflag(qflag) if qflag else None, framing)

    def field(self, place: int) -> float:
        """A field of `QPIRI`, counted from 1 as the protocol does."""
        return self.fields[place - 1]

    def is_model(self, model_id: str | None) -> bool:
        """Never for a model that is not open. Also for one that is only read, so
        a caller that writes refuses `READ_ONLY_MODELS` first."""
        return model_id in READABLE_MODELS and evo_of_fields(self.fields) == model_id

    def names_an_evo(self) -> bool:
        """Whether the ratings are those of any Anern EVO."""
        return evo_of_fields(self.fields) is not None

    def held(self, key: str) -> float | None:
        """What the inverter holds, or None when that was not read."""
        read = _PROGRAMS[key]["read"] if key in _PROGRAMS else None
        if read is None:
            return None
        if "field" in read:
            return self.field(read["field"])
        on = (self.flags or {}).get(read["letter"])
        return None if on is None else float(on)


@dataclass(frozen=True)
class Refused:
    code: str
    held: float | None = None


@dataclass(frozen=True)
class Step:
    """The setter to send, once, and the query that shows what it did."""

    key: str
    value: float
    read_back: str
    wire: str | None = None
    # Sent once when the inverter refuses `wire` for a value from its own list.
    fallback: str | None = None
    # Goes to the inverter as it is, in place of `wire`.
    modbus: bytes | None = None


def _reads(choice: dict, value: float) -> bool:
    """Whether a unit that reports `value` holds `choice`."""
    return any(same(code, value) for code in (choice["code"], *choice.get("alsoReads", ())))


def is_listed(key: str, value: float) -> bool:
    return any(_reads(choice, value) for choice in _PROGRAMS[key]["choices"] or ())


def on_screen(key: str, value: float) -> tuple[str, str]:
    """The number of a program, and how the inverter's screen shows a value."""
    program = _PROGRAMS[key]
    for choice in program["choices"] or ():
        if _reads(choice, value):
            return program["program"], choice["lcd"]
    if key.endswith("Voltage"):
        return program["program"], f"{value:g} V" if value else "FUL"
    return program["program"], f"{value:g} A" if key.endswith("Current") else f"{value:g}"


def same(a: float, b: float) -> bool:
    return abs(a - b) <= _EPS_V


def plan_write(model_id: str | None, key, value, unit: UnitView) -> Step | Refused | None:
    """The step that sets `key`, a refusal, or None when `value` is held."""
    if model_id in READ_ONLY_MODELS:
        return Refused(LOCKED)
    if not unit.is_model(model_id):
        return Refused("pi30_identity_changed")
    program = _PROGRAMS.get(key) if isinstance(key, str) else None
    if program is None:
        return Refused(LOCKED)
    held = unit.held(key)
    code = bms_refusal(model_id, key, unit) or _refusal(program, value, unit, model_id)
    if code is None and not same(value, held) and _breaks_order(key, value, unit):
        code = "pi30_order"
    if code is not None:
        return Refused(code, held)
    return None if same(value, held) else _step(program, value)


def range_of(model_id: str | None, key: str) -> dict | None:
    """The values that a program takes on a model. None for one without a range."""
    return (_PROGRAMS[key]["bounds"] or {}).get(str(_RANGE_CLASS.get(model_id)))


def bms_refusal(model_id: str, key: str, unit: UnitView) -> str | None:
    """Why `key` can't be set now, whatever the value. With a battery on its BMS
    the inverter takes the setter and uses the BMS, or its own percent, instead.

    A value to give back is not judged by this: the hold can be older than the
    BMS, and the read-back decides.
    """
    if model_id in READ_ONLY_MODELS or key not in _BMS["keys"]:
        return None
    on_bms = unit.field(_BATTERY_TYPE) > _BMS["batteryTypeAbove"]
    return "pi30_bms_controls" if on_bms else None


def refusal_of(model_id: str, key: str, value, unit: UnitView) -> str | None:
    """Why `key` can't take `value`. The order of the voltages is not judged."""
    if model_id in READ_ONLY_MODELS:
        return LOCKED
    return _refusal(_PROGRAMS[key], value, unit, model_id)


def step_for(key: str, value: float) -> Step:
    """The step that sets `key`, with no check: a value to give back may be
    outside the bounds, because the inverter held it."""
    return _step(_PROGRAMS[key], value)


def _refusal(program: dict, value, unit: UnitView, model_id: str) -> str | None:
    access, read = program["access"], program["read"] or {}
    if access == "locked":
        unproven = program["lockReason"] == "noSecondSource" and "letter" in read
        return "pi30_flag_unproven" if unproven else LOCKED
    if access == "screenOnly":
        return "pi30_screen_only"
    if access == _USER_ONLY and unit.field(_BATTERY_TYPE) != _USER_BATTERY:
        return "pi30_needs_user_battery"
    if unit.held(program["key"]) is None:
        return "pi30_not_read"
    if not is_number(value):
        return "pi30_out_of_range"
    if "flag" in program["write"]:
        return None if value in (0, 1) else "pi30_out_of_range"
    choice = _choice(program, value)
    if choice is not None:
        gate = choice.get("gate")
        if gate and not (model_id in gate["models"] and unit.framing.value in gate["framings"]):
            return "pi30_cso_unavailable"
        return None if choice.get("offered", True) else "pi30_not_offered"
    bounds = range_of(model_id, program["key"])
    return None if bounds and _within(value, bounds) else "pi30_out_of_range"


def is_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _choice(program: dict, value: float) -> dict | None:
    choices = program["choices"] or ()
    return next((c for c in choices if abs(c["code"] - value) < _FLOAT_EPS), None)


def _within(value: float, bounds: dict) -> bool:
    if options := bounds.get("options"):
        return any(abs(option - value) < _FLOAT_EPS for option in options)
    if not bounds["min"] - _FLOAT_EPS <= value <= bounds["max"] + _FLOAT_EPS:
        return False
    steps = (value - bounds["min"]) / bounds["step"]
    return abs(steps - round(steps)) < _FLOAT_EPS


def _breaks_order(key: str, value: float, unit: UnitView) -> bool:
    """Cut-off < back to grid < back to battery, in the pairs that `key` is in.

    A pair that was set wrong on the screen does not block another setting.
    """
    if key not in _ORDER:
        return False
    after = {k: value if k == key else unit.held(k) for k in _ORDER}
    # A code such as FUL, 00.0 back to battery, is no voltage.
    volts = {k: v for k, v in after.items() if _choice(_PROGRAMS[k], v) is None}
    pairs = zip(_ORDER, _ORDER[1:], strict=False)
    return any(
        key in pair
        and pair[0] in volts
        and pair[1] in volts
        and not volts[pair[0]] + _EPS_V < volts[pair[1]]
        for pair in pairs
    )


def _step(program: dict, value: float) -> Step:
    key, write = program["key"], program["write"]
    read_back = program["read"]["command"]
    if "flag" in write:
        wire = ("PE" if value == 1 else "PD") + write["flag"]
        return Step(key, value, read_back, wire)
    modbus = (_choice(program, value) or {}).get("modbus")
    if modbus:
        frame = bytes([modbus["slave"], modbus["function"]])
        frame += modbus["register"].to_bytes(2, "big") + modbus["value"].to_bytes(2, "big")
        return Step(key, value, read_back, modbus=frame + crc16(frame).to_bytes(2, "little"))
    if write.get("format") == "nn.n":
        return Step(key, value, read_back, f"{write['wire']}{value:04.1f}")
    number = round(value)
    fallback = write.get("fallback")
    return Step(
        key,
        value,
        read_back,
        f"{write['wire']}{number:0{write['digits']}d}",
        fallback and f"{fallback['wire']}{fallback['prefix']}{number:0{fallback['digits']}d}",
    )
