"""Readings of an Anern SPI behind its Wi-Fi stick (svitgrid D-3743).

The fields are the phone's (`spi_stick_reader.dart`), from the same frames:

* The unit reports no grid power and no load in watts. Both stay out.
* A battery without a BMS gives its voltage only. Its power is then marked as
  not measured, and `with_required_battery_power` adds the 0 that the API wants
  when the reading is sent.
* The unit's own count of today's solar energy stays out: nobody knows when that
  count starts again. The frequency stays out too: it may be the output's.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TypeVar

from .pi30_reader import Pi30Reading
from .spi import (
    SpiBattery,
    SpiProtocolError,
    SpiQuery,
    SpiSolar,
    SpiStatus,
    decode_q1,
    decode_rb,
    decode_rh,
    decode_solar,
)

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


def spi_fields(status: SpiStatus, battery: SpiBattery | None, solar: SpiSolar) -> dict:
    """The fields of one cycle."""
    fields: dict = {"pvPower": solar.watts}
    if solar.volts > 0:
        fields["pvVoltage1"] = solar.volts
    if battery is None or battery.watts is None:
        fields["batteryPowerMeasured"] = False
    else:
        fields |= {"batteryPower": battery.watts, "batteryCurrent": battery.amps}
    if battery is not None:
        fields["batterySoc"] = battery.soc
        if battery.cell_temperature is not None:
            fields["batteryTemperature"] = battery.cell_temperature
    return fields | {
        # The solar controller measures the whole pack too.
        "batteryVoltage": battery.volts if battery else solar.battery_volts,
        "inverterTemperature": status.temperature,
        "gridVoltage": status.input_volts,
        "mainsPresent": status.mains_present,
    }


class SpiStickReader:
    """One cycle over one connection of a stick."""

    def __init__(self, session) -> None:
        self._session = session

    async def read(self) -> Pi30Reading | None:
        """None when a reply can't be used. Without the battery's reply the unit
        would look like one whose BMS is gone.

        A stick that stops answering raises `TransactionFailed`, and nothing is
        asked again.
        """
        try:
            status = await self._ask(SpiQuery.Q1, decode_q1)
            trusted = await self._ask(SpiQuery.RH, decode_rh)
            battery = await self._ask(
                SpiQuery.RB, lambda body: decode_rb(body, current_trusted=trusted)
            )
            solar = await self._ask(SpiQuery.SOLAR, decode_solar)
        except SpiProtocolError:
            return None
        return Pi30Reading(spi_fields(status, battery, solar), frozenset())

    async def _ask(self, query: SpiQuery, decode: Callable[[bytes], _T]) -> _T:
        """A reply that can't be used is asked for once more."""
        for attempt in (1, 2):
            try:
                return decode(await self._session.spi_ask(query))
            except SpiProtocolError as err:
                _LOGGER.debug("%s, attempt %d: %s", query.name, attempt, err)
                if attempt == 2:
                    raise
        raise AssertionError
