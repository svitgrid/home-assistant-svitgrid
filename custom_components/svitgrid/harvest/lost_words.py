"""Which polls are discarded for losing a PV, grid or load word, or on a
Victron a battery word (svitgrid D-2958, D-2960, D-2979, D-2989).

The board's rule (`discarding_losses` in `solarman_read_orchestrator.c`) and
the phone's (`_RequiredWord` in `inverter_service.dart`): only a word that has
answered before can discard a poll, and after GIVE_UP_AFTER losses in a row
polls are kept again until it answers. A register the unit never serves must
not silence it.
"""

from __future__ import annotations

from .decoder import RawRegisters, measured_reads
from .load_source import CT_LEGS, OUTPUT_LEGS, load_source, output_filled
from .register_spec import RegisterSpec

GIVE_UP_AFTER = 3  # SOLARMAN_DISCARD_GIVE_UP_AFTER on the board

# Each figure and the fields it is made from. `assemble_payload` sums the
# strings into pvPower, or takes totalPvPower when the spec has no string power.
_FIGURES = {
    "pvPower": ("totalPvPower", *(f"pv{n}Power" for n in range(1, 7))),
    "gridPower": ("gridPower",),
    "loadPower": ("loadPower",),
}


# A Victron GX answers 0 for a value it does not have (dbus_modbustcp,
# mappings.cpp, getValue()), and a connected pack never reads 0.0 V. In power,
# load or SOC a 0 cannot be told from a measured one, and the signed words have
# no such value: 0xFFFF there is a real -1 W. Only for Victron: nothing says
# that another brand's 0 V means the same.
_VICTRON_NO_VALUE = {"batteryVoltage": (0, 0xFFFF), "batterySoc": (0xFFFF,)}


def _victron_battery_words(spec: RegisterSpec, raw: RawRegisters) -> dict[str, bool]:
    """Each battery word that was read, and whether it holds a value. A word that
    was not read is left out: its poll is not judged by it."""
    out = {}
    for r in spec.reads:
        word = raw.get(r.unit_id, {}).get(r.address)
        if r.field in _VICTRON_NO_VALUE and word is not None:
            out[r.field] = word not in _VICTRON_NO_VALUE[r.field]
    return out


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

    def __init__(self, *, has_battery: bool | None = None) -> None:
        # Only a known "no battery" skips the battery words: one that never
        # answered discards nothing anyway.
        self._has_battery = has_battery is not False
        # (figure, field) -> losses in a row. A word is added when it first answers.
        self._lost: dict[tuple[str, str], int] = {}

    def observe(self, spec: RegisterSpec, raw: RawRegisters) -> list[str]:
        """Record one poll. Returns the figures it must be discarded for."""
        reads = measured_reads(spec, raw)
        # (figure, field, whether it answered). Every word is recorded, so each
        # keeps its own count.
        words = [
            (figure, field, reads[field] is not None)
            for figure in _FIGURES
            for field in _words_behind(spec, figure) & reads.keys()
        ]
        source = load_source(spec, raw)
        if source is not None:
            # The legs of both load sides: their answers are always recorded, and
            # a loss counts only while the choice between the sides rests on them.
            filled = output_filled(spec, raw)
            for field in (*CT_LEGS, *OUTPUT_LEGS):
                if field not in reads:
                    continue
                answered = reads[field] is not None and not (filled and field in OUTPUT_LEGS)
                if answered or source.in_doubt:
                    words.append(("loadPower", field, answered))
        if self._has_battery and spec.model_id.startswith("victron_"):
            battery = _victron_battery_words(spec, raw)
            words += [(field, field, answered) for field, answered in battery.items()]
        discard_for = []
        for figure, field, answered in words:
            key = (figure, field)
            if answered:
                self._lost[key] = 0
            elif self._lost.get(key, GIVE_UP_AFTER) < GIVE_UP_AFTER:
                self._lost[key] += 1
                if figure not in discard_for:
                    discard_for.append(figure)
        return discard_for
