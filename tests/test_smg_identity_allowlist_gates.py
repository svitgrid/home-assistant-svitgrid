"""The add-on's SMG write gates read `smg_identity_allowlist.json` (svitgrid D-4266).

Each test swaps the table for one that differs from today's, and checks
that every gate follows it: the classic matches, the manual target check,
the battery rows, and the executor's live re-read before a write.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at import smg_identity_allowlist as allowlist
from custom_components.svitgrid.eybond_at.smg_identity_allowlist import (
    ALLOWLIST,
    AllowedKey,
)
from custom_components.svitgrid.eybond_at.smg_settings import (
    battery_rows_for,
    matches_p1_controls,
    matches_p11_priorities,
    rating_choice,
    smg_no_public_source,
    smg_settings_for,
    valid_manual_smg_target,
)
from tests.smg_identity_gate_matrix import P1_FW, _dispatch

P1_NEW = "3501_A6251128v1"
_UNITS = json.loads((Path(__file__).parent / "fixtures" / "smg-real-registers.json").read_text())
_REAL_10 = next(u for u in _UNITS["units"] if u["label"] == "real-10")
_WORDS = {int(a): w for a, w in _REAL_10["registers"].items()}
_P1_IDENTITY = next(i for i in ALLOWLIST if i.id == "p1-3501-A6250322v1")


def _with(*identities) -> tuple:
    return (*ALLOWLIST, *identities)


def _limited(key: str, **limits) -> tuple:
    """Today's table with one key of the P1 identity limited further."""
    keys = tuple(replace(k, **limits) if k.key == key else k for k in _P1_IDENTITY.keys)
    return tuple(replace(i, keys=keys) if i is _P1_IDENTITY else i for i in ALLOWLIST)


@pytest.fixture
def new_p1_firmware(monkeypatch):
    """The P1 identity copied for firmware 3501_A6251128v1, as an owner
    confirmation would add it."""
    monkeypatch.setattr(
        allowlist,
        "ALLOWLIST",
        _with(replace(_P1_IDENTITY, id="p1-3501-A6251128v1", firmware=P1_NEW)),
    )


async def _write(key, value, *, firmware=P1_NEW, live=None, words=None):
    payload = {
        "inverterId": "inv",
        "protocolNumber": 1,
        "deviceType": 0x3501,
        "firmware": firmware,
        "setting": key,
        "value": value,
    }
    return await _dispatch(
        words or _WORDS, 1, 0x3501, firmware, live, 24, "set_inverter_setting", payload
    )


def test_today_the_new_p1_firmware_opens_only_the_panel_display():
    ident = {"protocolNumber": 1, "deviceType": 0x3501, "firmware": P1_NEW}
    assert not matches_p1_controls(ident)
    assert not battery_rows_for(ident, 24)
    assert not valid_manual_smg_target({**ident, "setting": "outputPriorityP1", "value": 2})


def test_a_new_firmware_identity_opens_the_classic_gates(new_p1_firmware):
    ident = {"protocolNumber": 1, "deviceType": 0x3501, "firmware": P1_NEW}
    old = {**ident, "firmware": P1_FW}
    assert matches_p1_controls(ident)
    assert [r.key for r in battery_rows_for(ident, 24)] == [
        r.key for r in battery_rows_for(old, 24)
    ]
    assert valid_manual_smg_target({**ident, "setting": "outputPriorityP1", "value": 2})
    assert valid_manual_smg_target({**ident, "setting": "maxChargeCurrentP1", "value": 30})


async def test_a_new_firmware_identity_writes_as_the_old_one_does(new_p1_firmware):
    """Every P1 write decides on 3501_A6251128v1 as on 3501_A6250322v1."""
    keys = [k.key for k in _P1_IDENTITY.keys]
    assert len(keys) == 29
    for key in keys:
        for value in (0, 1, 2, 30):
            new = await _write(key, value, firmware=P1_NEW)
            old = await _write(key, value, firmware=P1_FW)
            assert new == old, f"{key} {value}: {new} != {old}"
    assert (await _write("outputPriorityP1", 2)).startswith("ok 2 301=2")


async def test_the_live_firmware_decides_before_a_write(new_p1_firmware):
    for key, value in (("outputPriorityP1", 2), ("maxChargeCurrentP1", 30), ("bulkTimeP1", 60)):
        got = await _write(key, value, live="firmware")
        assert got.startswith("refused"), f"{key}: {got}"
        assert "301=" not in got and "332=" not in got and "330=" not in got


async def test_a_target_outside_the_codes_is_refused(monkeypatch):
    monkeypatch.setattr(allowlist, "ALLOWLIST", _limited("outputPriorityP1", codes=(1, 2)))
    words = {**_WORDS, 301: 1}
    assert (await _write("outputPriorityP1", 2, firmware=P1_FW, words=words)).startswith(
        "ok 2 301=2"
    )
    for value in (0, 3):
        got = await _write("outputPriorityP1", value, firmware=P1_FW, words=words)
        assert got.startswith("refused 'Invalid SMG setting or target'"), got


