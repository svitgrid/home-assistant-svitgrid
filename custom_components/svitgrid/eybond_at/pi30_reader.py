"""Readings of a PI30 inverter behind its Wi-Fi stick (svitgrid D-3743).

A reading has the fields that the phone and the ED board post for the same
frame, and all three are tested against `pi30_qpigs_vectors.json`. A field
that `QPIGS` does not carry stays absent, never 0: PI30 has no grid power.

Only for an inverter whose `QPI` answered PI30. PI16 has a `QPIGS` too, with
its fields in other places.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from . import anern_input_2
from .anern_input_2 import SolarInput2
from .pi30_identity import EVO_SIZES
from .pi30_line import CollectorFraming
from .read_now import WritesUnderWay
from .session import Pi30Garbled, Pi30NotSent, Pi30Refused, TransactionFailed

_LOGGER = logging.getLogger(__name__)

# The models read this way, with the rated voltage of their battery. What an
# owner can choose is another matter: that needs a preset.
PI30_MODELS = {model: volts for model, (volts, _watts) in EVO_SIZES.items()}

QPIGS_MIN_FIELDS = 21

# Places in QPIGS.
_GRID_V, _GRID_HZ, _LOAD_W = 0, 1, 5
_BATTERY_V, _CHARGE_A, _SOC, _HEATSINK_C = 8, 9, 10, 11
_PV_A, _PV_V, _DISCHARGE_A, _STATUS = 12, 13, 15, 16
_PV_W, _STATUS_2 = 19, 20

_NUMBER = re.compile(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)")

# Posted as zeros, as the phone does, and measured by nobody.
_NOT_MEASURED = frozenset({"pvPower1", "pvPower2"})

# The longest waits for solar input 2: for the line, and for the reply. A
# settings write that starts meanwhile waits for both.
_INPUT_2_TURN_S = 2.0
_INPUT_2_REPLY_S = 8.0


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
    """12, 24 or 48 in most cases."""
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


def with_input_2(
    fields: dict, value: anern_input_2.Value | None, missing: str | None
) -> Pi30Reading:
    """The reading of an inverter with two inputs. None: nobody read input 2,
    and `missing` says why when that is known.

    `pvPower2` then stays out. A posted 0 would count as a measured string, and
    the check for a dead string would report it.
    """
    fields = fields | {"pvPower1": fields["pvPower"]}
    if value is None:
        del fields["pvPower2"]
        if missing is not None:
            fields[anern_input_2.MISSING_FIELD] = missing
    else:
        fields["pvPower"] += value.watts
        fields["pvChargePower"] += value.watts
        fields["pvPower2"] = value.watts
        if value.volts > 0:
            fields["pvVoltage2"] = value.volts
    return Pi30Reading(fields, frozenset())


class Pi30StickReader:
    """One cycle over one connection of a stick.

    `input_2` is there for a model with two solar inputs. `writes` gives what
    shows the writes to the inverter, when something can write to it.
    """

    def __init__(
        self,
        session,
        input_2: SolarInput2 | None = None,
        writes: Callable[[], WritesUnderWay | None] = lambda: None,
    ) -> None:
        self._session = session
        self._input_2 = input_2
        self._writes = writes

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
        fields = decode_qpigs(payload, qmod)
        if self._input_2 is None:
            return Pi30Reading(fields)
        now = asyncio.get_running_loop().time
        if self._input_2.is_due(now()):
            await self._ask_input_2(self._input_2, now)
        at = now()
        return with_input_2(fields, self._input_2.value_at(at), self._input_2.missing_at(at))

    async def _ask_input_2(self, unit: SolarInput2, now: Callable[[], float]) -> None:
        """Once per poll, after `QMOD`. It never costs the reading.

        A setter must not follow Modbus: the inverter can refuse it. So this
        stays out of a write, and a write waits for it and then begins with
        queries. A question that never left counts as no lost answer.
        """
        if self._session.framing is not CollectorFraming.BINARY:
            unit.not_asked()
        else:
            writes = self._writes() or WritesUnderWay()
            with writes.held_off() as free:
                if not free:
                    return
                reply_s = min(self._session.answer_timeout_ms / 1000, _INPUT_2_REPLY_S)
                try:
                    reply = await self._session.forward_rtu(
                        anern_input_2.REQUEST, reply_s, turn_s=_INPUT_2_TURN_S
                    )
                except Pi30NotSent as err:
                    _LOGGER.debug("solar input 2 not asked: %s", err)
                    return
                except TransactionFailed as err:
                    _LOGGER.debug("no solar input 2: %s", err)
                    reply = None
            unit.note(reply, now())
        if news := unit.news():
            _LOGGER.info("stick %s: solar input 2: %s", self._session.collector_pn, news)
