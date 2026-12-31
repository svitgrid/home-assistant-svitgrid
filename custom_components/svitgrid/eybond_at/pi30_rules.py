"""What a rule or an event may do with an Anern EVO (svitgrid D-3743).

Pure. The contract is the monorepo's `anern_rule_commands.json`, and the
comments here use its words. A hold is what a set leaves behind: whose value
each key had (`prior`), what the inverter may hold because of the event
(`written`), and when it ends without a command (`revert_at_ms`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .pi30_line import qid_of
from .pi30_settings import UnitView, bms_refusal, is_listed, is_number, refusal_of, same

PROTOCOL = "pi30_vmii"
OUTPUT, CHARGER = "outputPriority", "chargerPriority"
TO_GRID, TO_BATTERY = "backToGridVoltage", "backToBatteryVoltage"
CUT_OFF = "cutoffVoltage"
CHARGE_A, AC_CHARGE_A = "maxChargeCurrent", "maxAcChargeCurrent"

PROFILES = {
    "grid_charge": {OUTPUT: 0, CHARGER: 1},
    "battery_first": {OUTPUT: 2, CHARGER: 2},
}
# Values of the owner that nobody has seen a way back to on this connection:
# solar as the only charger, which some units read as 3, and "full" as the
# point to go back to battery.
_NO_WAY_BACK = {CHARGER: "pi30_cso_unavailable", TO_BATTERY: "pi30_not_offered"}
_NO_WAY_BACK_TO = {CHARGER: (0, 3), TO_BATTERY: (0,)}

# The last ids that are over, per inverter and family.
ENDED_KEPT = 8

# Between two tries of a deadline that sent a setter, on a monotonic clock.
TRY_GAP_S = 300.0
LATER_AFTER_S = 3600.0
LATER_GAP_S = 3600.0


@dataclass(frozen=True)
class Family:
    """The settings that one command changes together."""

    name: str
    set_command: str
    restore_command: str
    keys: tuple[str, ...]
    # Payload field of each value, of a set and of a restore alike.
    fields: dict[str, str] = field(default_factory=dict)
    expected_fields: dict[str, str] = field(default_factory=dict)
    # Names the key in a payload whose command other brands use too.
    setting: str | None = None

    @property
    def action(self) -> str:
        """The action of an event that this family is for."""
        return self.restore_command.removeprefix("restore_")


PRIORITY = Family(
    "priority_profile",
    "apply_priority_profile",
    "restore_priority_profile",
    (OUTPUT, CHARGER),
)
THRESHOLDS = Family(
    "pi30_thresholds",
    "set_pi30_thresholds",
    "restore_pi30_thresholds",
    (TO_GRID, TO_BATTERY),
    {TO_GRID: TO_GRID, TO_BATTERY: TO_BATTERY},
    {TO_GRID: "expectedBackToGridVoltage", TO_BATTERY: "expectedBackToBatteryVoltage"},
)
_CURRENTS = (
    Family(
        "max_charge_current",
        "set_battery_charge_current",
        "restore_battery_charge_current",
        (CHARGE_A,),
        {CHARGE_A: "batteryChargeCurrentA"},
        {CHARGE_A: "expectedBatteryChargeCurrentA"},
        CHARGE_A,
    ),
    Family(
        "max_ac_charge_current",
        "set_grid_charge_current",
        "restore_grid_charge_current",
        (AC_CHARGE_A,),
        {AC_CHARGE_A: "currentA"},
        {AC_CHARGE_A: "expectedCurrentA"},
        AC_CHARGE_A,
    ),
)
FAMILIES = (PRIORITY, THRESHOLDS, *_CURRENTS)
FAMILY_BY_NAME = {f.name: f for f in FAMILIES}
_BY_COMMAND = {c: f for f in FAMILIES for c in (f.set_command, f.restore_command)}
_BY_KEY = {key: f for f in FAMILIES for key in f.keys}

# All that the cloud queue takes for an Anern. The contract's `signed.actions`.
RULE_COMMANDS = frozenset(_BY_COMMAND)


def family_of_command(command: str) -> Family:
    return _BY_COMMAND[command]


def family_of_key(key: Any) -> Family | None:
    return _BY_KEY.get(key) if isinstance(key, str) else None


# ── the saved record ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class Row:
    prior: float
    # One value, or two while the result of a write is unknown.
    written: tuple[float, ...]
    # The owner chose `prior` after the hold began.
    owner: bool = False

    def wrote(self, value: float) -> bool:
        return any(same(value, w) for w in self.written)

    def after(self, *may_hold: float) -> Row:
        """The row when the inverter may hold these values because of the event."""
        kept: list[float] = []
        for value in may_hold:
            if not same(value, self.prior) and not any(same(value, k) for k in kept):
                kept.append(value)
        return replace(self, written=tuple(kept))


@dataclass(frozen=True)
class Hold:
    cmd_id: str
    revert_at_ms: int
    rows: dict[str, Row]
    qid: str | None = None
    # A check at or after the deadline was made: it is due from then on.
    reached: bool = False

    def with_row(self, key: str, row: Row) -> Hold:
        return replace(self, rows=self.rows | {key: row})

    def with_marks(self, rows: dict[str, Row]) -> Hold:
        """Takes the owner's mark from each row that has none in `rows`."""
        kept = {
            key: replace(row, owner=row.owner and rows[key].owner) for key, row in self.rows.items()
        }
        return replace(self, rows=kept)

    def to_json(self) -> dict[str, Any]:
        rows = {}
        for key, row in self.rows.items():
            rows[key] = {"prior": row.prior, "written": list(row.written)}
            if row.owner:
                rows[key]["owner"] = True
        out = {"cmdId": self.cmd_id, "revertAtMs": self.revert_at_ms}
        if self.reached:
            out["reached"] = True
        return out | {"unit": {"qid": self.qid}, "values": rows}

    @classmethod
    def of_json(cls, raw: dict[str, Any]) -> Hold:
        """Raises for a record that is not whole."""
        rows = {}
        for key, row in raw["values"].items():
            if key not in _BY_KEY or not all(map(is_number, (row["prior"], *row["written"]))):
                raise ValueError(f"no saved value for {key!r}")
            rows[key] = Row(row["prior"], tuple(row["written"]), row.get("owner") is True)
        return cls(
            str(raw["cmdId"]),
            int(raw["revertAtMs"]),
            rows,
            qid_of(raw["unit"]["qid"]),
            raw.get("reached") is True,
        )


