"""A poll that lost a PV, grid or load word which answered before is discarded
(svitgrid D-2958 and D-2960, the board's rule of #621 and D-2673 and the
phone's of D-2952 and D-2957)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.svitgrid.activity import ActivityTracker
from custom_components.svitgrid.harvest import engine as eng
from custom_components.svitgrid.harvest.register_spec import RegisterSpec

SPEC_DIR = Path(eng.__file__).parent.parent / "register_specs"


def _spec(model: str) -> RegisterSpec:
    return RegisterSpec.from_dict(json.loads((SPEC_DIR / f"{model}.json").read_text()))


DEYE = _spec("deye_sg04lp3")
CT_BATCH = (650, 651, 652, 653)


def _frame(spec: RegisterSpec, *lost: str | int, **values: int) -> dict:
    """Every word of `spec` answers 1, except fields or addresses in `lost`."""
    raw: dict[int, dict[int, int]] = {}
    for r in spec.reads:
        if r.field in lost or r.address in lost:
            continue
        for w in range(r.words):
            raw.setdefault(r.unit_id, {})[r.address + w] = values.get(r.field, 1)
    return raw


async def _run(monkeypatch, spec, frames, activity=None, **loop):
    """Run the real loop over `frames`; return (kept poll numbers, payloads)."""
    hass = SimpleNamespace(is_stopping=False)
    kept: list[int] = []
    payloads: list[dict] = []
    polled = 0

    async def read_raw(*_args):
        nonlocal polled
        frame = frames[polled]
        polled += 1
        hass.is_stopping = polled >= len(frames)
        return frame

    async def append(payload, *, measured_fields):
        kept.append(polled - 1)
        payloads.append(payload)

    monkeypatch.setattr(eng, "read_raw", read_raw)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await eng.run_direct_harvest_loop(
        hass=hass,
        store=SimpleNamespace(append=append),
        cadence=SimpleNamespace(interval_s=60),
        inverter_id="inv-1",
        cfg={},
        spec_holder=SimpleNamespace(spec=spec),
        activity=activity,
        **loop,
    )
    return kept, payloads


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(_frame(DEYE, "gridPower"), id="grid missing"),
        pytest.param(_frame(DEYE, gridPower=0x7FFF), id="grid sentinel"),
        pytest.param(_frame(DEYE, "loadPower"), id="load missing"),
        pytest.param(_frame(DEYE, loadPower=0xFFFF), id="load sentinel"),
        pytest.param(_frame(DEYE, *CT_BATCH), id="load batch"),
        pytest.param(
            _frame(DEYE, *CT_BATCH, inverterPowerL1=900), id="load batch, inverter output busy"
        ),
    ],
)
async def test_a_lost_word_that_answered_before_discards_the_poll(monkeypatch, bad):
    good = _frame(DEYE)
    kept, _ = await _run(monkeypatch, DEYE, [good, bad, good])
    assert kept == [0, 2]


async def test_the_discarded_poll_names_what_it_lost(monkeypatch):
    activity = ActivityTracker()
    await _run(monkeypatch, DEYE, [_frame(DEYE), _frame(DEYE, *CT_BATCH)], activity)
    last = list(activity.recent_ingests())[-1]
    assert last["status"] == "skipped"
    assert last["missing_fields"] == ["loadPower"]


async def test_after_three_losses_polls_are_kept_until_the_word_answers(monkeypatch):
    good, bad = _frame(DEYE), _frame(DEYE, "gridPower")
    frames = [good, bad, bad, bad, bad, bad, good, _frame(DEYE, "loadPower"), good, bad]
    kept, payloads = await _run(monkeypatch, DEYE, frames)
    assert kept == [0, 4, 5, 6, 8]
    assert "gridPower" not in payloads[1]


async def test_each_word_keeps_its_own_count(monkeypatch):
    no_grid, no_load = _frame(DEYE, "gridPower"), _frame(DEYE, "loadPower")
    frames = [_frame(DEYE), no_grid, no_grid, no_grid, no_load, no_grid]
    kept, _ = await _run(monkeypatch, DEYE, frames)
    assert kept == [0]


async def test_a_gated_poll_still_counts_for_the_words(monkeypatch):
    # No battery voltage: gated, but the grid word answered in it.
    frames = [_frame(DEYE, "batteryVoltage"), _frame(DEYE, "gridPower"), _frame(DEYE)]
    kept, _ = await _run(monkeypatch, DEYE, frames)
    assert kept == [2]


async def test_a_word_that_never_answered_never_discards(monkeypatch):
    missing, dead = _frame(DEYE, "gridPower", "loadPower"), _frame(DEYE, gridPower=0x7FFF)
    assert (await _run(monkeypatch, DEYE, [missing, missing]))[0] == [0, 1]
    assert (await _run(monkeypatch, DEYE, [dead, dead]))[0] == [0, 1]


async def test_a_measured_zero_and_a_signed_minus_one_are_kept(monkeypatch):
    frames = [_frame(DEYE), _frame(DEYE, gridPower=0, loadPower=0), _frame(DEYE, gridPower=0xFFFF)]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 1, 2]


async def test_a_lost_inverter_output_feeds_no_load_figure_while_the_ct_side_is_busy(monkeypatch):
    frames = [_frame(DEYE), _frame(DEYE, 633, 634, 635, loadPowerL1=900)]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 1]


async def test_the_memory_is_not_shared_between_loops(monkeypatch):
    await _run(monkeypatch, DEYE, [_frame(DEYE)])
    assert (await _run(monkeypatch, DEYE, [_frame(DEYE, "gridPower")]))[0] == [0]


@pytest.mark.parametrize("model", ["kstar_hybrid_3p_12k", "megarevo_r_h3_10k", "srne_anenji_12k"])
@pytest.mark.parametrize("leg", ["gridPowerL2", "loadPowerL2"])
async def test_a_leg_never_served_does_not_hide_the_loss_of_another(monkeypatch, model, leg):
    spec = _spec(model)
    unserved = ("gridPowerL3", "loadPowerL3")
    good = _frame(spec, *unserved)
    kept, _ = await _run(monkeypatch, spec, [good, _frame(spec, *unserved, leg), good])
    assert kept == [0, 2]


@pytest.mark.parametrize("half", ["gridImportPower", "gridExportPower"])
async def test_an_import_export_pair_is_lost_with_either_half(monkeypatch, half):
    spec = _spec("luxpower_sna_5000_wpv")
    kept, _ = await _run(monkeypatch, spec, [_frame(spec), _frame(spec, half), _frame(spec)])
    assert kept == [0, 2]


async def test_a_load_from_the_energy_balance_is_not_stored_without_its_pv(monkeypatch):
    spec = _spec("solax_x3_hybrid_g4_15k")
    frames = [_frame(spec), _frame(spec, "pv1Power"), _frame(spec, "gridPower"), _frame(spec)]
    assert (await _run(monkeypatch, spec, frames))[0] == [0, 3]


async def test_a_load_that_can_fall_back_to_the_inverter_output_is_not_replaced(monkeypatch):
    """No bundled spec uses this builtin; a served one may."""
    phases = [f"{side}PowerL{n}" for side in ("load", "inverter") for n in (1, 2, 3)]
    spec = RegisterSpec.from_dict(
        {
            "modelId": "fallback",
            "version": 1,
            "protocol": "solarman_v5",
            "port": 8899,
            "reads": [{"field": f, "address": 10 + i} for i, f in enumerate(phases)],
            "derivations": [
                {
                    "field": "loadPower",
                    "op": "builtin",
                    "builtin": "phase_load_ct_or_inverter",
                    "inputs": [*phases[:3], "|", *phases[3:]],
                }
            ],
        }
    )
    good = _frame(spec)
    frames = [good, _frame(spec, *phases[:3]), _frame(spec, *phases[3:]), good]
    assert (await _run(monkeypatch, spec, frames))[0] == [0, 3]


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(_frame(DEYE, "pv1Power"), id="missing"),
        pytest.param(_frame(DEYE, pv1Power=0xFFFF), id="sentinel"),
        pytest.param(_frame(DEYE, "pv1Power", "pv2Power", "pv3Power", "pv4Power"), id="all"),
    ],
)
async def test_a_lost_pv_word_that_answered_before_discards_the_poll(monkeypatch, bad):
    activity = ActivityTracker()
    kept, _ = await _run(monkeypatch, DEYE, [_frame(DEYE), bad, _frame(DEYE)], activity)
    assert kept == [0, 2]
    skipped = [e for e in activity.recent_ingests() if e["status"] == "skipped"]
    assert [e["missing_fields"] for e in skipped] == [["pvPower"]]


async def test_after_three_pv_losses_polls_are_kept_until_the_word_answers(monkeypatch):
    good, bad = _frame(DEYE), _frame(DEYE, "pv1Power")
    frames = [good, bad, bad, bad, bad, good, bad, good]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 4, 5, 7]


async def test_an_unused_string_never_discards_and_hides_no_other(monkeypatch):
    unused = _frame(DEYE, "pv2Power")
    dead = _frame(DEYE, pv2Power=0xFFFF)
    lost = _frame(DEYE, "pv1Power", "pv2Power")
    assert (await _run(monkeypatch, DEYE, [unused, dead, lost, unused]))[0] == [0, 1, 3]


async def test_a_measured_zero_of_pv_is_kept(monkeypatch):
    night = _frame(DEYE, pv1Power=0, pv2Power=0, pv3Power=0, pv4Power=0)
    assert (await _run(monkeypatch, DEYE, [_frame(DEYE), night]))[0] == [0, 1]


async def test_a_pv_word_that_feeds_no_power_never_discards(monkeypatch):
    frames = [_frame(DEYE), _frame(DEYE, "pv1Voltage", "pv1Current")]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 1]


@pytest.mark.parametrize("word", ["pv1Voltage", "pv1Current"])
@pytest.mark.parametrize("sentinel", [False, True])
async def test_a_pv_power_from_voltage_and_current_is_lost_with_either(monkeypatch, word, sentinel):
    spec = _spec("deye_sg01hp3")
    bad = _frame(spec, **{word: 0xFFFF}) if sentinel else _frame(spec, word)
    kept, _ = await _run(monkeypatch, spec, [_frame(spec), bad, _frame(spec)])
    assert kept == [0, 2]


@pytest.mark.parametrize(
    ("model", "field"),
    [
        ("goodwe_es_g2", "pv1Power"),
        ("huawei_sun2000", "totalPvPower"),
        ("swatten_sih_th_10k", "totalPvPower"),
    ],
)
@pytest.mark.parametrize("half", [0, 1])
async def test_a_32_bit_pv_power_is_lost_with_either_half(monkeypatch, model, field, half):
    spec = _spec(model)
    read = next(r for r in spec.reads if r.field == field)
    assert read.words == 2
    bad = _frame(spec)
    del bad[read.unit_id][read.address + half]
    kept, _ = await _run(monkeypatch, spec, [_frame(spec), bad, _frame(spec)])
    assert kept == [0, 2]


async def test_strings_that_a_spec_does_not_total_are_required_too(monkeypatch):
    """`assemble_payload` sums the strings itself; a served spec may not."""
    spec = RegisterSpec.from_dict(
        {
            "modelId": "no-total",
            "version": 1,
            "protocol": "solarman_v5",
            "port": 8899,
            "reads": [
                {"field": f, "address": 10 + i}
                for i, f in enumerate(("pv1Power", "pv2Power", "gridPower", "loadPower"))
            ],
            "derivations": [],
        }
    )
    frames = [_frame(spec), _frame(spec, "pv2Power"), _frame(spec)]
    assert (await _run(monkeypatch, spec, frames))[0] == [0, 2]


async def test_every_bundled_spec_requires_each_of_its_pv_powers(monkeypatch):
    for path in sorted(SPEC_DIR.glob("*.json")):
        spec = _spec(path.stem)
        powers = {r.field for r in spec.reads if r.field.endswith("Power")}
        powers |= {f for d in spec.derivations if d.builtin == "pv_power_from_vi" for f in d.inputs}
        for field in (f for f in powers if f.startswith(("pv", "totalPv"))):
            frames = [_frame(spec), _frame(spec, field), _frame(spec)]
            kept, _ = await _run(monkeypatch, spec, frames)
            assert kept == [0, 2], (path.stem, field)


# A Victron GX answers 0 for a value it does not have, in every type
# (dbus_modbustcp, mappings.cpp, getValue()): D-2979, the add-on half of D-2971.
VICTRON = _spec("victron_multiplus_ii_3k")
VICTRON_MODELS = sorted(p.stem for p in SPEC_DIR.glob("victron_*.json"))
NO_BATTERY_DATA = [("batteryVoltage", 0), ("batteryVoltage", 0xFFFF), ("batterySoc", 0xFFFF)]


@pytest.mark.parametrize("model", VICTRON_MODELS)
@pytest.mark.parametrize(("field", "word"), NO_BATTERY_DATA)
async def test_a_victron_battery_word_with_no_value_discards_three_polls(
    monkeypatch, model, field, word
):
    spec = _spec(model)
    good, bad = _frame(spec), _frame(spec, **{field: word})
    activity = ActivityTracker()
    frames = [good, bad, bad, bad, bad, good, bad, good]
    kept, _ = await _run(monkeypatch, spec, frames, activity)
    assert kept == [0, 4, 5, 7]
    skipped = [e for e in activity.recent_ingests() if e["status"] == "skipped"]
    assert [e["missing_fields"] for e in skipped] == [[field]] * 4


@pytest.mark.parametrize(("field", "word"), NO_BATTERY_DATA)
async def test_a_victron_battery_that_never_answered_never_discards(monkeypatch, field, word):
    bad = _frame(VICTRON, **{field: word})
    assert (await _run(monkeypatch, VICTRON, [bad] * 5))[0] == [0, 1, 2, 3, 4]


async def test_victron_battery_words_lost_together_spend_one_limit(monkeypatch):
    good = _frame(VICTRON)
    bad = _frame(VICTRON, batteryVoltage=0, batterySoc=0, batteryPower=0, batteryCurrent=0)
    assert (await _run(monkeypatch, VICTRON, [good, *[bad] * 4]))[0] == [0, 4]


@pytest.mark.parametrize("word", [0, 0xFFFF])
async def test_victron_signed_words_and_measured_zeros_are_kept(monkeypatch, word):
    signed = _frame(VICTRON, batteryPower=word, gridPower=word)
    zeros = _frame(VICTRON, batterySoc=0, loadPower=0)
    kept, payloads = await _run(monkeypatch, VICTRON, [_frame(VICTRON), signed, zeros])
    assert kept == [0, 1, 2]
    expected = -1 if word else 0
    assert payloads[1]["batteryPower"] == payloads[1]["gridPower"] == expected


@pytest.mark.parametrize(
    ("has_battery", "kept"), [(True, [0, 2]), (None, [0, 2]), (False, [0, 1, 2])]
)
async def test_a_victron_without_a_battery_is_not_judged_by_its_words(
    monkeypatch, has_battery, kept
):
    bad = _frame(VICTRON, batteryVoltage=0, batterySoc=0xFFFF)
    frames = [_frame(VICTRON), bad, _frame(VICTRON)]
    assert (await _run(monkeypatch, VICTRON, frames, has_battery=has_battery))[0] == kept


async def test_an_unread_victron_battery_word_spends_no_limit(monkeypatch):
    """The poll is gated for the missing field already."""
    missing = _frame(VICTRON, "batteryVoltage")
    frames = [_frame(VICTRON), *[missing] * 4, _frame(VICTRON, batteryVoltage=0)]
    assert (await _run(monkeypatch, VICTRON, frames))[0] == [0]


@pytest.mark.parametrize("field", ["batteryVoltage", "batterySoc"])
@pytest.mark.parametrize("word", [0, 0xFFFF])
async def test_battery_words_of_other_brands_are_not_judged(monkeypatch, field, word):
    frames = [_frame(DEYE), _frame(DEYE, **{field: word})]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 1]
