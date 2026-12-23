"""A mute device beside a stick that missed a call (svitgrid D-3743).

A mute device can be a silent Anern stick, so it holds the announce for up to
33 s, and it is back before the hold is over. What else is on the network must
still be called.
"""

import asyncio

import pytest

from .eybond_bench import BROADCAST, SERIAL, AnenjiStick, run_bench
from .eybond_pi30_stick import PN
from .test_eybond_at_pi30_pairing import (
    ANENJI,
    EVO_6200,
    OTHER_PN,
    OTHER_SERIAL,
    anern,
    search,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")

HOSTS = {
    "announce_target": ",".join(f"10.0.0.{i}" for i in range(3, 30)),
    "advertised_ip": "10.0.0.2",
}
BESIDE_AN_ANENJI = {"expected_collectors": 1, "expected_serials": (OTHER_SERIAL,)}
BESIDE_AN_ANERN = {"expected_collectors": 1, "expected_pns": (OTHER_PN,)}


class Mute(AnenjiStick):
    """Answers nothing. Back at once after each announce and each drop."""

    def __init__(self):
        super().__init__("mute", "10.0.0.6", silent=True)

    def dropped(self, connection):
        mine = self.connection is connection
        super().dropped(connection)
        if mine:
            asyncio.get_running_loop().call_later(0.5, lambda: self.connection or self.dial())


def deaf_to(calls, stick):
    """`stick` misses its first `calls` announces."""
    left, real = [calls], stick.announced

    def announced():
        if left[0]:
            left[0] -= 1
        else:
            real()

    stick.announced = announced
    return stick


KINDS = {
    "greets": lambda: anern(),
    "silent": lambda: anern(greets=False),
    "at": lambda: anern(binary=False),
}


class TestASearch:
    @pytest.mark.parametrize("missed", [1, 2])
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("network", [None, HOSTS], ids=["broadcast", "hosts"])
    def test_an_anern_on_a_new_station(self, kind, missed, network):
        sticks = [deaf_to(missed, KINDS[kind]()), Mute()]
        found, _, took = search(sticks, EVO_6200, network=network)
        assert [s.pn for s in found] == [PN]
        assert took <= 45.5

    @pytest.mark.parametrize("missed", [1, 2])
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("beside", ["anenji", "anern"])
    def test_an_anern_on_a_running_station(self, kind, missed, beside):
        if beside == "anenji":
            healthy = AnenjiStick("healthy", "10.0.0.5", serial=OTHER_SERIAL)
            running, exclude = BESIDE_AN_ANENJI, {OTHER_SERIAL}
        else:
            healthy = anern("healthy", "10.0.0.5", pn=OTHER_PN)
            running, exclude = BESIDE_AN_ANERN, {OTHER_PN}
        found, _, _, redials = self.added(
            healthy, KINDS[kind](), missed, EVO_6200, running, exclude
        )
        assert [s.pn for s in found] == [PN]
        assert redials <= 3

    @pytest.mark.parametrize("missed", [1, 2])
    @pytest.mark.parametrize("running", [None, BESIDE_AN_ANERN], ids=["new", "running"])
    def test_an_anenji(self, missed, running):
        """0.38.0 gave up after 12 s, and its hub called again after 18 s."""
        stick = AnenjiStick()
        if running:
            healthy = anern("healthy", "10.0.0.5", pn=OTHER_PN)
            found, _, took, _ = self.added(healthy, stick, missed, ANENJI, running, {OTHER_PN})
        else:
            found, _, took = search([deaf_to(missed, stick), Mute()], ANENJI)
        assert [c.serial for c in found] == [SERIAL]
        assert took <= 2 + 18 * missed

    def added(self, healthy, stick, missed, model, running, exclude):
        mute = Mute()
        mute.powerless = stick.powerless = True
        dials = []

        def before(_bench):
            mute.powerless = stick.powerless = False
            deaf_to(missed, stick)
            dials.append(healthy.dials)

        sticks = [healthy, stick, mute]
        result = search(sticks, model, running=running, exclude=exclude, before=before)
        return *result, healthy.dials - dials[0]


class TestARunningHub:
    BOTH = {"expected_collectors": 2, "expected_serials": (SERIAL,), "expected_pns": (OTHER_PN,)}

    @pytest.mark.parametrize("missed", [1, 2, 3])
    def test_an_anenji_is_back_as_early_as_on_0_38(self, missed):
        """Measured there: 19.9, 37.9 and 55.9 s."""

        async def run(bench):
            await bench.until(
                lambda: any(s.serial == SERIAL for s in bench.hub._sessions.values()),
                2 + 18 * missed,
            )

        run_bench([deaf_to(missed, AnenjiStick()), Mute()], run, **self.BOTH)

    @pytest.mark.parametrize("healthy_missing", [False, True])
    def test_a_call_during_a_hold_reaches_nobody_who_is_connected(self, healthy_missing):
        healthy = AnenjiStick(address="10.0.0.5")
        healthy.powerless = healthy_missing

        async def run(bench):
            await asyncio.sleep(300)
            announced = bench.of("announce")
            hosts = [(at, to) for at, to in announced if to != BROADCAST]
            assert hosts, "somebody was called"
            called = {to for _, to in hosts}
            assert "10.0.0.6" not in called
            assert "10.0.0.2" not in called, "nor we ourselves"
            assert ("10.0.0.5" in called) is healthy_missing
            passes = sorted({at for at, _ in hosts})
            gaps = [(a, b - a) for a, b in zip(passes, passes[1:], strict=False)]
            assert all(gap >= 13 for _, gap in gaps)
            # With somebody here, a stick that stays away is called rarely.
            assert healthy_missing or all(gap >= 55 for at, gap in gaps if at > 40)

        run_bench([healthy, Mute()], run, **self.BOTH)

    def test_a_station_with_an_anenji_alone_sends_what_it_always_sent(self):
        async def run(bench):
            await asyncio.sleep(120)
            assert {to for _, to in bench.of("announce")} == {BROADCAST}

        run_bench([Mute()], run, expected_collectors=1, expected_serials=(SERIAL,))

    def test_behind_a_router_it_stays_quiet(self):
        """The mute one may be any host, so no host can be called safely."""
        mute = Mute()
        mute.address = "172.17.0.1"

        async def run(bench):
            await asyncio.sleep(25)  # then it is closed, and nobody is cut
            assert len({at for at, _ in bench.of("announce")}) == 1

        run_bench([mute], run, **self.BOTH, **HOSTS)
