"""Every writable SMG setting against the words real Anenji units hold.

The first Anenji tester could not change any setting: a rule between two
registers the write did not touch refused each write. Our mocks held values
tuned to pass our own rules, so no test saw it. This file runs the add-on's
own write decision (`EybondSmgSettingsExecutor.dispatch`) over the raw
settings words of every unit in production whose board mirrors them.

Fixtures, copies of the svitgrid monorepo files:

- `smg-real-registers.json`: 13 units, raw words, and the identities each unit
  can be (packages/inverter_protocol/test/fixtures/).
- `smg-ii-settings.json`, `smg-ii-protocol-4-settings.json` and
  `smg-classic-battery-settings.json`: the rule tables
  (packages/inverter_protocol/).

For each unit, each identity and each setting the add-on offers for writing
on that identity, the test writes (a) the held word, (b) the next allowed
value up, (c) the next allowed value down, (d) the lowest and the highest
allowed value. The expected outcome comes from an oracle in this file. It
reads only the rule tables and the documented refusals (svitgrid P-72 ORACLE
spec, and the S3's devices/edge-connector-v2/test/test_smg_real_matrix.c).

The oracle gives the set of reasons that justify a refusal. A write passes
when the add-on accepts it and the set is empty, or refuses it for a reason
in the set. When several reasons hold, the add-on may name any of them: it
checks them in another order than the S3. A rule refusal must name exactly
the rules on the written register that the new words break.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from custom_components.svitgrid.executors.smg_settings_executor import (
    EybondSmgSettingsExecutor,
)
from custom_components.svitgrid.eybond_at.identity import (
    FIRMWARE_REGISTERS,
    REG_DEVICE_TYPE,
    REG_FIRMWARE,
    REG_PROTOCOL,
    DeviceIdentity,
)
from custom_components.svitgrid.eybond_at.smg_settings import (
    P1_CONTROLS,
    P2_CONTROLS,
    P11_PRIORITIES,
    BatteryRow,
    SmgSetting,
    battery_rows_for,
    matches_p1_controls,
    matches_p2_controls,
    matches_p11_priorities,
    smg_settings_for,
)

_FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text())


_UNITS = _load("smg-real-registers.json")["units"]
_CLASSIC = _load("smg-ii-settings.json")
_P4 = _load("smg-ii-protocol-4-settings.json")
_BATTERY = _load("smg-classic-battery-settings.json")
_ROWS = {r["key"]: r for r in _BATTERY["rows"]}

# ── the oracle's outcome classes ─────────────────────────────────────────

OK = "ok"
READ_ONLY = "read-only"  # unverified, or the held word is not a stored value
RANGE = "range"  # the new value is not an allowed value
BATTERY = "battery-type"  # the battery type locks the setting
CELLS = "cells"  # the rated cell count does not match the pack
NO_SOURCE = "no-public-source"  # D-4092: protocol 11, device type 0x7804
UNCONFIRMED = "unconfirmed"  # the pack derivation is contradicted
STANDBY = "standby"  # an output rating needs standby
RULES = "rules"  # named constraints on the written register
RELATION = "relation"  # a battery-row relation on the written register
SCHEDULE = "schedule"  # a documented schedule rule
SKIP = "skip"  # a word the case needs is not in the snapshot

# The S3's order, to name one expected outcome per case in the tally.
_ORDER = (NO_SOURCE, READ_ONLY, CELLS, RANGE, UNCONFIRMED, STANDBY, BATTERY, RELATION, SCHEDULE)

_P7804 = 0x7804
_SOURCED_ON_7804 = {"outputVoltage", "outputFrequency"}
_WINDOWS = {602: (602, 603, 604, 3), 633: (633, 634, 635, 4)}
_WINDOW_OF = {a: base for base, (m, s, e, _) in _WINDOWS.items() for a in (m, s, e)}


def _classify(message: str, *, window: bool) -> set[str]:
    """What the add-on's refusal says, in the oracle's terms. Empty: unknown."""
    if message.startswith("would break "):
        return {RULES}
    table = (
        ("no_public_source", {NO_SOURCE}),
        ("has unconfirmed bounds", {UNCONFIRMED}),
        ("_battery_required", {BATTERY}),
        ("battery_type_cap", {BATTERY}),
        ("USER battery required", {BATTERY}),
        ("cells_mismatch", {CELLS}),
        ("relation_violated", {RELATION}),
        ("Standby required", {STANDBY}),
        ("outside the permitted range", {RANGE}),
        ("Expected a mode from", {RANGE}),
        ("Expected a whole percent", {RANGE}),
        ("writeRefusedOutOfRange", {RANGE}),
        ("Invalid battery setting", {RANGE}),
        # The battery row's bounds check covers the held and the new word.
        ("invalid value", {RANGE, READ_ONLY}),
        # The signed-target check: the new value, or for a schedule the
        # three words and the documented rules.
        ("Invalid SMG setting or target", {RANGE, READ_ONLY, SCHEDULE} if window else {RANGE}),
        ("is read-only", {READ_ONLY}),
        ("invalid LCD mode", {READ_ONLY}),
        ("Missing or invalid SMG word", {READ_ONLY}),
        ("Incomplete or invalid OP2 settings", {READ_ONLY}),
        ("Unconfirmed inverter settings", {READ_ONLY}),
    )
    for needle, classes in table:
        if needle in message:
            return classes
    return set()


# ── the fake inverter ─────────────────────────────────────────────────────


class _Session:
    """The unit's words behind a collector session.

    The mirror kept only the words the board reads. A real inverter answers
    every address of a block, so a word the mirror lacks reads as 0. The
    oracle skips every case that needs such a word.
    """

    def __init__(self, words: dict[int, int], identity: DeviceIdentity):
        self.words = dict(words)
        self.identity = identity

    async def read_registers(self, address: int, count: int, timeout_s: float = 5.0) -> list[int]:
        return [self.words.get(address + i, 0) for i in range(count)]

    async def write_register(self, address: int, value: int, timeout_s: float = 5.0) -> int:
        self.words[address] = value
        return value


class _Hub:
    def __init__(self, session: _Session):
        self.session = session

    def session_for(self, serial):
        return self.session if serial == "unit" else None


def _firmware_words(firmware: str) -> dict[int, int]:
    raw = firmware.encode() + bytes(1)
    raw += bytes(2 * FIRMWARE_REGISTERS - len(raw))
    return {
        REG_FIRMWARE + i: int.from_bytes(raw[2 * i : 2 * i + 2], "big")
        for i in range(FIRMWARE_REGISTERS)
    }


class _Target:
    """One unit under one identity."""

    def __init__(self, unit: dict, identity: dict):
        self.label = unit["label"]
        self.protocol = unit["protocolNumber"]
        self.pack = unit["packVoltage"]
        self.device = identity["deviceType"]
        self.firmware = identity["firmware"]
        self.snapshot = {int(a): w for a, w in unit["registers"].items()}
        self.ident = {"protocolNumber": self.protocol, "deviceType": self.device}
        if self.firmware:
            self.ident["firmware"] = self.firmware

    def word(self, address: int) -> int | None:
        return self.snapshot.get(address)

    def has(self, *addresses: int) -> bool:
        return all(a in self.snapshot for a in addresses)

    async def write(self, key: str, value: float, extra: dict | None = None) -> dict:
        words = {**self.snapshot, REG_PROTOCOL: self.protocol, REG_DEVICE_TYPE: self.device}
        if self.firmware:
            words.update(_firmware_words(self.firmware))
        session = _Session(
            words,
            DeviceIdentity(self.protocol, self.device, "unit", self.firmware or ""),
        )
        ex = EybondSmgSettingsExecutor(
            hub=_Hub(session),
            inverter_serial="unit",
            inverter_id="inv",
            nominal_pack_voltage=self.pack,
        )
        payload = {"inverterId": "inv", **self.ident, "setting": key, "value": value}
        return await ex.dispatch("set_inverter_setting", {**payload, **(extra or {})})


# ── the add-on's write catalogue ─────────────────────────────────────────


def _offered(t: _Target) -> tuple[list[SmgSetting], list[BatteryRow]]:
    """What the add-on offers this identity: the catalogue its dispatch builds
    (`smg_settings_for` plus the controls the identity matches) and the
    battery rows of `battery_rows_for`."""
    settings = smg_settings_for(
        protocol_number=t.protocol, nominal_pack_voltage=t.pack, device_type=t.device
    )
    if matches_p2_controls(t.ident):
        settings += P2_CONTROLS
    if matches_p1_controls(t.ident):
        settings += P1_CONTROLS
    if matches_p11_priorities(t.ident):
        settings += P11_PRIORITIES
    return settings, battery_rows_for(t.ident, t.pack)


def _withheld(t: _Target, settings: list[SmgSetting]) -> list[SmgSetting]:
    """Protocol 11 keys the add-on leaves out on 0x7804. A write must still
    be refused for no public source."""
    if t.protocol != 11 or t.device != _P7804:
        return []
    offered = {s.key for s in settings}
    full = smg_settings_for(protocol_number=11, nominal_pack_voltage=t.pack)
    return [s for s in full if s.key not in offered]


# ── the oracle: plain catalogue settings ─────────────────────────────────


def _table(protocol: int, pack: int) -> tuple[dict[str, dict], list[dict]]:
    """The rule table's settings by key, and its constraints."""
    doc = _P4 if protocol == 4 else _CLASSIC
    entries = [*doc["packIndependent"], *doc["packVoltages"].get(str(pack), [])]
    return {e["key"]: e for e in entries}, doc["constraints"]


