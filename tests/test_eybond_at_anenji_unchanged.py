"""What an Anenji gets from the hub, byte for byte and second for second.

Recorded before the hub learned PI30 (svitgrid D-3743). A station with only
Anenji inverters must see no difference, so these tapes do not change.
"""

import asyncio
import json
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at.reader import EybondAtReader
from custom_components.svitgrid.eybond_at.session import TransactionFailed

from .eybond_bench import SERIAL, AnenjiStick, run_bench

pytestmark = pytest.mark.usefixtures("socket_enabled")

TAPES = json.loads((Path(__file__).parent / "fixtures/anenji_hub_tapes.json").read_text())
HARVEST = {"expected_collectors": 1, "expected_serials": (SERIAL,)}
TWO = {"expected_collectors": 2, "expected_serials": (SERIAL, "99432604107107")}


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


async def _ask(bench, who, call):
    """Notes when `call` ends, and how: that is what its caller sees."""
    try:
        bench.note(who, f"answered {await call}")
    except TransactionFailed as err:
        bench.note(who, f"{type(err).__name__}: {err}")


async def _ready(bench, serial=SERIAL):
    await bench.until(lambda: bench.hub.session_for(serial))
    return bench.hub.session_for(serial)


async def _polls_and_writes(bench):
    session = await _ready(bench)
    for _ in range(2):
        reading = await EybondAtReader(session).read()
        bench.note("caller", f"complete {reading.complete}, {len(reading.values)} values")
        await asyncio.sleep(10)
    await _ask(bench, "caller", session.write_register(331, 0x1234))
    await _ask(bench, "caller", session.read_registers(331, 1))


async def _answers_late_or_in_part(bench):
    stick, session = bench.sticks[0], await _ready(bench)
    # The caller leaves first, and the next request waits for the late answer.
    stick.delay = 2.0
    await _ask(bench, "leaves", session.read_registers(184, 1, timeout_s=1.0))
    await _ask(bench, "after a late answer", session.read_registers(171, 1))
    # Half an answer, and nothing more.
    stick.cut_to = 4
    await _ask(bench, "cut", session.read_registers(184, 1))
    stick.cut_to = None
    await _ask(bench, "after a cut answer", session.read_registers(171, 1))
    # No answer: the caller waits three times the slowest one.
    stick.silent = True
    await _ask(bench, "silence", session.read_registers(184, 1))
    await asyncio.sleep(40)


async def _is_relayed_to_its_vendor(bench):
    session = await _ready(bench)
    vendor = bench.clouds[0]
    vendor.asks(b"AT+HTBT?\r\n")
    vendor.asks(bytes.fromhex("010300ab0001f5ea"))
    await _ask(bench, "caller", session.read_registers(184, 1))
    await asyncio.sleep(5)


SECOND = "99432604107107"


async def _polls_both(bench):
    sessions = [await _ready(bench), await _ready(bench, SECOND)]
    for _ in range(3):
        await asyncio.gather(*[_ask(bench, s.serial, s.read_registers(186, 12)) for s in sessions])
        await asyncio.sleep(15)
    bench.sticks[1].connection.hang_up()
    await asyncio.sleep(60)


def _two(address):
    return lambda: [AnenjiStick(), AnenjiStick("second", address, serial=SECOND)]


def _slow_to_dial():
    stick = AnenjiStick(silent=True)
    stick.dial_after = 2.5
    return stick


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
    "harvest, silent and slow to dial": (_slow_to_dial, _for_90_s, HARVEST),
    "poll and write": (AnenjiStick, _polls_and_writes, HARVEST),
    "late and cut answers": (AnenjiStick, _answers_late_or_in_part, HARVEST),
    "vendor relay": (
        AnenjiStick,
        _is_relayed_to_its_vendor,
        {**HARVEST, "upstream_host": "vendor", "upstream_port": 1},
    ),
    "two": (_two("10.0.0.8"), _polls_both, TWO),
    "two behind one address": (_two("10.0.0.9"), _polls_both, TWO),
    "pairing": (AnenjiStick, _for_90_s, {}),
    "pairing, silent": (lambda: AnenjiStick(silent=True), _for_90_s, {}),
}


def record(name: str) -> list[list]:
    make, scenario, config = CASES[name]
    made = make()
    sticks = made if isinstance(made, list) else [made]
    return [list(entry) for entry in run_bench(sticks, scenario, **config).tape]


@pytest.mark.parametrize("name", CASES)
def test_an_anenji_sees_what_it_always_saw(name):
    assert record(name) == TAPES[name]
