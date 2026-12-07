"""An import above the model limit is kept when its phases prove it (svitgrid D-3024).

The add-on half of D-1839. A house whose grid CT sits upstream of loads that
never pass through the inverter can draw more than 1.5 x the rating: «Deye12»
(deye_sg04lp3, limit 18 kW) imports 19-21 kW on winter nights. The validator
zeroed `gridPower` and stripped `loadPower` there, so the island stored a
quarter of the day's import.

The cases are those of the monorepo's
`packages/reading-core/src/__tests__/load-power-over-limit-strips.test.ts`.
"""

from __future__ import annotations

import pytest

from custom_components.svitgrid import edge_reading_pipeline as pipeline

_NOW_MS = 1_796_000_000_000

_NIGHT = {
    "pvPower": 0,
    "batteryPower": 14,
    "batteryVoltage": 55.9,
    "batterySoc": 99,
    "gridVoltage": 214.2,
    "phaseVoltages": [214.2, 224.2, 223.6],
    "generatorPower": 44.8,
    "gridPower": 18992,
    "loadPower": 20204,
    "phaseGridPowers": [5640, 7668, 5684],
    "phaseLoads": [6677, 7030, 6497],
}


def _validate(data: dict, model_id: str = "deye_sg04lp3"):
    ctx = pipeline.InverterContext(model_id=model_id, has_battery=True)
    _warnings, corrected, sanitized = pipeline._validate_reading(dict(data), ctx, None, _NOW_MS)
    return corrected, sanitized


def test_keeps_an_import_and_a_load_the_phases_add_up_to():
    corrected, s = _validate(_NIGHT)
    assert s["gridPower"] == 18992
    assert s["loadPower"] == 20204
    assert "gridPower" not in corrected
    assert "loadPower" not in corrected


@pytest.mark.parametrize("phases", [[1640, 2668, 1684], [], None, [18992]])
def test_still_zeroes_an_import_the_phases_do_not_confirm_and_strips_its_load(phases):
    data = {**_NIGHT, "phaseGridPowers": phases}
    if phases is None:
        del data["phaseGridPowers"]
    _corrected, s = _validate(data)
    assert s["gridPower"] == 0
    assert "loadPower" not in s


@pytest.mark.parametrize("k", [0.6, 0.9, 0.92, 1.08, 1.1, 1.4])
def test_keeps_them_when_the_newest_phase_sample_is_off_the_window_mean(k):
    _corrected, s = _validate(
        {
            **_NIGHT,
            "phaseGridPowers": [w * k for w in _NIGHT["phaseGridPowers"]],
            "phaseLoads": [w * k for w in _NIGHT["phaseLoads"]],
        }
    )
    assert s["gridPower"] == 18992
    assert s["loadPower"] == 20204


def test_drops_a_load_its_own_phases_contradict_and_keeps_the_import():
    _corrected, s = _validate({**_NIGHT, "phaseLoads": [2000, 2000, 2000]})
    assert s["gridPower"] == 18992
    assert "loadPower" not in s


@pytest.mark.parametrize(
    "model_id", ["kstar_hybrid_3p_12k", "solax_x3_hybrid_g4_15k", "unknown_model"]
)
def test_proves_nothing_on_a_model_whose_total_is_the_sum_of_its_phases(model_id):
    # A corrupt leg would vouch for itself where the total is summed from the
    # phases, so only models with a total register of their own get the proof.
    limit = pipeline.limits_for_model(model_id).max_grid_power_w
    grid = round(limit * 1.4)
    leg = grid / 3
    _corrected, s = _validate(
        {**_NIGHT, "loadPower": 500, "gridPower": grid, "phaseGridPowers": [leg, leg, leg]},
        model_id,
    )
    assert s["gridPower"] == 0


def test_still_zeroes_an_import_past_twice_the_limit():
    _corrected, s = _validate(
        {**_NIGHT, "gridPower": 36300, "phaseGridPowers": [12100, 12100, 12100]}
    )
    assert s["gridPower"] == 0


def test_still_zeroes_an_export_over_the_limit():
    _corrected, s = _validate(
        {
            **_NIGHT,
            "pvPower": 20000,
            "loadPower": 500,
            "gridPower": -18900,
            "phaseGridPowers": [-6300, -6300, -6300],
        }
    )
    assert s["gridPower"] == 0


def test_strips_a_load_nothing_supplies_so_the_reading_is_never_rejected_for_it():
    corrected, s = _validate({**_NIGHT, "gridPower": 5000, "phaseGridPowers": [1700, 1700, 1600]})
    assert "loadPower" not in s
    assert s["gridPower"] == 5000
    assert "energyBalance" not in corrected
