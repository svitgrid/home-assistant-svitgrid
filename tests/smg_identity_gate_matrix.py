"""The SMG identity gates' decisions over an identity x key matrix (svitgrid D-4266).

`tests/fixtures/smg-identity-gate-golden.json` holds these decisions as the
hand-written gates made them, before `smg_identity_allowlist.json` replaced
them. `test_smg_identity_gate_golden.py` computes them again and compares.

Two layers:

- `pure`: the catalogue and the checks that take an identity: the classic
  and priority matches, `smg_settings_for`, `battery_rows_for`,
  `smg_no_public_source` and `valid_manual_smg_target`.
- `executor`: `EybondSmgSettingsExecutor.dispatch` on the register words of
  the real protocol 1 and 11 units in `smg-real-registers.json` (and a
  protocol 2 unit made from one), under every identity each unit
  can be and some it is not, also when the live device type or firmware
  differs from the session's: every write a key allows and refuses, and the
  settings read.

To record the fixture again, run from the repository root:

    python -m tests.smg_identity_gate_matrix

Record it only when a change of decision is intended, and say why in the
commit.
"""

from __future__ import annotations

import asyncio
import json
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
    BATTERY_ROWS,
    MANUAL_SMG_BY_KEY,
    P1_CONTROLS,
    P2_CONTROLS,
    P11_PRIORITIES,
    WINDOW_BASE,
    WINDOW_FIELDS,
    WINDOW_GROUPS,
    BatteryRow,
    SmgSetting,
    battery_rows_for,
    matches_p1_controls,
    matches_p2_controls,
    matches_p11_priorities,
    smg_no_public_source,
    smg_settings_for,
    valid_manual_smg_target,
)

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN = FIXTURES / "smg-identity-gate-golden.json"

P1_FW = "3501_A6250322v1"
P2_FW = "2300_B0250426p1"
PROTOCOLS = (1, 2, 4, 6, 11)
DEVICE_TYPES = (None, 0, 0x3501, 0x4101, 0x2300, 0x7801, 0x7803, 0x7804, 0x7901, 0x8401, True)
FIRMWARES = (None, P1_FW, P2_FW, "3501_A6251128v1", P1_FW + " ")
PACKS = (12, 24, 36, 48)
# Builds an identity names, with a build of the same type it does not name
# and the unread build (svitgrid D-4266, the evidence of 2026-12-24).
EXTRA_IDENTITIES = (
    (1, 0x3501, "3501_A6250424v1"),
    (1, 0x3700, None),
    (1, 0x3700, "3700_A6250424v1"),
    (1, 0x3700, "3700_A6251127v1"),
    (11, 0x7801, "7801_A6260126v1"),
    (11, 0x7801, "7801_A6251208v1"),
    (11, 0x7801, "7801_A6250708v1"),
    (11, 0x7803, "7803_A6260126v1"),
    (11, 0x7804, "7804_A6260126v1"),
    (11, 0x7804, "7804_A6251208v1"),
    (11, 0x7901, "7901_A6260126v1"),
    (11, 0x7901, "7901_A6251208v1"),
    (11, 0x7901, "7901_A6250521v2"),
    (11, 0x7903, None),
    (11, 0x7903, "7903_A6260126v1"),
    (11, 0x7903, "7903_A6260424v1"),
    (11, 0x7904, None),
    (11, 0x7904, "7904_A6260424v1"),
    (11, 0x7904, "7904_A6260126v1"),
    (11, 0x7904, "7904_A6251230v1"),
    (2, 0x2300, "2300_B0260313p1"),
    (2, 0x2300, "2300_B0251127p1"),
)


def _intervals(accepts, low: int, high: int) -> list[list[int]]:
    """The raw words in [low, high] that `accepts`, as inclusive runs."""
    runs: list[list[int]] = []
    for raw in range(low, high + 1):
        if not accepts(raw):
            continue
        if runs and runs[-1][1] == raw - 1:
            runs[-1][1] = raw
        else:
            runs.append([raw, raw])
    return runs


def _span(s: SmgSetting) -> tuple[int, int]:
    return min(s.raw_min, 0) - 1, max(s.raw_max * 2, 2400) + 1


_SHAPES: dict[str, int] = {}


def _setting(s: SmgSetting) -> str:
    """`key@address#shape`: the shape numbers the raw words `contains`
    accepts, listed once in the fixture's `shapes`."""
    low, high = _span(s)
    shape = json.dumps(_intervals(s.contains, low, high), separators=(",", ":"))
    number = _SHAPES.setdefault(shape, len(_SHAPES))
    return f"{s.key}@{s.address}#{number}"