def ended_with(ended: tuple[str, ...], *cmd_ids: str | None) -> tuple[str, ...]:
    out = [e for e in ended if e not in cmd_ids]
    out += [c for c in dict.fromkeys(cmd_ids) if c]
    return tuple(out[-ENDED_KEPT:])


@dataclass(frozen=True)
class Tries:
    """When the deadline of `cmd_id` sent its first and its last setter."""

    cmd_id: str
    first: float
    last: float

    def too_soon(self, now: float) -> bool:
        gap = LATER_GAP_S if now - self.first >= LATER_AFTER_S else TRY_GAP_S
        return now - self.last < gap


# ── the payloads ──────────────────────────────────────────────────────────
class PayloadRefused(Exception):
    """Refused before the inverter is asked anything."""


@dataclass(frozen=True)
class SetCommand:
    family: Family
    values: dict[str, float]
    revert_at_ms: int
    # The hold that the payload describes, for a host that lost its record.
    told: Hold | None = None


def named_id(payload: dict[str, Any]) -> str | None:
    """The `cmdId` of a payload: on a set it is an earlier set's."""
    cmd_id = payload.get("cmdId")
    return cmd_id if isinstance(cmd_id, str) and cmd_id else None


def _numbers(source: Any, fields: dict[str, str]) -> dict[str, float]:
    values = {k: source.get(f) if isinstance(source, dict) else None for k, f in fields.items()}
    if not all(is_number(v) for v in values.values()):
        raise PayloadRefused("bad_payload")
    return values


