"""A poll that lost a grid or load word which answered before is discarded
(svitgrid D-2958, the board's rule of D-2673 and the phone's of D-2952)."""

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


async def _run(monkeypatch, spec, frames, activity=None):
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


async def test_a_lost_inverter_output_feeds_no_load_figure(monkeypatch):
    frames = [_frame(DEYE), _frame(DEYE, 633, 634, 635)]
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


async def test_a_load_from_the_energy_balance_requires_the_grid_only(monkeypatch):
    spec = _spec("solax_x3_hybrid_g4_15k")
    frames = [_frame(spec), _frame(spec, "pv1Power"), _frame(spec, "gridPower"), _frame(spec)]
    assert (await _run(monkeypatch, spec, frames))[0] == [0, 1, 3]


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