def _definition(t: _Target, s: SmgSetting) -> dict:
    """The table's entry for this setting, or the add-on's own entry for a
    word the tables do not carry (the P1 controls, the priorities)."""
    entries, _ = _table(t.protocol, t.pack)
    e = entries.get(s.key)
    if e is not None and e["address"] == s.address:
        return e
    return {
        "key": s.key,
        "address": s.address,
        "rawMin": s.raw_min,
        "rawMax": s.raw_max,
        "risk": str(s.risk),
        "boundsDerived": s.bounds_derived,
        "unverified": s.read_only,
        "unit": s.unit,
        "tableless": True,
    }


def _single(t: _Target, d: dict) -> bool:
    """A word written on its own, after a check of the held word: every Com
    A11, OP2, priority and panel word, and the classic controls."""
    if d["address"] in (305, 306):
        return True
    if t.protocol in (3, 4, 5, 6):
        return d["address"] not in (647, 648, 650)
    return bool(d.get("tableless"))


def _discrete(t: _Target, d: dict) -> tuple[int, ...] | None:
    a = d["address"]
    if a == 606 or (a == 320 and (t.device == _P7804 or d.get("tableless"))):
        return (2200, 2300, 2400)
    if a == 607 or (a == 321 and (t.device == _P7804 or d.get("tableless"))):
        return (5000, 6000)
    return None


