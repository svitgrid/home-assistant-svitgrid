"""The SMG identity gates decide as they did before the allowlist (svitgrid D-4266).

`tests/fixtures/smg-identity-gate-golden.json` was recorded from the
hand-written gates, before `smg_identity_allowlist.json` replaced them. See
`smg_identity_gate_matrix.py` for the matrix and how to record it again.
"""

from __future__ import annotations

import json

from tests.smg_identity_gate_matrix import GOLDEN, record


def _diff(expected, actual, path: str = "") -> list[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        out = []
        for key in sorted(set(expected) | set(actual)):
            if key not in actual:
                out.append(f"{path}/{key}: missing now")
            elif key not in expected:
                out.append(f"{path}/{key}: new {actual[key]!r:.200}")
            else:
                out += _diff(expected[key], actual[key], f"{path}/{key}")
        return out
    if expected != actual:
        return [f"{path}: was {expected!r:.300}, now {actual!r:.300}"]
    return []


async def test_the_gates_decide_as_recorded():
    expected = json.loads(GOLDEN.read_text())
    actual = await record()
    differences = _diff(expected, actual)
    assert not differences, f"{len(differences)} decisions changed:\n" + "\n".join(differences[:40])


def test_the_matrix_is_not_vacuous():
    golden = json.loads(GOLDEN.read_text())
    outcomes = " ".join(" ".join(v) for v in golden["executor"].values() if isinstance(v, list))
    for needle in (
        "=> ok",
        "Inverter identity changed",
        "no_public_source",
        "Invalid SMG setting or target",
        "writeRefusedOutOfRange:unsupported rating",
        "relation_violated",
    ):
        assert needle in outcomes, needle
    matches = golden["pure"]["matches"].values()
    assert [True, False, False] in matches
    assert [False, True, False] in matches
    assert [False, False, True] in matches
