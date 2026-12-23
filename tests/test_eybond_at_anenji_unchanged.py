"""What an Anenji gets from the hub, byte for byte and second for second.

Recorded before the hub learned PI30 (svitgrid D-3743). A station with only
Anenji inverters must see no difference, so these tapes do not change.
"""

import asyncio
import json
from pathlib import Path

import pytest

from .eybond_bench import SERIAL, AnenjiStick, run_bench

pytestmark = pytest.mark.usefixtures("socket_enabled")

TAPES = json.loads((Path(__file__).parent / "fixtures/anenji_hub_tapes.json").read_text())
HARVEST = {"expected_collectors": 1, "expected_serials": (SERIAL,)}


async def _for_90_s(_bench):
    await asyncio.sleep(90)


async def _loses_its_connection(bench):
    await asyncio.sleep(10)
    bench.sticks[0].connection.hang_up()
    await asyncio.sleep(40)


async def _says_an_unframeable_thing(bench):
    await bench.until(lambda: bench.sticks[0].connection)
    bench.sticks[0].connection.send(bytes.fromhex("000101020014ff01"))
    await asyncio.sleep(30)


def _silent_and_deaf():
    stick = AnenjiStick(silent=True)
    stick.redials = False
    return stick


CASES = {
    "harvest": (AnenjiStick, _for_90_s, HARVEST),
    "harvest, slow answers": (lambda: AnenjiStick(delay=5.0), _for_90_s, HARVEST),
    "harvest, silent": (lambda: AnenjiStick(silent=True), _for_90_s, HARVEST),
    "harvest, silent to the end of the wait": (_silent_and_deaf, _for_90_s, HARVEST),
    "harvest, lost and called back": (AnenjiStick, _loses_its_connection, HARVEST),
    "harvest, bytes of no known frame": (
        lambda: AnenjiStick(silent=True),
        _says_an_unframeable_thing,
        HARVEST,
    ),
    "pairing": (AnenjiStick, _for_90_s, {}),
    "pairing, silent": (lambda: AnenjiStick(silent=True), _for_90_s, {}),
}


def record(name: str) -> list[list]:
    stick, scenario, config = CASES[name]
    return [list(entry) for entry in run_bench([stick()], scenario, **config).tape]


@pytest.mark.parametrize("name", CASES)
def test_an_anenji_sees_what_it_always_saw(name):
    assert record(name) == TAPES[name]