def _plain_allowed(t: _Target, d: dict) -> list[int]:
    choices = _discrete(t, d)
    if choices:
        return list(choices)
    if d["address"] == 330 and d.get("tableless"):
        return list(range(0, 901, 5))
    return list(range(d["rawMin"], d["rawMax"] + 1))


def _pack_locked(t: _Target, catalogue: list[dict], d: dict) -> bool:
    """The six DC setpoints: at 48 V their bounds are derived, at 24 V a held
    word that fits only twice the range means another pack (D-2829). One
    contradiction locks the whole group."""

    def group(e: dict) -> bool:
        return e["unit"] == "V" and e["risk"] == "protective" and not e.get("unverified")

    if not group(d) or d["address"] in (320, 606):
        return False
    derived_bad = double_pack = False
    for e in catalogue:
        if not group(e) or e["address"] in (320, 606):
            continue
        held = t.word(e["address"])
        inside = held is not None and e["rawMin"] <= held <= e["rawMax"]
        if e["boundsDerived"] and not inside:
            derived_bad = True
        if (
            not e["boundsDerived"]
            and held is not None
            and not inside
            and 2 * e["rawMin"] <= held <= 2 * e["rawMax"]
        ):
            double_pack = True
    return derived_bad if d["boundsDerived"] else double_pack


