"""Who may stay on the hub, for a stick with a PI30 inverter.

The rules are of svitgrid D-2914 and D-4229: who is not paired is closed, a
pairing form keeps them for a while, nobody takes a working stick over, and a
missing one is called slowly. Such a stick is known by its PN, which it may tell
in its greeting, after 26 s of silence, or as AT text (svitgrid D-3743).
"""

import asyncio

import pytest

from custom_components.svitgrid.eybond_at.hub import PAIRING_WINDOW_S
from custom_components.svitgrid.eybond_at.setup import discover_collectors

from .eybond_bench import SERIAL, AnenjiStick, run_bench
from .eybond_pi30_stick import PN
from .test_eybond_at_pi30_hub import BOTH, OURS, found
from .test_eybond_at_pi30_pairing import EVO_6200, OTHER_PN, anern, search

pytestmark = [
    pytest.mark.usefixtures("socket_enabled"),
    pytest.mark.parametrize(
        "kind",
        [{}, {"greets": False}, {"binary": False}],
        ids=["greets", "silent", "at"],
    ),
]

ONE_ANENJI = {"expected_collectors": 1, "expected_serials": (SERIAL,)}


def closed(bench):
    return [c for c in bench.closings if "not one of our inverters" in c]


async def look(bench, *exclude):
    sticks = await discover_collectors(
        None, running_hub=bench.hub, exclude=set(exclude), model_id=EVO_6200
    )
    return [s.pn for s in sticks]


class TestWhoIsNotPaired:
    def test_a_neighbours_is_closed_and_ours_is_still_found(self, kind):
        """Ours starts later, so the neighbour's is asked again and again."""
        neighbour, ours = anern("neighbour", "10.0.0.8", pn=OTHER_PN, **kind), anern(**kind)
        ours.powerless = True

        async def run(bench):
            await bench.until(lambda: closed(bench))
            assert bench.hub.session_for_pn(OTHER_PN) is None
            ours.powerless = False
            since = bench.now
            assert await bench.until(found(bench)) - since < 120
            await asyncio.sleep(300)
            assert found(bench)() and bench.hub.session_for_pn(OTHER_PN) is None

        run_bench([neighbour, ours], run, **OURS)

    def test_ours_is_never_closed_after_a_restart(self, kind):
        stick = anern(**kind)

        async def run(bench):
            await bench.until(found(bench))
            await bench.hub.stop()
            bench.hub = bench.another_hub()
            await bench.hub.start()
            await bench.until(found(bench))
            session = bench.hub.session_for_pn(PN)
            await asyncio.sleep(2 * PAIRING_WINDOW_S)
            assert bench.hub.session_for_pn(PN) is session
            assert closed(bench) == []

        run_bench([stick], run, **OURS)

    def test_one_that_is_only_waited_for_is_let_in(self, kind):
        """It is not called any more, and has a value to take back."""
        stick = anern(**kind)
        stick.powerless = True

        async def run(bench):
            bench.hub.limit_calls(PN, 5)
            await asyncio.sleep(60)
            stick.powerless = False
            stick.dial()
            await bench.until(found(bench))
            await asyncio.sleep(60)
            assert found(bench)() and closed(bench) == []

        run_bench([stick], run, **OURS)


class TestFind:
    def test_the_first_inverter_of_a_station(self, kind):
        sticks, _, _ = search([anern(**kind)], EVO_6200)
        assert [s.pn for s in sticks] == [PN]

    @pytest.mark.parametrize("station", ["anenji", "anern"])
    def test_it_stays_while_the_owner_picks(self, kind, station):
        """Also a stick change: the old stick is gone, and the new one is found."""
        new = anern("new", "10.0.0.8", pn=OTHER_PN, **kind)
        old = AnenjiStick() if station == "anenji" else anern()

        async def run(bench):
            await asyncio.sleep(30)
            if station == "anern":
                old.lose_power()
                old.connection.hang_up()
            new.powerless = False
            exclude = (SERIAL,) if station == "anenji" else ()
            assert await look(bench, *exclude) == [OTHER_PN]
            listed_at, session = bench.now, bench.hub.session_for_pn(OTHER_PN)
            await asyncio.sleep(PAIRING_WINDOW_S - 60)
            assert closed(bench) == []
            if station == "anenji":  # a missing one is still called, and all redial
                assert bench.hub.session_for_pn(OTHER_PN) is session
            await bench.until(lambda: closed(bench), 90)
            assert bench.now - listed_at <= PAIRING_WINDOW_S + 40
            assert bench.hub.session_for_pn(OTHER_PN) is None

        new.powerless = True
        run_bench([old, new], run, **(ONE_ANENJI if station == "anenji" else OURS))

    def test_a_second_search_keeps_it_longer(self, kind):
        new = anern("new", "10.0.0.8", pn=OTHER_PN, **kind)

        async def run(bench):
            await asyncio.sleep(30)
            assert await look(bench, SERIAL) == [OTHER_PN]
            await asyncio.sleep(PAIRING_WINDOW_S - 60)
            assert await look(bench, SERIAL) == [OTHER_PN]
            await asyncio.sleep(120)
            assert bench.hub.session_for_pn(OTHER_PN) is not None

        run_bench([AnenjiStick(), new], run, **ONE_ANENJI)