def _samples(s: SmgSetting) -> list[float]:
    """Display values around the setting's bounds and the known codes."""
    raws = {s.raw_min - 1, s.raw_min, s.raw_min + 1, (s.raw_min + s.raw_max) // 2}
    raws |= {s.raw_max - 1, s.raw_max, s.raw_max + 1, 0, 1, 2, 3, 4, 5, 8}
    raws |= {2000, 2200, 2250, 2300, 2400, 5000, 6000, 330, 900}
    values = sorted({round(r * s.scale, 6) for r in raws if r >= 0})
    return [int(v) if v == int(v) else v for v in values]


def _identity(protocol, device, firmware) -> dict:
    ident: dict = {"protocolNumber": protocol}
    if device is not None:
        ident["deviceType"] = device
    if firmware is not None:
        ident["firmware"] = firmware
    return ident


def _name(ident: dict) -> str:
    return json.dumps(ident, sort_keys=True)


def pure() -> dict:
    out: dict = {"matches": {}, "catalogue": {}, "rows": {}, "noSource": {}, "manual": {}}
    keys = sorted(
        {*MANUAL_SMG_BY_KEY}
        | {
            s.key
            for p in PROTOCOLS
            for pack in PACKS
            for s in smg_settings_for(protocol_number=p, nominal_pack_voltage=pack)
        }
        | {"backlight", "autoReturn", "unknownKey"}
    )
    for protocol in PROTOCOLS:
        for device in DEVICE_TYPES:
            dt = device if type(device) is int else None
            for pack in PACKS:
                name = f"{protocol}|{device!r}|{pack}"
                out["catalogue"][name] = [
                    _setting(s)
                    for s in smg_settings_for(
                        protocol_number=protocol, nominal_pack_voltage=pack, device_type=dt
                    )
                ]
            out["noSource"][f"{protocol}|{device!r}"] = [
                k for k in keys if smg_no_public_source(protocol, device, k)
            ]
            for firmware in FIRMWARES:
                ident = _identity(protocol, device, firmware)
                name = _name(ident)
                out["matches"][name] = [
                    matches_p1_controls(ident),
                    matches_p2_controls(ident),
                    matches_p11_priorities(ident),
                ]
                for pack in (*PACKS, None):
                    rows = battery_rows_for(ident, pack)
                    if rows:
                        out["rows"][f"{name}|{pack}"] = [_setting(r) for r in rows]
                manual = {}
                for key, s in sorted(MANUAL_SMG_BY_KEY.items()):
                    ok = [
                        v
                        for v in _samples(s)
                        if valid_manual_smg_target({**ident, "setting": key, "value": v})
                    ]
                    if ok:
                        manual[key] = ok
                if manual:
                    out["manual"][name] = manual
    for protocol, device, firmware in EXTRA_IDENTITIES:
        ident = _identity(protocol, device, firmware)
        name = _name(ident)
        out["matches"][name] = [
            matches_p1_controls(ident),
            matches_p2_controls(ident),
            matches_p11_priorities(ident),
        ]
        for pack in (*PACKS, None):
            rows = battery_rows_for(ident, pack)
            if rows:
                out["rows"][f"{name}|{pack}"] = [_setting(r) for r in rows]
        manual = {}
        for key, s in sorted(MANUAL_SMG_BY_KEY.items()):
            ok = [
                v
                for v in _samples(s)
                if valid_manual_smg_target({**ident, "setting": key, "value": v})
            ]
            if ok:
                manual[key] = ok
        if manual:
            out["manual"][name] = manual
        out["noSource"][name] = [
            k
            for k in keys
            if smg_no_public_source(protocol, device, k, *(() if firmware is None else (firmware,)))
        ]
    out["rowApplies"] = sorted(
        f"{r.key}|{_name(_identity(p, d, f))}"
        for r in BATTERY_ROWS
        for p in PROTOCOLS
        for d in DEVICE_TYPES
        for f in FIRMWARES
        if r.applies_to(_identity(p, d, f))
    )
    return out


# ── the executor on real register words ───────────────────────────────────


class _Session:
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


def _units() -> list[dict]:
    """The real units, a protocol 2 unit made from a protocol 1 one, and
    identities each unit is not."""
    units = json.loads((FIXTURES / "smg-real-registers.json").read_text())["units"]
    out = []
    for u in units:
        if u["protocolNumber"] not in (1, 2, 11):
            continue
        identities = [(i["deviceType"], i["firmware"]) for i in u["identities"]]
        if u["protocolNumber"] == 1:
            identities += [(0x3501, "3501_A6251128v1"), (0x3502, P1_FW)]
        if u["protocolNumber"] == 11:
            identities += [(0x7901, None)]
        if u["label"] in ("real-4", "real-6", "real-10"):
            identities += [(d, f) for p, d, f in EXTRA_IDENTITIES if p == u["protocolNumber"]]
        out.append({**u, "ids": identities})
    p1 = next(u for u in units if u["protocolNumber"] == 1 and u["packVoltage"] == 24)
    out.append(
        {
            **p1,
            "label": "p2-from-" + p1["label"],
            "protocolNumber": 2,
            "ids": [(0x2300, P2_FW), (0x2300, "2300_B0250426p2"), (0x2301, P2_FW)],
        }
    )
    return out


def _keys(protocol: int, pack: int) -> list[str]:
    keys = {s.key for s in smg_settings_for(protocol_number=protocol, nominal_pack_voltage=pack)}
    keys |= {s.key for s in (*P1_CONTROLS, *P2_CONTROLS, *P11_PRIORITIES)}
    keys |= {"outputPriorityA11", "op2OutputA11"}
    keys |= {r.key for r in BATTERY_ROWS if protocol in r.row_protocols}
    return sorted(keys)


def _setting_for(key: str, protocol: int, pack: int) -> SmgSetting:
    for s in smg_settings_for(protocol_number=protocol, nominal_pack_voltage=pack):
        if s.key == key:
            return s
    s = MANUAL_SMG_BY_KEY[key]
    if isinstance(s, BatteryRow):
        return s.for_target(pack, None) or s
    return s


def _display(raw: int, s: SmgSetting) -> float | int:
    value = round(raw * s.scale, 6)
    return int(value) if value == int(value) else value


async def _dispatch(words, protocol, device, firmware, live, pack, command, payload) -> dict:
    session_words = {**words, REG_PROTOCOL: protocol, REG_DEVICE_TYPE: device}
    if firmware:
        session_words.update(_firmware_words(firmware))
    if live == "type":
        session_words[REG_DEVICE_TYPE] = device + 1
    elif live == "firmware":
        session_words.update(_firmware_words((firmware or "x")[:-1] + "x"))
    session = _Session(session_words, DeviceIdentity(protocol, device, "unit", firmware or ""))
    ex = EybondSmgSettingsExecutor(
        hub=_Hub(session), inverter_serial="unit", inverter_id="inv", nominal_pack_voltage=pack
    )
    try:
        result = await ex.dispatch(command, payload)
    except Exception as err:  # noqa: BLE001 — a refusal by exception is a decision too
        return f"raised {type(err).__name__}: {err}"
    if command != "set_inverter_setting":
        return result
    written = " ".join(
        f"{a}={w}" for a, w in sorted(session.words.items()) if session_words.get(a) != w
    )
    if result.get("ok"):
        return f"ok {result.get('readBack')!r} {written}".rstrip()
    rest = {k: v for k, v in result.items() if k not in ("ok", "message", "readBack")}
    return f"refused {result.get('message')!r} {result.get('readBack')!r} {rest or ''} {written}".rstrip()


async def executor() -> dict:
    out: dict = {}
    for u in _units():
        protocol, pack = u["protocolNumber"], u["packVoltage"]
        words = {int(a): w for a, w in u["registers"].items()}
        for device, firmware in u["ids"]:
            ident = _identity(protocol, device, firmware)
            prefix = f"{u['label']}|{device:#06x}|{firmware}"
            read = await _dispatch(
                words, protocol, device, firmware, None, pack, "read_inverter_settings", {}
            )
            out[f"{prefix}|read"] = read
            for key in _keys(protocol, pack):
                s = _setting_for(key, protocol, pack)
                held = words.get(s.address, 0)
                raws = sorted({held, s.raw_min, s.raw_max, s.raw_max + 1, max(s.raw_min - 1, 0)})
                extra = {}
                if key in WINDOW_BASE:
                    group = WINDOW_GROUPS[WINDOW_BASE[key]]
                    extra = {
                        f: words.get(g.address, 0)
                        for f, g in zip(WINDOW_FIELDS, group, strict=True)
                    }
                for live in (None, "type", "firmware"):
                    for raw in raws if live is None else [raws[-2]]:
                        value = _display(raw, s)
                        payload = {"inverterId": "inv", **ident, "setting": key, "value": value}
                        got = await _dispatch(
                            words,
                            protocol,
                            device,
                            firmware,
                            live,
                            pack,
                            "set_inverter_setting",
                            {**payload, **extra},
                        )
                        out.setdefault(f"{prefix}|{live}|{key}", []).append(f"{value} => {got}")
    return out


async def record() -> dict:
    _SHAPES.clear()
    decisions = {"pure": pure(), "executor": await executor()}
    decisions["shapes"] = list(_SHAPES)
    return json.loads(json.dumps(decisions))


if __name__ == "__main__":
    GOLDEN.write_text(json.dumps(asyncio.run(record()), sort_keys=True, indent=0) + "\n")
    print(f"wrote {GOLDEN} ({GOLDEN.stat().st_size} bytes)")