def _expect_plain(t: _Target, catalogue: list[dict], d: dict, raw: int) -> tuple[set, list]:
    if d.get("unverified"):
        return {READ_ONLY}, []
    if t.protocol == 11 and t.device == _P7804 and d["key"] not in _SOURCED_ON_7804:
        return {NO_SOURCE}, []
    held = t.word(d["address"])
    if held is None:
        return {SKIP}, []
    reasons: set[str] = set()
    allowed = set(_plain_allowed(t, d))
    if raw not in allowed:
        reasons.add(RANGE)
    if _single(t, d):
        held_ok = held in allowed if _discrete(t, d) else d["rawMin"] <= held <= d["rawMax"]
        if d["address"] in (609, 610, 611):
            if not t.has(609, 610, 611):
                return {SKIP}, []
            held_ok = t.word(609) <= 1 and t.word(610) <= 23 and t.word(611) <= 23
        if not held_ok:
            reasons.add(READ_ONLY)
        return reasons, []
    # The guard reads every catalogued word; a gap in the mirror is a skip.
    guarded = (e["address"] for e in catalogue if not _single(t, e))
    if d["risk"] == "protective" and not t.has(*guarded):
        return {SKIP}, []
    if _pack_locked(t, catalogue, d):
        reasons.add(UNCONFIRMED)
    proposed = dict(t.snapshot)
    proposed[d["address"]] = raw
    for e in catalogue:
        if e["address"] != d["address"] and _pack_locked(t, catalogue, e):
            proposed.pop(e["address"], None)
    _, constraints = _table(t.protocol, t.pack)
    broken = []
    for c in constraints:
        if d["address"] not in (c["low"], c["high"]):
            continue
        low, high = proposed.get(c["low"]), proposed.get(c["high"])
        if low is None or high is None:
            continue
        if (low > high) if c["rule"] == "belowOrEqual" else (low >= high):
            broken.append(c["key"])
    if broken:
        reasons.add(RULES)
    return reasons, broken


# ── the oracle: battery rows ─────────────────────────────────────────────


def _row_bounds(row: dict, t: _Target) -> tuple[int, int] | None:
    lo, hi = row["rawMin"], row["rawMax"]
    if row["packs"] is not None:
        if str(t.pack) not in row["packs"]:
            return None
        lo, hi = row["packs"][str(t.pack)]
    tm = row["typeMax"]
    if tm is not None and t.device in tm["types"]:
        hi = tm["rawMax"]
    return lo, hi


def _row_accepts(row: dict, raw: int, lo: int, hi: int, *, stored: bool) -> bool:
    if row["choices"] is not None:
        return raw in row["choices"]
    if row["zeroAllowed"] and raw == 0:
        return True
    floor = row["storedMin"] if stored and row["storedMin"] is not None else lo
    if not floor <= raw <= hi:
        return False
    return raw < lo or (raw - lo) % row["step"] == 0


def _row_allowed(row: dict, t: _Target) -> list[int]:
    if row["choices"] is not None:
        return list(row["choices"])
    lo, hi = _row_bounds(row, t)
    values = [0] if row["zeroAllowed"] and lo > 0 else []
    return values + list(range(lo, hi + 1, row["step"]))


def _relations(row: dict, variant: dict, protocol: int):
    a = row["address"]
    for rel in variant["relations"]:
        if rel["protocols"] is not None and protocol not in rel["protocols"]:
            continue
        ends = (rel["low"], rel["high"])
        if a in ends or (a == variant["fulBase"] and variant["fulAddress"] in ends):
            yield rel


def _expect_row(row: dict, t: _Target, raw: int) -> set[str]:
    variant = _BATTERY["variants"][row["variant"]]
    address = row["address"]
    type_at, cells_at = variant["batteryTypeAddress"], variant["cellsAddress"]
    ful, ful_base = variant["fulAddress"], variant["fulBase"]
    if not t.has(address, type_at):
        return {SKIP}
    if row["cells"] and cells_at is not None and not t.has(cells_at):
        return {SKIP}
    rels = list(_relations(row, variant, t.protocol))
    for rel in rels:
        if not t.has(rel["low"], rel["high"]):
            return {SKIP}
        if ful in (rel["low"], rel["high"]) and not t.has(ful_base):
            return {SKIP}
    reasons: set[str] = set()
    if row["cells"] and cells_at is not None and t.word(cells_at) * 12 != t.pack:
        reasons.add(CELLS)
    lo, hi = _row_bounds(row, t)
    if not _row_accepts(row, t.word(address), lo, hi, stored=True):
        reasons.add(READ_ONLY)
    if not _row_accepts(row, raw, lo, hi, stored=False):
        reasons.add(RANGE)
    battery = raw if address == type_at else t.word(type_at)
    allowed_types = _BATTERY["batteryRules"][row["battery"]]
    if allowed_types is not None and battery not in allowed_types:
        reasons.add(BATTERY)
    cap = row["batteryCap"]
    if cap is not None and battery in cap["types"] and raw > cap["rawMax"]:
        reasons.add(BATTERY)
    proposed = {**t.snapshot, address: raw}
    offset = (variant["fulOffset"] or {}).get(str(t.pack), 0)

    def side(a: int) -> int:
        if a == ful and proposed[a] == 0:
            return proposed[ful_base] - offset
        return proposed[a]

    for rel in rels:
        gap = (rel["packGap"] or {}).get(str(t.pack), rel["gap"])
        if side(rel["low"]) + gap > side(rel["high"]):
            reasons.add(RELATION)
    return reasons