class TestTakeover:
    def test_another_host_does_not_get_a_stick_that_answers(self, kind):
        """The number that goes to the cloud (D-4281) and every write stay with
        the first one. Only a form asks a stranger for its PN while ours is here."""
        ours, claims = anern(**kind), anern("claims", "10.0.0.66", **kind)
        claims.powerless = True

        async def run(bench):
            await bench.until(found(bench))
            session = bench.hub.session_for_pn(PN)
            claims.powerless, ours.redials = False, False
            with bench.hub.search(pi30=True):
                await bench.until(
                    lambda: any("another collector serves" in c for c in bench.closings), 60
                )
            assert bench.hub.session_for_pn(PN) is session and session.connected
            assert await session.pi30_command("QPI") == "PI30"
            assert ours.dials == 1

        run_bench([ours, claims], run, **OURS)

    def test_the_stick_is_asked_in_its_own_framing(self, kind):
        async def run(bench):
            await bench.until(found(bench))
            assert await bench.hub.session_for_pn(PN).still_there(3)
            sent = [what for _, what in bench.of("anern")][-1]
            assert (b"AT+" in bytes.fromhex(sent)) is (kind.get("binary") is False)

        run_bench([anern(**kind)], run, **OURS)

    @pytest.mark.parametrize("after", [0.0, 1.0, 4.0])
    def test_a_poll_that_waits_for_a_silent_inverter_is_no_dead_stick(self, kind, after):
        stick = anern(**kind)

        async def run(bench):
            await bench.until(found(bench))
            session = bench.hub.session_for_pn(PN)
            stick.replies["QPIGS"] = None
            poll = asyncio.ensure_future(session.pi30_command("QPIGS"))
            await asyncio.sleep(after)
            there = await session.still_there(3)
            await asyncio.gather(poll, return_exceptions=True)
            # On AT text the silence itself ends the connection.
            assert there is session.connected is (kind.get("binary") is not False)

        run_bench([stick], run, **OURS)

    def test_a_stick_with_a_new_address_is_served_again(self, kind):
        """The router gave it another one. The number is the same."""
        stick = anern(**kind)

        async def run(bench):
            await bench.until(found(bench))
            old = bench.hub.session_for_pn(PN)
            stick.lose_power()
            await asyncio.sleep(20)
            stick.return_from_power_loss("10.0.0.77")
            since = bench.now
            await bench.until(lambda: bench.hub.session_for_pn(PN) not in (None, old), 150)
            # The old connection has to be given up first: a minute of silence.
            assert bench.now - since < 130
            session = bench.hub.session_for_pn(PN)
            assert (session.address, session.collector_pn) == ("10.0.0.77", PN)
            assert await session.pi30_command("QPI") == "PI30"
            await asyncio.sleep(120)
            assert bench.hub.session_for_pn(PN) is session

        run_bench([stick], run, **OURS)


class TestTheSlowCall:
    def test_it_finds_one_that_was_off_for_long(self, kind):
        anenji, stick = AnenjiStick(address="10.0.0.8"), anern(**kind)
        stick.powerless = True

        async def run(bench):
            await asyncio.sleep(600)
            before, since = anenji.dials, bench.now
            stick.powerless = False
            # A call a minute, and 26 s until a silent one is asked.
            assert await bench.until(found(bench)) - since < 100
            assert anenji.dials - before <= 2
            await bench.until(lambda: bench.hub.session_for(SERIAL) is not None, 10)

        run_bench([anenji, stick], run, **BOTH)
