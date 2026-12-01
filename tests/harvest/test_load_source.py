"""Off grid a 3-phase Deye's CT side (650-653) reads near zero and the house
load is the inverter output (633-635): svitgrid D-2989, the fallback of the
phone's `ModelRegisterDecoder` and the board's `phase_load_source_select`."""

from __future__ import annotations

import pytest

from custom_components.svitgrid.harvest import engine as eng

from .test_lost_words import DEYE, SPEC_DIR, _frame, _run, _spec

CT = ("loadPower", "loadPowerL1", "loadPowerL2", "loadPowerL3")
LEGS = ("inverterPowerL1", "inverterPowerL2", "inverterPowerL3")
MODELS = sorted(
    p.stem
    for p in SPEC_DIR.glob("*.json")
    if {*CT, *LEGS} <= {r.field for r in _spec(p.stem).reads}
)


def _loads(total=0, ct=(0, 0, 0), legs=(700, 800, 900)) -> dict[str, int]:
    return dict(zip((*CT, *LEGS), (total, *ct, *legs), strict=True))


def _busy(**kw):
    return _frame(DEYE, **_loads(**kw))


OFF_GRID = _busy()


async def _stored(monkeypatch, frame, spec=DEYE):
    _, payloads = await _run(monkeypatch, spec, [frame])
    return [payloads[0][f] for f in CT]


def test_the_models_with_both_load_sources():
    assert "deye_sg04lp3" in MODELS and "deye_sg01hp3" in MODELS
    assert len(MODELS) == 9


@pytest.mark.parametrize("model", MODELS)
async def test_an_idle_ct_side_stores_the_inverter_output(monkeypatch, model):
    spec = _spec(model)
    assert await _stored(monkeypatch, _frame(spec, **_loads()), spec) == [2400, 700, 800, 900]


@pytest.mark.parametrize(
    ("loads", "expected"),
    [
        pytest.param({"total": 7, "ct": (20, 20, 10)}, [2400, 700, 800, 900], id="CT at 50 W"),
        pytest.param({"total": 60, "ct": (20, 20, 11)}, [60, 20, 20, 11], id="CT at 51 W"),
        pytest.param({"total": 7, "legs": (20, 20, 10)}, [7, 0, 0, 0], id="output at 50 W"),
        pytest.param({"legs": (20, 20, 11)}, [51, 20, 20, 11], id="output at 51 W"),
        pytest.param({"legs": (700, 0xFC18, 900)}, [1600, 700, 0, 900], id="negative leg"),
        pytest.param({"legs": (700, 0xFFFF, 900)}, [1600, 700, 0, 900], id="lone 0xFFFF leg"),
        pytest.param({"legs": (0xFC18,) * 3}, [0, 0, 0, 0], id="every leg negative"),
    ],
)
async def test_the_choice_between_the_sides(monkeypatch, loads, expected):
    assert await _stored(monkeypatch, _busy(**loads)) == expected


@pytest.mark.parametrize("model", ["kstar_hybrid_3p_12k", "solax_x3_hybrid_g4_15k"])
async def test_a_derived_load_total_is_not_replaced(monkeypatch, model):
    spec = _spec(model)
    values = {**_loads(), "gridPower": 0}
    idle_legs = {**values, **dict.fromkeys(LEGS, 0)}
    busy = await _run(monkeypatch, spec, [_frame(spec, **values)])
    idle = await _run(monkeypatch, spec, [_frame(spec, **idle_legs)])
    assert busy[1][0]["loadPower"] == idle[1][0]["loadPower"]


async def _measured(monkeypatch, frame):
    seen = []

    class Store:
        async def append(self, payload, *, measured_fields):
            seen.append((payload, measured_fields))

    async def read_raw(*_args):
        return frame

    monkeypatch.setattr(eng, "read_raw", read_raw)
    await eng.poll_once(hass=None, spec=DEYE, cfg={}, inverter_id="i", store=Store())
    return seen[0]


async def test_the_load_is_measured_when_every_leg_is(monkeypatch):
    for frame in (OFF_GRID, _frame(DEYE, *CT, **_loads())):
        payload, measured = await _measured(monkeypatch, frame)
        assert payload["loadPower"] == 2400
        assert set(CT) <= measured


@pytest.mark.parametrize(
    "frame", [_frame(DEYE, 634, **_loads()), _busy(legs=(700, 0x7FFF, 900))], ids=["gone", "dead"]
)
async def test_a_load_short_of_a_leg_is_not_published_as_measured(monkeypatch, frame):
    payload, measured = await _measured(monkeypatch, frame)
    assert [payload[f] for f in CT] == [1600, 700, 0, 900]
    assert not {"loadPower", "loadPowerL2"} & measured
    assert {"loadPowerL1", "loadPowerL3"} <= measured


FILLED = [
    (0xFFFF, 0xFFFF, 0xFFFF),
    (0x7FFF, 0x7FFF, 0x7FFF),
    (0xFFFF, 0x7FFF, 0xFFFF),
]


@pytest.mark.parametrize(
    "bad",
    [
        *(pytest.param(_busy(legs=legs), id=f"filled {legs}") for legs in FILLED),
        pytest.param(_frame(DEYE, 634, **_loads(legs=(0xFFFF, 0, 0xFFFF))), id="filled, one gone"),
        pytest.param(_frame(DEYE, *LEGS, **_loads()), id="batch gone"),
        pytest.param(_frame(DEYE, 634, **_loads()), id="leg gone"),
        pytest.param(_busy(legs=(700, 0x7FFF, 900)), id="leg dead"),
        pytest.param(_frame(DEYE, 651, **_loads()), id="CT leg gone"),
    ],
)
async def test_lost_legs_discard_up_to_three_polls(monkeypatch, bad):
    frames = [OFF_GRID, bad, bad, bad, bad, OFF_GRID, bad, OFF_GRID]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 4, 5, 7]


async def test_a_lone_0xffff_leg_is_not_lost(monkeypatch):
    frames = [OFF_GRID, _busy(legs=(700, 0xFFFF, 900)), _busy(legs=(0xFFFF, 0xFFFF, 0))]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 1, 2]


@pytest.mark.parametrize("legs", FILLED)
async def test_a_busy_ct_side_needs_no_legs(monkeypatch, legs):
    on_grid = {"total": 900, "ct": (300, 300, 300)}
    frames = [
        _busy(**on_grid),
        _busy(**on_grid, legs=legs),
        _frame(DEYE, *LEGS, **_loads(900, (300,) * 3)),
    ]
    assert (await _run(monkeypatch, DEYE, frames))[0] == [0, 1, 2]


async def test_an_answer_on_grid_counts_once_off_grid(monkeypatch):
    on_grid = _busy(total=900, ct=(300, 300, 300))
    assert (await _run(monkeypatch, DEYE, [on_grid, _busy(legs=FILLED[0])]))[0] == [0]


@pytest.mark.parametrize("legs", FILLED)
async def test_legs_that_never_answered_never_discard(monkeypatch, legs):
    assert (await _run(monkeypatch, DEYE, [_busy(legs=legs)] * 3))[0] == [0, 1, 2]