# ── the oracle: schedules and the classic guarded controls ───────────────


def _clock(w: int) -> bool:
    return 0 <= w <= 2359 and w % 100 < 60


def _expect_window(t: _Target, address: int, raw: int) -> set[str]:
    mode_at, start_at, end_at, max_mode = _WINDOWS[_WINDOW_OF[address]]
    if not t.has(mode_at, start_at, end_at):
        return {SKIP}
    mode, start, end = t.word(mode_at), t.word(start_at), t.word(end_at)
    reasons: set[str] = set()
    if mode > max_mode or not _clock(start) or not _clock(end):
        reasons.add(READ_ONLY)
    is_mode = address == mode_at
    if (raw > max_mode) if is_mode else not _clock(raw):
        reasons.add(RANGE)
    # A mode other than off needs a window that is not empty. A Com A11
    # window (602, 633) may cross midnight, as real-1 holds, and its times
    # change while the mode is on. The protocol 2 windows
    # (318, 319) keep a same-day window, and their times change only while off.
    crossing_ok = mode_at in (602, 633)
    other = end if address == start_at else start
    if not is_mode and mode != 0 and (not crossing_ok or raw == other):
        reasons.add(SCHEDULE)
    if is_mode and raw != 0 and (start == end if crossing_ok else start >= end):
        reasons.add(SCHEDULE)
    return reasons


def _window_allowed(address: int) -> list[int]:
    mode_at, _, _, max_mode = _WINDOWS[_WINDOW_OF[address]]
    if address == mode_at:
        return list(range(max_mode + 1))
    return [v for v in range(2360) if _clock(v)]


def _expect_guarded(t: _Target, d: dict, raw: int) -> set[str]:
    """P1 output ratings (standby) and P1 bulk time (a USER battery)."""
    bulk = d["address"] == 330
    if not t.has(330) if bulk else not t.has(320, 321):
        return {SKIP}
    reasons: set[str] = set()
    if raw not in _plain_allowed(t, d):
        reasons.add(RANGE)
    if bulk:
        held_ok = t.word(330) <= 900 and t.word(330) % 5 == 0
    else:
        held_ok = t.word(320) in (2200, 2300, 2400) and t.word(321) in (5000, 6000)
    if not held_ok:
        reasons.add(READ_ONLY)
    elif bulk:
        if t.word(322) != 2:
            reasons.add(BATTERY)
    elif t.word(201) != 1:
        reasons.add(STANDBY)
    return reasons


# ── the matrix ───────────────────────────────────────────────────────────


def _display(raw: int, scale: float) -> float | int:
    value = round(raw * scale, 6)
    return int(value) if value == int(value) else value


def _picks(held: int, allowed: list[int]) -> list[tuple[str, int]]:
    values = sorted(set(allowed))
    picks = [("held", held)]
    up = [v for v in values if v > held]
    down = [v for v in values if v < held]
    if up:
        picks.append(("up", up[0]))
    if down:
        picks.append(("down", down[-1]))
    return [*picks, ("min", values[0]), ("max", values[-1])]


def _primary(reasons: set[str]) -> str:
    if not reasons:
        return OK
    if RULES in reasons and len(reasons) == 1:
        return RULES
    return next((r for r in _ORDER if r in reasons), RULES)


