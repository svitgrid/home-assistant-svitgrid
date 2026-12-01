"""Which polls are discarded for losing a PV, grid or load word (svitgrid
D-2958, D-2960).

The board's rule (`discarding_losses` in `solarman_read_orchestrator.c`) and
the phone's (`_RequiredWord` in `inverter_service.dart`): only a word that has
answered before can discard a poll, and after GIVE_UP_AFTER losses in a row
polls are kept again until it answers. A register the unit never serves must
not silence it.
"""

from __future__ import annotations

from .decoder import RawRegisters, measured_reads
from .register_spec import RegisterSpec

GIVE_UP_AFTER = 3  # SOLARMAN_DISCARD_GIVE_UP_AFTER on the board

# Each figure and the fields it is made from. `assemble_payload` sums the
# strings into pvPower, or takes totalPvPower when the spec has no string power.
_FIGURES = {
    "pvPower": ("totalPvPower", *(f"pv{n}Power" for n in range(1, 7))),
    "gridPower": ("gridPower",),
    "loadPower": ("loadPower",),
}


def _words_behind(spec: RegisterSpec, figure: str) -> set[str]:
    """The fields that `figure` is built from, its own included, through chained
    derivations. A load built from the energy balance has no register of its
    own, so it stops there: PV and battery words are not load words."""
    out: set[str] = set()
    todo = list(_FIGURES[figure])
    while todo:
        field = todo.pop()
        if field in out:
            continue
        out.add(field)
        for d in spec.derivations:
            if d.field == field and d.builtin != "load_energy_balance":
                todo.extend(d.inputs)
    return out


class LostWords:
    """The memory of one inverter's harvest loop: one count per word."""

    def __init__(self) -> None:
        # (figure, field) -> losses in a row. A word is added when it first answers.
        self._lost: dict[tuple[str, str], int] = {}

    def observe(self, spec: RegisterSpec, raw: RawRegisters) -> list[str]:
        """Record one poll. Returns the figures it must be discarded for."""
        reads = measured_reads(spec, raw)
        discard_for = []
        for figure in _FIGURES:
            # Every word is recorded, so each keeps its own count.
            for field in _words_behind(spec, figure) & reads.keys():
                key = (figure, field)
                if reads[field] is not None:
                    self._lost[key] = 0
                elif self._lost.get(key, GIVE_UP_AFTER) < GIVE_UP_AFTER:
                    self._lost[key] += 1
                    if figure not in discard_for:
                        discard_for.append(figure)
        return discard_for
