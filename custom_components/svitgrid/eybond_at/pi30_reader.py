"""Readings of a PI30 inverter behind its Wi-Fi stick (svitgrid D-3743).

A reading has the fields that the phone and the ED board post for the same
frame, and all three are tested against `pi30_qpigs_vectors.json`. A field
that `QPIGS` does not carry stays absent, never 0: PI30 has no grid power.

Only for an inverter whose `QPI` answered PI30. PI16 has a `QPIGS` too, with
its fields in other places.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .session import Pi30Garbled, Pi30Refused

_LOGGER = logging.getLogger(__name__)

# The models read this way, with the rated voltage of their battery.
PI30_MODELS = {"anern_evo_4200": 24, "anern_evo_6200": 48}

QPIGS_MIN_FIELDS = 21

# Places in QPIGS.
_GRID_V, _GRID_HZ, _LOAD_W = 0, 1, 5
_BATTERY_V, _CHARGE_A, _SOC, _HEATSINK_C = 8, 9, 10, 11
_PV_A, _PV_V, _DISCHARGE_A, _STATUS = 12, 13, 15, 16
_PV_W, _STATUS_2 = 19, 20

_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)")

# Posted as zeros, as the phone does, and measured by nobody.
_NOT_MEASURED = frozenset({"pvPower1", "pvPower2"})


def _number(token: str) -> float | None:
    """The whole token must be a number: "5O.10" is a damaged frame, not 5 V."""
    return float(token) if _NUMBER.fullmatch(token) else None


def _bit(token: str, length: int, place: int) -> bool | None:
    if len(token) != length or set(token) - {"0", "1"}:
        return None
    return token[place] == "1"


def decode_qmod(payload: str) -> str | None:
    return payload if re.fullmatch(r"[A-Z]", payload) else None


def rated_battery_volts(qpiri: str) -> float | None:
    """24 or 48 in most cases. It tells an EVO-4200 from an EVO-6200."""
    fields = qpiri.split()
    volts = _number(fields[7]) if len(fields) >= 8 else None
    return volts if volts and volts > 0 else None


def decode_qpigs(payload: str, qmod: str | None = None) -> dict | None:
    """The posted fields of one frame. None for a frame that cannot be read."""
    tokens = [t for t in payload.split(" ") if t]
    if len(tokens) < QPIGS_MIN_FIELDS:
        return None
    places = (_GRID_V, _GRID_HZ, _LOAD_W, _BATTERY_V, _CHARGE_A, _SOC, _HEATSINK_C)
    v = {p: _number(tokens[p]) for p in (*places, _PV_A, _PV_V, _DISCHARGE_A, _PV_W)}
    if None in v.values():
        return None
    mode = decode_qmod(qmod) if qmod is not None else None
    # Charging is positive.
    current = v[_CHARGE_A] - v[_DISCHARGE_A]
    fields = {
        "pvPower": v[_PV_W],
        "pvPower1": 0.0,
        "pvPower2": 0.0,
        "batteryPower": v[_BATTERY_V] * current,
        "batteryVoltage": v[_BATTERY_V],
        "loadPower": v[_LOAD_W],
        "gridFrequency": v[_GRID_HZ],
        "pvChargePower": v[_PV_W],
    }
    optional = {
        # 0 % is "not known": an inverter with an empty battery is off.
        "batterySoc": v[_SOC] if 0 < v[_SOC] <= 100 else None,
        "pvVoltage1": v[_PV_V] if v[_PV_V] > 0 else None,
        "pvCurrent1": v[_PV_A] if v[_PV_A] > 0 else None,
        "batteryCurrent": current or None,
        "inverterTemperature": v[_HEATSINK_C] if v[_HEATSINK_C] > 0 else None,
        # 0 V means an outage, and only a mode beside it proves that.
        "gridVoltage": v[_GRID_V] if v[_GRID_V] > 0 or mode else None,
        # The bits count from the right.
        "pi30AcCharging": _bit(tokens[_STATUS], 8, 7),
        "pi30FloatCharging": _bit(tokens[_STATUS_2], 3, 0),
        "pi30Mode": mode,
    }
    return fields | {k: value for k, value in optional.items() if value is not None}


@dataclass(frozen=True)
class Pi30Reading:
    values: dict
    not_measured: frozenset[str] = _NOT_MEASURED


class Pi30StickReader:
    """One cycle over one connection of a stick."""

    def __init__(self, session) -> None:
        self._session = session

    async def read(self) -> Pi30Reading | None:
        """None when the inverter gave no `QPIGS` that can be read.

        A stick that stops answering raises `TransactionFailed`, and nothing
        is asked again.
        """
        for _attempt in range(2):
            try:
                payload = await self._session.pi30_command("QPIGS")
            except (Pi30Refused, Pi30Garbled) as err:
                _LOGGER.debug("no reading: %s", err)
                continue
            if decode_qpigs(payload) is not None:
                break
            _LOGGER.debug("a QPIGS that cannot be read")
        else:
            return None
        qmod = None
        try:
            qmod = await self._session.pi30_command("QMOD")
        except (Pi30Refused, Pi30Garbled) as err:
            _LOGGER.debug("no mode: %s", err)
        return Pi30Reading(decode_qpigs(payload, qmod))