def _prev(family: Family, payload: dict[str, Any]) -> dict[str, float]:
    prev = payload.get("prev")
    if family is PRIORITY and isinstance(prev, dict) and prev.get("protocol") != PROTOCOL:
        raise PayloadRefused("bad_payload")
    return _numbers(prev, {key: key for key in family.keys})


def _check_setting(family: Family, payload: dict[str, Any]) -> None:
    if family.setting is not None and payload.get("setting") != family.setting:
        raise PayloadRefused("bad_payload")


def _told(family: Family, payload: dict[str, Any], revert_at_ms: int) -> Hold | None:
    last = {"p": "expectedProfile"} if family is PRIORITY else family.expected_fields
    given = [payload.get(name) is not None for name in ("prev", "cmdId", *last.values())]
    if not any(given):
        return None
    cmd_id = named_id(payload)
    if not all(given) or cmd_id is None:
        raise PayloadRefused("bad_payload")
    if family is PRIORITY:
        expected = _profile(payload["expectedProfile"], "bad_payload")
    else:
        expected = _numbers(payload, last)
    prev = _prev(family, payload)
    rows = {key: Row(prev[key], (expected[key],)) for key in family.keys}
    return Hold(cmd_id, revert_at_ms, rows)


def _profile(name: Any, code: str) -> dict[str, float]:
    if not isinstance(name, str) or name not in PROFILES:
        raise PayloadRefused(code)
    return PROFILES[name]


def read_set(
    family: Family, payload: dict[str, Any], now_ms: int | None, *, read_told: bool
) -> SetCommand:
    """Raises `PayloadRefused`. `read_told` is False when the host has a record,
    or knows that the hold in the payload is over: those fields then say nothing."""
    _check_setting(family, payload)
    if family is PRIORITY:
        revert_at, unit_ms = payload.get("revertAt"), 1000
    else:
        revert_at, unit_ms = payload.get("revertAtMs"), 1
    if not is_number(revert_at):
        raise PayloadRefused("bad_payload")
    revert_at_ms = int(revert_at * unit_ms)
    check_end(revert_at_ms, now_ms)
    told = _told(family, payload, revert_at_ms) if read_told else None
    if family is PRIORITY:
        values = _profile(payload.get("profile"), "unsupported_profile")
    else:
        values = _numbers(payload, family.fields)
    return SetCommand(family, values, revert_at_ms, told)


def check_end(revert_at_ms: int, now_ms: int | None) -> None:
    """Raises `PayloadRefused` for a set whose end is not ahead."""
    if now_ms is None:
        raise PayloadRefused("clock_unset")
    if revert_at_ms <= now_ms:
        raise PayloadRefused("bad_payload")


def read_restore(family: Family, payload: dict[str, Any]) -> dict[str, Row]:
    """What a payload alone says to give back. Raises `PayloadRefused`."""
    if family is PRIORITY:
        values = _prev(family, payload)
        expected = _profile(payload.get("profile"), "bad_payload")
    else:
        values = _numbers(payload, family.fields)
        expected = _numbers(payload, family.expected_fields)
    return {key: Row(values[key], (expected[key],)) for key in family.keys}


def check_restore(family: Family, payload: dict[str, Any]) -> None:
    """What is judged even when the host's own record has the values."""
    _check_setting(family, payload)
    if payload.get("cmdId") is not None and named_id(payload) is None:
        raise PayloadRefused("bad_payload")


# ── the order of the voltages ─────────────────────────────────────────────
def in_order(cut_off: float, to_grid: float, to_battery: float) -> bool:
    """Cut-off < back to grid < back to battery. "Full", 0, is no voltage."""
    volts = [cut_off, to_grid] + ([to_battery] if to_battery else [])
    return all(a < b and not same(a, b) for a, b in zip(volts, volts[1:], strict=False))


def _in_order_with(unit: UnitView, changed: dict[str, float]) -> bool:
    values = {k: changed.get(k, unit.held(k)) for k in (TO_GRID, TO_BATTERY)}
    return in_order(unit.held(CUT_OFF), values[TO_GRID], values[TO_BATTERY])


def stays_in_order(unit: UnitView, key: str, value: float) -> bool:
    return key not in THRESHOLDS.keys or _in_order_with(unit, {key: value})


