"""Which side of a 3-phase Deye the house load comes from (svitgrid D-2989).

The CT-side words (650-653) read near zero off grid or without CTs, and the
house load is then the inverter output (633-635). The phone decides this in
`ModelRegisterDecoder` and the board in `phase_load_source_select`; the numbers
here must stay the same. The spec builtin `phase_load_ct_or_inverter` cannot
say it: it has no floor for the output side, does not clamp a negative leg, and
replaces the total register on the CT side too.
"""

from __future__ import annotations

from dataclasses import dataclass

from .decoder import RawRegisters, decode, measured_reads
from .register_spec import RegisterSpec

CT_IDLE_MAX_W = 50.0  # PHASE_LOAD_CT_IDLE_MAX_W on the board
OUTPUT_MIN_W = 50.0

CT_LEGS = ("loadPowerL1", "loadPowerL2", "loadPowerL3")
OUTPUT_LEGS = ("inverterPowerL1", "inverterPowerL2", "inverterPowerL3")


@dataclass(frozen=True)
class LoadSource:
    """One poll's answer to "which side is the load?"."""

    # The CT side is idle, so the choice rests on every leg of both sides.
    in_doubt: bool
    # The load fields to store in place of the CT side's; empty when it stands.
    stored: dict[str, float]
    # Those of them that every word behind them measured.
    measured: dict[str, float]


def output_filled(spec: RegisterSpec, raw: RawRegisters) -> bool:
    """Whether a logger filled the output legs: each that answered is a sentinel.
    The legs are signed, so 0xFFFF on one of several is a measured -1 W."""
    words = [
        raw.get(r.unit_id, {}).get(r.address)
        for r in spec.reads
        if r.field in OUTPUT_LEGS and r.words == 1
    ]
    return all(w in (None, 0xFFFF, 0x7FFF) for w in words)


def load_source(spec: RegisterSpec, raw: RawRegisters) -> LoadSource | None:
    """None for a spec that cannot choose: it lacks a side, or derives its total
    (KSTAR sums its legs, SolaX balances), which the fallback must not replace."""
    reads = {r.field for r in spec.reads}
    if not reads.issuperset(("loadPower", CT_LEGS[0], OUTPUT_LEGS[0])) or any(
        d.field == "loadPower" for d in spec.derivations
    ):
        return None
    fields = decode(spec, raw)
    ct_sum = sum(fields.get(f) or 0.0 for f in CT_LEGS)
    # A leg feeding the other way is no load.
    legs = {f: max(0.0, fields.get(f) or 0.0) for f in OUTPUT_LEGS if f in reads}
    total = sum(legs.values())
    in_doubt = ct_sum <= CT_IDLE_MAX_W
    if not in_doubt or total <= OUTPUT_MIN_W:
        return LoadSource(in_doubt, {}, {})
    # The phases follow the total: the app draws one as the sum of the other.
    answered = measured_reads(spec, raw)
    phase_of = dict(zip(OUTPUT_LEGS, CT_LEGS, strict=True))
    stored = {phase_of[f]: w for f, w in legs.items()}
    measured = {phase_of[f]: w for f, w in legs.items() if answered[f] is not None}
    if len(measured) == len(legs):
        measured["loadPower"] = total
    return LoadSource(in_doubt, {"loadPower": total, **stored}, measured)
