"""Every byte that the collectors get while the station only reads.

The larger Anern EVOs will get a Modbus read of their second solar input in the
poll (svitgrid D-3743). It must reach no other inverter, because one that does
not know it can stop answering the next command. These logs were recorded
before that read exists, so they do not change with it.

An Edecoa and a Daxtromn have no poll in this integration: only an ED board
reads them. The hub's other tapes of an Anenji are in
`test_eybond_at_anenji_unchanged.py`.
"""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.svitgrid.bundled_presets import list_bundled_presets, load_bundled_preset
from custom_components.svitgrid.eybond_at.harvest import run_eybond_harvest_loop
from custom_components.svitgrid.eybond_at.setup import EYBOND_PRESET_PROTOCOL

from .eybond_bench import SERIAL, AnenjiStick, run_bench
from .eybond_pi30_stick import PN, QPIRI_4200, QPIRI_6200, AnernStick

pytestmark = pytest.mark.usefixtures("socket_enabled")

QPIGS = (
    "213.0 50.0 229.7 50.0 0183 0068 001 462 54.10 000 094 0038 01.0 422.1 "
    "00.00 00000 00010110 00 00 00453 110"
)

# The first bytes to every new connection: they find an Anenji.
WHO_IS_THERE = "010300ab0001f5ea"
# Frame number, address, length, 0xff and the function, then the payload.
ANERN_BINARY = [
    (0.5, WHO_IS_THERE),
    (0.8, "000109940008ff04" + "515049beac0d"),  # QPI
    (1.1, "000209940008ff04" + "514d4ebb640d"),  # QMN
    (1.4, "00030994000aff04" + "5150494753b7a90d"),  # QPIGS
    (1.7, "000409940009ff04" + "514d4f4449c10d"),  # QMOD
    (22.0, "000500010002ff01"),  # is the stick still there
    (42.2, "000600010002ff01"),
    (61.9, "00070994000aff04" + "5150494753b7a90d"),
    (62.2, "000809940009ff04" + "514d4f4449c10d"),
    (82.5, "000900010002ff01"),
    (102.8, "000a00010002ff01"),
    (122.4, "000b0994000aff04" + "5150494753b7a90d"),
    (122.7, "000c09940009ff04" + "514d4f4449c10d"),
]
ANERN_AT = [
    (0.5, WHO_IS_THERE),
    (20.8, "000100010002ff01"),
    (23.9, "514d4ebb640d"),  # QMN
    (24.2, "515049beac0d"),  # QPI
    (24.5, b"AT+DTUPN?\r\n".hex()),
    (24.8, "5150494753b7a90d"),  # QPIGS
    (25.1, "514d4f4449c10d"),  # QMOD
    (45.5, b"AT+HTBT?\r\n".hex()),
    (65.8, b"AT+HTBT?\r\n".hex()),
    (85.3, "5150494753b7a90d"),
    (85.6, "514d4f4449c10d"),
    (106.0, b"AT+HTBT?\r\n".hex()),
    (126.2, b"AT+HTBT?\r\n".hex()),
]
# A refused QPIGS is asked once more, and QMOD is then left out.
ANERN_REFUSED = [
    (0.5, WHO_IS_THERE),
    (0.8, "000109940008ff04" + "515049beac0d"),
    (1.1, "000209940008ff04" + "514d4ebb640d"),
    (1.4, "00030994000aff04" + "5150494753b7a90d"),
    (1.7, "00040994000aff04" + "5150494753b7a90d"),
]
ANENJI = [
    (0.5, WHO_IS_THERE),
    (0.8, "010300b80001042f"),
    (1.1, "010300ba000c642a"),
    (1.4, "010302720008e5af"),
    (1.7, "0103012c0001443f"),
    (2.0, "010300ab0001f5ea"),
    (2.3, "010300b80001042f"),
    (2.6, "010300ba000c642a"),
    (2.9, "010302720008e5af"),
    (3.2, "0103012c0001443f"),
    (3.5, "010300c9001d55fd"),  # the reading
    (23.7, b"AT+HTBT?\r\n".hex()),
    (44.0, b"AT+HTBT?\r\n".hex()),
    (63.7, "010300c9001d55fd"),
    (84.0, b"AT+HTBT?\r\n".hex()),
    (104.2, b"AT+HTBT?\r\n".hex()),
    (123.9, "010300c9001d55fd"),
]


class Store:
    def __init__(self):
        self.readings = 0

    async def append(self, _payload, *, measured_fields):
        self.readings += 1


def log_of(stick, *, seconds=130, **route) -> tuple[list[tuple[float, str]], int]:
    """What the stick got from a harvest loop with 60 s between readings."""
    store = Store()

    async def run(bench):
        loop = run_eybond_harvest_loop(
            hass=SimpleNamespace(is_stopping=False),
            hub=bench.hub,
            store=store,
            cadence=SimpleNamespace(interval_s=60),
            inverter_id="inv",
            **route,
        )
        task = asyncio.ensure_future(loop)
        await asyncio.sleep(seconds)
        assert not task.done()

    bench = run_bench(
        [stick],
        run,
        expected_collectors=1,
        expected_pns=tuple(filter(None, [route.get("collector_pn")])),
        expected_serials=tuple(filter(None, [route.get("inverter_serial")])),
    )
    told = ("dials", "closed by the hub")
    return [(at, what) for at, what in bench.of(stick.name) if what not in told], store.readings


def anern(qpiri, **kw):
    stick = AnernStick(qpiri=qpiri, **kw)
    stick.replies["QPIGS"] = QPIGS
    return stick


@pytest.mark.parametrize("qpiri", [QPIRI_4200, QPIRI_6200], ids=["4200", "6200"])
@pytest.mark.parametrize(
    ("binary", "log", "readings"),
    [(True, ANERN_BINARY, 3), (False, ANERN_AT, 2)],
    ids=["binary", "at"],
)
def test_an_evo(qpiri, binary, log, readings):
    assert log_of(anern(qpiri, binary=binary), collector_pn=PN) == (log, readings)


@pytest.mark.parametrize("qpiri", [QPIRI_4200, QPIRI_6200], ids=["4200", "6200"])
def test_an_evo_that_refuses_its_values(qpiri):
    stick = anern(qpiri)
    stick.replies["QPIGS"] = "NAK"
    assert log_of(stick, seconds=4, collector_pn=PN) == (ANERN_REFUSED, 0)


def test_an_anenji():
    log, _readings = log_of(AnenjiStick(), inverter_serial=SERIAL)
    assert log == ANENJI


def test_no_other_brand_is_read_through_a_stick():
    presets = [load_bundled_preset(item["id"]) for item in list_bundled_presets()]
    on_a_stick = {p["brand"] for p in presets if p["protocolId"] == EYBOND_PRESET_PROTOCOL}
    assert on_a_stick == {"Anenji", "Anern"}