# ── a set ─────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SetPlan:
    # Whose value each key had. A row is saved only with the setter of its key.
    rows: dict[str, Row]
    # What to write, in order.
    steps: tuple[str, ...]


@dataclass(frozen=True)
class SetRefused:
    code: str
    key: str


def plan_set(
    model_id: str, command: SetCommand, hold: Hold | None, unit: UnitView
) -> SetPlan | SetRefused:
    """`hold` is the record that this set renews, from the host or the payload."""
    family, values = command.family, command.values
    told = command.told.rows if command.told is not None else {}
    for key in family.keys:
        if code := bms_refusal(model_id, key, unit):
            return SetRefused(code, key)
    for wanted in ({k: row.prior for k, row in told.items()}, values):
        for key, value in wanted.items():
            if code := refusal_of(model_id, key, value, unit):
                return SetRefused(code, key)
    if family is THRESHOLDS and not _in_order_with(unit, values):
        return SetRefused("pi30_order", TO_GRID)

    rows = {key: _owned(key, hold, unit.held(key)) for key in family.keys}
    writes = [key for key in family.keys if not same(unit.held(key), values[key])]
    for key in writes:
        if rows[key].prior in _NO_WAY_BACK_TO.get(key, ()):
            return SetRefused(_NO_WAY_BACK[key], key)
        # Nobody has seen the setter of an output mode that is not listed.
        if key == OUTPUT and not is_listed(key, rows[key].prior):
            return SetRefused("pi30_out_of_range", key)
    if family is THRESHOLDS:
        if hold is None:
            # Also when only one is written: a restore could not put it back.
            if writes and (key := _out_of_order(unit)):
                return SetRefused("pi30_order", key)
        else:
            # Also a key that needs no setter: the owner may have set this very value.
            fresh = [k for k in family.keys if _is_new(k, hold, unit.held(k))]
            if key := _reading_out_of_order(fresh, unit):
                return SetRefused("pi30_order", key)
            rows = _later_choice_wins(rows, fresh, unit)
        if not unit.held(TO_BATTERY) or values[TO_GRID] >= unit.held(TO_BATTERY):
            writes.reverse()
    return SetPlan(rows, tuple(writes))


def _is_new(key: str, hold: Hold, held: float) -> bool:
    """Whether the owner chose `held` after the hold began."""
    row = hold.rows.get(key)
    return row is None or not (same(held, row.prior) or row.wrote(held))


def _owned(key: str, hold: Hold | None, held: float) -> Row:
    if hold is None:
        return Row(held, ())
    return Row(held, (), owner=True) if _is_new(key, hold, held) else hold.rows[key]


def _out_of_order(unit: UnitView) -> str | None:
    """The voltage on the inverter that breaks the order."""
    if not in_order(unit.held(CUT_OFF), unit.held(TO_GRID), 0):
        return TO_GRID
    return None if _in_order_with(unit, {}) else TO_BATTERY


def _reading_out_of_order(fresh: list[str], unit: UnitView) -> str | None:
    """The voltage whose reading could not be given back."""
    cut_off = unit.held(CUT_OFF)
    for key in fresh:
        if not in_order(cut_off, unit.held(key), 0):
            return key
    if len(fresh) == 2 and not _in_order_with(unit, {}):
        return TO_BATTERY
    return None


def _later_choice_wins(rows: dict[str, Row], chosen: Iterable[str], unit: UnitView) -> dict:
    """The owner's two voltages, when they don't fit: the older one loses its mark."""
    for key in chosen:
        other = TO_BATTERY if key == TO_GRID else TO_GRID
        row = rows.get(other)
        if other in chosen or row is None or not row.owner or not rows[key].owner:
            continue
        pair = {key: rows[key].prior, other: row.prior}
        if not in_order(unit.held(CUT_OFF), pair[TO_GRID], pair[TO_BATTERY]):
            rows = rows | {other: replace(row, owner=False)}
    return rows


