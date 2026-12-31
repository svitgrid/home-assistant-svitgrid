"""Which Anern EVO an inverter is, by its size (svitgrid D-3743).

No reply names the model, and the brand can't be read. The phone and the ED
board are held to the same answers by `anern_identity.json`.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence

# The battery's rated volts and the rated watts of each model.
EVO_SIZES = {
    "anern_evo_2000": (12, 1600),
    "anern_evo_3200": (24, 3000),
    "anern_evo_4200": (24, 4200),
    "anern_evo_6200": (48, 6200),
    "anern_evo_7200": (48, 7200),
    "anern_evo_8200": (48, 8200),
    "anern_evo_10200": (48, 10200),
}
# Known by watts and volts alone: their owners have them already, and some
# print the current of another size.
_BY_WATTS = frozenset({"anern_evo_4200", "anern_evo_6200"})
# The apparent power of the two small models, which is more than their watts.
# Nobody published a reply of theirs, so any number from the watts to it names
# the model, and the rated current decides nothing.
RATED_VA = {"anern_evo_2000": 2000, "anern_evo_3200": 3200}
# How far the rated output volts times amps may be from the rated watts.
_TOLERANCE = 0.04
# Fields of `QPIRI`, counted from 1 as the protocol does.
_OUTPUT_V, _OUTPUT_A, _WATTS, _BATTERY_V = 3, 5, 7, 8

_LIST = re.compile(r"[0-9]{3}( [0-9]{3})*")
_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)")


def is_charge_list(reply: str | None) -> bool:
    """Whether a `QMUCHGCR` reply is a whole list of currents: `002 010 020`."""
    return reply is not None and _LIST.fullmatch(reply) is not None


def is_another_by_charge_list(model_id: str | None, reply: str | None) -> bool:
    """Whether the currents that an inverter offers for charging from the grid
    show that it is not a `model_id`.

    An FGI-DU4200 can print the ratings of an EVO-4200. The one published list of
    a real EVO-4200 offers 2 A, and so does program 11 in its manual, so a list
    without 2 A is taken for another inverter. A missing or damaged one proves
    nothing.
    """
    return model_id == "anern_evo_4200" and is_charge_list(reply) and "002" not in reply.split(" ")


def evo_of(qpiri: str) -> str | None:
    """The model of a `QPIRI` reply, or None when it is no size we know."""
    return evo_of_fields(
        [float(t) if _NUMBER.fullmatch(t) else math.nan for t in qpiri.split()[:_BATTERY_V]]
    )


def evo_of_fields(fields: Sequence[float]) -> str | None:
    """The same for its numbers. One that can't be read is NaN."""
    if len(fields) < _BATTERY_V:
        return None
    printed, battery_v = fields[_WATTS - 1], fields[_BATTERY_V - 1]
    by_current = fields[_OUTPUT_V - 1] * fields[_OUTPUT_A - 1]
    for model, (volts, watts) in EVO_SIZES.items():
        if battery_v != volts:
            continue
        if model in RATED_VA:
            if watts <= printed <= RATED_VA[model]:
                return model
        elif model in _BY_WATTS:
            if printed == watts:
                return model
        # The inverter prints four digits: 0200 is 10200.
        elif printed in (watts, watts % 10000) and abs(by_current - watts) <= _TOLERANCE * watts:
            return model
    return None