async def _run_matrix() -> dict:
    tally = Counter()
    by_result = Counter()
    failures: list[str] = []
    offered_by_identity: dict[tuple, list[str]] = {}
    units = identities = settings_seen = 0

    for unit in _UNITS:
        units += 1
        for identity in unit["identities"]:
            identities += 1
            t = _Target(unit, identity)
            settings, rows = _offered(t)
            offered_by_identity[(t.label, t.device)] = [
                *(s.key for s in settings),
                *(r.key for r in rows),
            ]
            assert settings or rows, f"{t.label} 0x{t.device:04x}: nothing offered"
            catalogue = [_definition(t, s) for s in settings]
            work = [(s, "offered") for s in settings] + [
                (s, "withheld") for s in _withheld(t, settings)
            ]
            work += [(r, "row") for r in rows]
            for s, origin in work:
                settings_seen += 1
                row = _ROWS.get(s.key) if isinstance(s, BatteryRow) else None
                held = t.word(s.address)
                if held is None:
                    tally[SKIP] += 1
                    continue
                if row is not None:
                    allowed = _row_allowed(row, t)
                elif s.address in _WINDOW_OF and t.protocol in (3, 4, 5, 6):
                    allowed = _window_allowed(s.address)
                else:
                    d = catalogue[settings.index(s)] if origin == "offered" else _definition(t, s)
                    allowed = _plain_allowed(t, d)
                for kind, raw in _picks(held, allowed):
                    window = row is None and s.address in _WINDOW_OF and t.protocol in (3, 4, 5, 6)
                    rules: list[str] = []
                    extra = None
                    if row is not None:
                        reasons = _expect_row(row, t, raw)
                    elif window:
                        reasons = _expect_window(t, s.address, raw)
                        mode_at, start_at, end_at, _ = _WINDOWS[_WINDOW_OF[s.address]]
                        extra = {
                            "expectedMode": t.word(mode_at),
                            "expectedStart": t.word(start_at),
                            "expectedEnd": t.word(end_at),
                        }
                    elif d.get("tableless") and d["address"] in (320, 321, 330):
                        reasons = _expect_guarded(t, d, raw)
                    else:
                        reasons, rules = _expect_plain(t, catalogue, d, raw)
                    if SKIP in reasons:
                        tally[SKIP] += 1
                        continue
                    value = _display(raw, s.scale)
                    result = await t.write(s.key, value, extra)
                    message = result.get("message") or ""
                    expected = _primary(reasons)
                    tally[expected] += 1
                    what = (
                        f"{t.label} 0x{t.device:04x} {kind} {s.key} {value} "
                        f"(raw {raw}, holds {held}): expected {sorted(reasons) or [OK]}"
                        f"{' ' + ', '.join(rules) if rules else ''}, add-on "
                        f"{'ok' if result.get('ok') else message}"
                    )
                    if result.get("ok"):
                        by_result[OK] += 1
                        passed = not reasons
                    else:
                        got = _classify(message, window=window)
                        by_result[next(iter(sorted(got)), "unknown")] += 1
                        passed = bool(got & reasons)
                        if passed and got == {RULES}:
                            named = message.removeprefix("would break ").split(", ")
                            passed = named == rules
                    if not passed:
                        failures.append(what)
    return {
        "units": units,
        "identities": identities,
        "settings": settings_seen,
        "tally": tally,
        "by_result": by_result,
        "failures": failures,
        "offered": offered_by_identity,
    }


async def test_every_writable_setting_on_real_register_words():
    m = await _run_matrix()
    cases = sum(n for k, n in m["tally"].items() if k != SKIP)
    summary = (
        f"{m['units']} units, {m['identities']} identities, {m['settings']} settings, "
        f"{cases} cases, {m['tally'][SKIP]} skipped; expected {dict(m['tally'])}; "
        f"add-on {dict(m['by_result'])}"
    )
    print(summary)
    for line in m["failures"][:40]:
        print("FAIL", line)
    assert m["units"] == 13
    # Not vacuous: many cases, most accepted, and the refusal classes show.
    assert cases > 1000, summary
    assert m["tally"][OK] > cases // 2, summary
    for outcome in (READ_ONLY, RANGE, BATTERY, NO_SOURCE, STANDBY, RULES, RELATION, SCHEDULE):
        assert m["tally"][outcome] > 0, f"no {outcome} case: {summary}"
    assert not m["failures"], f"{len(m['failures'])} failures, first: {m['failures'][0]}"