def after_owner_write(hold: Hold, key: str, value: float, unit: UnitView) -> Hold:
    """The owner wrote a held key in the app: the value is theirs from now on."""
    rows = hold.rows | {key: replace(hold.rows[key], prior=value, owner=True)}
    if key in THRESHOLDS.keys:
        rows = _later_choice_wins(rows, [key], unit)
    return replace(hold, rows=rows)


# ── a restore ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class RestorePlan:
    steps: tuple[str, ...]
    # Keys that keep the value of the event: a voltage whose saved value has no
    # room beside the owner's other one, and a charger that was 3.
    left: tuple[str, ...]
    # Every key holds its prior value already.
    all_back: bool


def refused_restore(model_id: str, rows: dict[str, Row], unit: UnitView) -> SetRefused | None:
    """With no record, only values inside the bounds are given back."""
    for key, row in rows.items():
        if code := refusal_of(model_id, key, row.prior, unit):
            return SetRefused(code, key)
    return None


def plan_restore(rows: dict[str, Row], unit: UnitView) -> RestorePlan:
    all_back = all(same(unit.held(key), row.prior) for key, row in rows.items())
    in_turn = [key for key in _BY_KEY if key in rows]
    ours = [key for key in in_turn if _is_ours(key, rows[key], unit.held(key))]
    volts = [key for key in ours if key in THRESHOLDS.keys]
    chosen = _pair(rows, volts, unit)
    steps = [k for k in ours if k not in THRESHOLDS.keys]
    if len(chosen) == 2:
        battery_first = rows[TO_BATTERY].prior > unit.held(TO_GRID)
        chosen = (TO_BATTERY, TO_GRID) if battery_first else (TO_GRID, TO_BATTERY)
    left = tuple(key for key in volts if key not in chosen)
    # No app and no rule writes 3, so an event of an older version replaced it.
    charger = rows.get(CHARGER)
    if charger and charger.prior == 3 and charger.wrote(unit.held(CHARGER)):
        left = (CHARGER, *left)
    return RestorePlan((*steps, *chosen), left, all_back)


def _is_ours(key: str, row: Row, held: float) -> bool:
    if same(held, row.prior) or not row.wrote(held):
        return False
    # The owner picked it in the app, and then this value on the screen. No
    # rule writes it, so the later choice stays.
    return row.prior not in _NO_WAY_BACK_TO.get(key, ())


def _pair(rows: dict[str, Row], ours: list[str], unit: UnitView) -> tuple[str, ...]:
    """The first of these that leaves the voltages in order: both given back,
    the preferred one, the other one, none."""
    marked = [key for key in THRESHOLDS.keys if key in rows and rows[key].owner]
    first = marked[0] if len(marked) == 1 else TO_GRID
    second = TO_BATTERY if first == TO_GRID else TO_GRID
    for keys in ((first, second), (first,), (second,)):
        if all(key in ours for key in keys) and _in_order_with(
            unit, {key: rows[key].prior for key in keys}
        ):
            return keys
    return ()


# ── the answers ───────────────────────────────────────────────────────────
def answer_of(command: str, parts: dict[str, Any]) -> dict[str, Any]:
    """The answer in the form of its family, from the parts by catalogue key.

    Each form has the fields that the family's other inverters answer with. The
    parts that only an Anern has stay beside them, under the contract's names.
    """
    family = family_of_command(command)
    out = {k: v for k, v in parts.items() if k not in ("ok", "partial") and v not in (None, {})}
    if family is PRIORITY and "prev" in out:
        out["prev"] = {"protocol": PROTOCOL, **out["prev"]}
    if "error" in out:
        if family is THRESHOLDS and parts.get("partial"):
            out["partial"] = True
        return out
    superseded = out.get("skipped") == "superseded"
    if family is PRIORITY:
        out["protocol"] = PROTOCOL
        if superseded:
            out["restored"] = None
        elif command == family.set_command:
            out["applied"] = parts["settings"]
            out["alreadyActive"] = out.get("skipped") == "already_held"
        else:
            out["restored"] = parts["settings"]
    elif family is THRESHOLDS and not superseded:
        out |= {"protocol": "pi30", "applied": parts["settings"]}
    return out