async def test_an_unknown_current_code_is_refused(monkeypatch):
    assert _WORDS[301] not in (2, 3)
    monkeypatch.setattr(allowlist, "ALLOWLIST", _limited("outputPriorityP1", codes=(2, 3)))
    got = await _write("outputPriorityP1", 2, firmware=P1_FW)
    assert got.startswith("refused 'Missing or invalid SMG word'") and "301=" not in got, got


async def test_a_battery_row_takes_the_identity_bounds(monkeypatch):
    held = _WORDS[332]
    monkeypatch.setattr(
        allowlist, "ALLOWLIST", _limited("maxChargeCurrentP1", min=held - 100, max=held + 100)
    )
    inside = await _write("maxChargeCurrentP1", (held + 100) / 10, firmware=P1_FW)
    assert inside.startswith("ok"), inside
    got = await _write("maxChargeCurrentP1", (held + 110) / 10, firmware=P1_FW)
    assert got.startswith("refused") and "332=" not in got, got
    monkeypatch.setattr(
        allowlist, "ALLOWLIST", _limited("maxChargeCurrentP1", min=held + 10, max=held + 100)
    )
    got = await _write("maxChargeCurrentP1", (held + 50) / 10, firmware=P1_FW)
    assert got == "refused 'invalid value' None", got


async def test_a_classic_rating_takes_the_identity_codes(monkeypatch):
    monkeypatch.setattr(allowlist, "ALLOWLIST", _limited("outputVoltageP1", codes=(2200, 2300)))
    assert not valid_manual_smg_target(
        {
            "protocolNumber": 1,
            "deviceType": 0x3501,
            "firmware": P1_FW,
            "setting": "outputVoltageP1",
            "value": 240,
        }
    )
    held = _WORDS[320]
    monkeypatch.setattr(
        allowlist,
        "ALLOWLIST",
        _limited("outputVoltageP1", codes=tuple(c for c in (2200, 2300, 2400) if c != held)),
    )
    other = next(c for c in (2200, 2300, 2400) if c != held)
    got = await _write("outputVoltageP1", other / 10, firmware=P1_FW, words={**_WORDS, 201: 1})
    assert got.startswith("refused") and "320=" not in got, got


def test_protocol_11_follows_the_table(monkeypatch):
    seven_eight_oh_three = next(i for i in ALLOWLIST if i.id == "p11-7803")
    moved = replace(seven_eight_oh_three, id="p11-7901", device_types=(0x7901,))
    monkeypatch.setattr(allowlist, "ALLOWLIST", _with(moved))
    assert matches_p11_priorities({"protocolNumber": 11, "deviceType": 0x7901})
    assert not matches_p11_priorities({"protocolNumber": 11, "deviceType": 0x7801})
    unsourced = next(i for i in ALLOWLIST if i.id == "p11-7804")
    rating = AllowedKey("maxChargeCurrent", 332, "BENCH", None, 0, 600, None, "test")
    monkeypatch.setattr(
        allowlist,
        "ALLOWLIST",
        tuple(replace(i, keys=(*i.keys, rating)) if i is unsourced else i for i in ALLOWLIST),
    )
    assert not smg_no_public_source(11, 0x7804, "maxChargeCurrent")
    offered = {
        s.key: s
        for s in smg_settings_for(protocol_number=11, nominal_pack_voltage=24, device_type=0x7804)
    }
    assert set(offered) == {"outputVoltage", "outputFrequency", "maxChargeCurrent"}
    choice = rating_choice(11, 0x7804, 24, "maxChargeCurrent")
    assert choice.contains(600)
    assert not choice.contains(601)
    assert rating_choice(11, 0x7801, 24, "maxChargeCurrent") is None
    assert rating_choice(11, 0x7804, 24, "outputVoltage").allowed_codes == (2200, 2300, 2400)


def _p11_words(device: int, firmware: str) -> dict[int, int]:
    unit = next(u for u in _UNITS["units"] if u["label"] == "real-4")
    return {int(a): w for a, w in unit["registers"].items()}


async def _p11_write(device, firmware, key, value, *, live=None):
    payload = {
        "inverterId": "inv",
        "protocolNumber": 11,
        "deviceType": device,
        "firmware": firmware,
        "setting": key,
        "value": value,
    }
    return await _dispatch(
        _p11_words(device, firmware),
        11,
        device,
        firmware,
        live,
        24,
        "set_inverter_setting",
        payload,
    )


async def test_a_p11_priority_opened_for_one_build_reads_the_build_before_it_writes():
    """svitgrid D-4266: 301 opens on 7801_A6260126v1, not on 7801_A6250708v1."""
    assert (await _p11_write(0x7801, "7801_A6260126v1", "outputPriorityP11", 2)).startswith(
        "ok 2 301=2"
    )
    for got in (
        await _p11_write(0x7801, "7801_A6250708v1", "outputPriorityP11", 2),
        await _p11_write(0x7801, "7801_A6260126v1", "outputPriorityP11", 2, live="firmware"),
    ):
        assert got.startswith("refused") and "301=" not in got, got
    assert (await _p11_write(0x7803, "7803_A6260320v1", "outputPriorityP11", 2)).startswith(
        "ok 2 301=2"
    )
