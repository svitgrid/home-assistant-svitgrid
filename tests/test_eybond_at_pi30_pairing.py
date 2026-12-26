"""Finding a collector for a pairing form (svitgrid D-3743), on virtual time.

The search opens a hub of its own, or looks through the running one.
"""

import asyncio

import pytest

from custom_components.svitgrid.eybond_at import setup
from custom_components.svitgrid.eybond_at.hub import RefusedStick
from custom_components.svitgrid.eybond_at.setup import (
    EYBOND_PROTOCOL,
    announce_targets,
    build_manual_config,
    discover_collectors,
    hub_config_from,
    with_shared_listener,
)

from .eybond_bench import BROADCAST, SERIAL, AnenjiStick, Bench, run_bench
from .eybond_pi30_stick import PN, Pi30Stick

pytestmark = pytest.mark.usefixtures("socket_enabled")

QPIRI = "230.0 27.0 230.0 50.0 27.0 {w} {w} {v} 46.0 44.0 56.4 54.0 2 30 060 0 1 1 1 01 0 0 54.0"
EVO_6200, EVO_4200 = "anern_evo_6200", "anern_evo_4200"
ANENJI = "anenji_anj_6200"
OTHER_SERIAL = "99000000000001"
OTHER_PN = "E50000200000000002"


def anern(name="anern", address="10.0.0.9", *, volts="48.0", **kw):
    stick = Pi30Stick(name, address, **kw)
    stick.replies["QPIRI"] = QPIRI.format(w=6200, v=volts)
    return stick


def search(sticks, model_id, *, running=None, exclude=(), before=None, network=None, seen=()):
    """`(found, misfits, seconds)` of one search.

    With `running` the search goes through that hub. Without it the search
    opens its own, which here is the bench's.
    """
    out = {}

    async def run(bench):
        await bench.until(lambda: bench.now >= 60 if running else True)
        if before:
            before(bench)
        misfits, started = [], bench.now
        found = await discover_collectors(
            None,
            running_hub=bench.hub if running else None,
            exclude=set(exclude),
            model_id=model_id,
            misfits_out=misfits,
            harvest_config=network and {"protocol": EYBOND_PROTOCOL, **network},
            seen=set(seen),
        )
        out.update(found=found, misfits=misfits, took=bench.now - started)

    if running:
        run_bench(sticks, run, **running)
        return out["found"], out["misfits"], out["took"]

    # The bench's own hub is stopped, and the search's hub takes its place.
    async def own(bench: Bench):
        await bench.hub.stop()
        real = setup.EybondAtHub

        def hub(config):
            bench.hub = real(
                config,
                ip_provider=bench.hub._ip_provider,
                clock=bench.hub._clock,
                on_diag=bench.hub._on_diag,
            )
            return bench.hub

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(setup, "EybondAtHub", hub)
            await run(bench)

    run_bench(sticks, own)
    return out["found"], out["misfits"], out["took"]


class TestTheFirstInverterOfAStation:
    def test_an_anern_is_listed_by_its_pn(self):
        found, _, took = search([anern()], EVO_6200)
        assert [(s.pn, s.battery_volts) for s in found] == [(PN, 48)]
        assert found[0].label == f"{PN} — 48 V — 10.0.0.9"
        assert took == pytest.approx(12, abs=0.3)

    @pytest.mark.parametrize("binary", [True, False], ids=["binary", "at"])
    def test_a_silent_one_is_waited_for(self, binary):
        found, _, took = search([anern(binary=binary, greets=False)], EVO_6200)
        assert [s.pn for s in found] == [PN]
        assert 20 < took < 40

    def test_a_slow_one_on_at_text_is_still_in_time(self):
        found, _, took = search([anern(binary=False, delay=2.5)], EVO_6200)
        assert [s.pn for s in found] == [PN]
        assert took < 45

    def test_an_anenji_takes_as_long_as_ever(self):
        found, _, took = search([AnenjiStick()], ANENJI)
        assert [c.serial for c in found] == [SERIAL]
        assert took == 12

    def test_an_anenji_does_not_wait_for_a_silent_stick_beside_it(self):
        found, _, took = search([AnenjiStick(address="10.0.0.8"), anern(greets=False)], ANENJI)
        assert [c.serial for c in found] == [SERIAL]
        assert took == 12

    @pytest.mark.parametrize("model", [ANENJI, EVO_6200])
    def test_an_empty_network_ends_as_early_as_ever(self, model):
        assert search([], model) == ([], [], 12)

    def test_the_wait_has_an_end(self):
        sticks = [AnenjiStick(silent=True)]
        found, misfits, took = search(sticks, ANENJI)
        assert found == [] and took == pytest.approx(45, abs=0.5)
        assert misfits[0].reason == "unknown"

    @pytest.mark.parametrize("model", [ANENJI, EVO_6200])
    def test_only_what_fits_is_listed(self, model):
        sticks = [AnenjiStick(address="10.0.0.8"), anern()]
        found, _, _ = search(sticks, model)
        assert len(found) == 1
        assert found[0].label.startswith(PN if model == EVO_6200 else SERIAL)


class TestWhatDoesNotFit:
    def misfit(self, stick, model):
        found, misfits, _ = search([stick], model)
        assert found == []
        return misfits[0].reason, misfits[0].stick, misfits[0].battery_volts

    def test_the_other_anern(self):
        assert self.misfit(anern(volts="24.0"), EVO_6200) == ("battery", PN, 24)
        assert self.misfit(anern(volts="48.0"), EVO_4200) == ("battery", PN, 48)

    def test_an_unread_rating_is_no_reason_to_hide_a_stick(self):
        stick = anern()
        del stick.replies["QPIRI"]
        found, _, _ = search([stick], EVO_4200)
        assert [s.pn for s in found] == [PN]

    def test_an_anenji_for_an_anern(self):
        assert self.misfit(AnenjiStick(), EVO_6200) == ("family", SERIAL, None)

    @pytest.mark.parametrize("greets", [True, False])
    def test_an_anern_for_an_anenji(self, greets):
        assert self.misfit(anern(greets=greets), ANENJI) == ("unknown", "10.0.0.9", None)

    def test_a_stick_that_does_not_tell_its_pn(self):
        assert self.misfit(anern(pn="", greets=False), EVO_6200) == ("no_pn", "10.0.0.9", None)

    def test_another_protocol(self):
        stick = anern()
        stick.replies["QPI"] = "PI16"
        assert self.misfit(stick, EVO_6200) == ("unknown", "10.0.0.9", None)


ONE_ANENJI = {"expected_collectors": 1, "expected_serials": (SERIAL,)}
ONE_ANERN = {"expected_collectors": 1, "expected_pns": (PN,)}
# Its own stick is away, so every other one is asked for its PN.
LOST = {"expected_collectors": 1, "expected_pns": ("E50000200000000009",)}


class TestARunningStation:
    @pytest.mark.parametrize("greets", [True, False], ids=["greets", "silent"])
    def test_an_anern_is_added_beside_an_anenji(self, greets):
        healthy, new = AnenjiStick(address="10.0.0.8"), anern(greets=greets)
        new.powerless = True
        found, _, took = search(
            [healthy, new],
            EVO_6200,
            running=ONE_ANENJI,
            exclude={SERIAL},
            before=lambda _bench: setattr(new, "powerless", False),
        )
        assert [s.pn for s in found] == [PN]
        assert took < 40 and healthy.dials <= 3

    def test_an_anenji_is_added_beside_an_anern(self):
        healthy, new = anern(greets=False), AnenjiStick(address="10.0.0.8")
        new.powerless = True
        found, _, took = search(
            [healthy, new],
            ANENJI,
            running=ONE_ANERN,
            exclude={PN},
            before=lambda _bench: setattr(new, "powerless", False),
        )
        assert [c.serial for c in found] == [SERIAL]
        assert took == 12

    def test_the_configured_ones_are_no_misfits(self):
        """They are here, and the owner knows them."""
        found, misfits, _ = search([AnenjiStick()], EVO_6200, running=ONE_ANENJI, exclude={SERIAL})
        assert (found, misfits) == ([], [])

    def test_nor_is_a_failed_try_of_one_that_is_back(self):
        """A redial that was cut is refused once, and the next one is fine."""

        def refuse(bench):
            bench.hub._refused.append(RefusedStick("10.0.0.9", bench.hub.now + 1))

        _, misfits, _ = search(
            [AnenjiStick()], EVO_6200, running=ONE_ANENJI, exclude={SERIAL}, before=refuse
        )
        assert misfits == []

    def test_one_that_is_here_already_is_shown_at_once(self):
        sticks = [AnenjiStick(), AnenjiStick("new", "10.0.0.8", serial=OTHER_SERIAL)]
        # An earlier search left it connected (svitgrid D-2914).
        config = ONE_ANENJI | {"expected_serials": (SERIAL, OTHER_SERIAL)}

        def dropped_from_the_setup(bench):
            bench.hub._config.expected_serials = (SERIAL,)

        found, _, took = search(
            sticks, ANENJI, running=config, exclude={SERIAL}, before=dropped_from_the_setup
        )
        assert [c.serial for c in found] == [OTHER_SERIAL]
        assert took == 0


def wakes(stick, after=5.0):
    """`before` of a search: `stick` hears no call until then."""
    stick.powerless = True

    def later(_bench):
        asyncio.get_running_loop().call_later(after, setattr, stick, "powerless", False)

    return later


class TestAStickThatIsNotTheOne:
    """It ends no call: the right one may not have heard the first."""

    @pytest.mark.parametrize("volts", ["48.0", "24.0"], ids=["picked already", "another model"])
    def test_before_the_first_inverter(self, volts):
        other, right = anern(volts=volts), anern("right", "10.0.0.8", pn=OTHER_PN)
        exclude = {PN} if volts == "48.0" else ()
        found, _, _ = search([other, right], EVO_6200, exclude=exclude, before=wakes(right))
        assert [s.pn for s in found] == [OTHER_PN]

    def test_on_a_running_station(self):
        other, right = anern(volts="24.0"), anern("right", "10.0.0.8", pn=OTHER_PN)
        healthy = AnenjiStick(address="10.0.0.7")
        other.powerless = True

        def before(bench):
            other.powerless = False
            wakes(right)(bench)

        right.powerless = True
        found, _, _ = search(
            [healthy, other, right], EVO_6200, running=ONE_ANENJI, exclude={SERIAL}, before=before
        )
        assert [s.pn for s in found] == [OTHER_PN]
        assert healthy.dials <= 4

    @pytest.mark.parametrize("running", [None, ONE_ANENJI, LOST], ids=["first", "running", "ready"])
    def test_a_search_for_another_than_the_listed_ones(self, running):
        listed, right = anern(), anern("right", "10.0.0.8", pn=OTHER_PN)
        sticks = [listed, right] + (
            [AnenjiStick(address="10.0.0.7")] if running is ONE_ANENJI else []
        )
        found, _, took = search(
            sticks, EVO_6200, running=running, exclude={SERIAL}, before=wakes(right), seen={PN}
        )
        assert [s.pn for s in found] == [PN, OTHER_PN]
        assert took >= 12


class TestTheRatingOfOneThatWasHereBefore:
    @pytest.mark.parametrize(("volts", "fits"), [("24.0", False), ("48.0", True)])
    def test_it_is_asked_before_it_is_offered(self, volts, fits):
        """It was identified while the station looked for its own."""
        stick = anern(volts=volts)
        found, misfits, _ = search([stick], EVO_6200, running=LOST)
        assert [(s.pn, s.battery_volts) for s in found] == ([(PN, 48)] if fits else [])
        assert [m.reason for m in misfits] == ([] if fits else ["battery"])


class TestWhereASearchLooks:
    STORED = ONE_ANENJI | {"announce_target": "10.0.0.8"}

    @pytest.mark.parametrize(
        "targets", [None, "10.0.0.8,255.255.255.255", "10.0.0.50,255.255.255.255"]
    )
    def test_everywhere_whatever_is_stored(self, targets):
        """The stored address is the one of the stick that is here."""
        healthy, new = AnenjiStick(address="10.0.0.8"), anern()
        network = {"announce_target": targets} if targets else {"advertised_ip": "10.0.0.2"}
        found, _, _ = search(
            [healthy, new], EVO_6200, running=self.STORED, exclude={SERIAL}, network=network
        )
        assert [s.pn for s in found] == [PN]

    def test_a_typed_address_is_called_without_the_healthy_one(self):
        healthy, new = AnenjiStick(address="10.0.0.8"), anern()
        dials = []
        found, _, _ = search(
            [healthy, new],
            EVO_6200,
            running=self.STORED,
            exclude={SERIAL},
            network={"announce_target": "10.0.0.8,10.0.0.9,255.255.255.255"},
            before=lambda _bench: dials.append(healthy.dials),
        )
        assert [s.pn for s in found] == [PN]
        assert healthy.dials == dials[0]

    def test_a_router_address_is_not_shown(self):
        """The hub knows the network, though this form was not told it."""
        stick = anern(address="192.168.65.1")
        stick.lan = "10.0.0.9"
        running = ONE_ANENJI | {"announce_target": "10.0.0.9", "advertised_ip": "10.0.0.2"}
        found, _, _ = search([stick], EVO_6200, running=running)
        assert found[0].label == f"{PN} — 48 V"


class TestTheTargets:
    """What a pairing stores: the typed address, and everywhere else."""

    def test_with_host_networking_it_is_the_broadcast(self):
        wide = announce_targets(None, "10.0.0.9", advertised_ip="10.0.0.2", container=False)
        assert wide == f"10.0.0.9,{BROADCAST}"
        assert announce_targets(None, advertised_ip=None, container=False) == BROADCAST
        assert announce_targets(wide, "10.0.0.9", advertised_ip=None, container=False) == wide

    def test_in_a_container_it_is_every_host(self):
        wide = announce_targets("10.0.1.9", advertised_ip="10.0.0.2", container=True).split(",")
        assert wide[0] == "10.0.1.9" and len(wide) == 254 and BROADCAST not in wide

    def test_both_sticks_are_called_after_a_restart(self):
        """The first was found by broadcast, the second at a typed address."""
        sticks = [AnenjiStick("a", "10.0.0.7"), AnenjiStick("b", serial=OTHER_SERIAL)]
        target = announce_targets("10.0.0.9", advertised_ip="10.0.0.2", container=False)
        both = {"expected_collectors": 2, "expected_serials": (SERIAL, OTHER_SERIAL)}

        async def run(bench):
            await bench.until(lambda: all(bench.hub.session_for(s) for s in both_serials), 30)
            before = [s.dials for s in sticks]
            await asyncio.sleep(1800)
            assert [s.dials for s in sticks] == before

        both_serials = both["expected_serials"]
        run_bench(sticks, run, announce_target=target, **both)

    @pytest.mark.parametrize("make", [AnenjiStick, anern])
    def test_a_stick_with_a_new_address_is_found(self, make):
        stick = make()
        target = announce_targets("10.0.0.9", advertised_ip="10.0.0.2", container=False)
        known = ONE_ANENJI if make is AnenjiStick else ONE_ANERN

        async def run(bench):
            here = lambda: any(s.route_id for s in bench.hub.sessions)  # noqa: E731
            await bench.until(here, 60)
            stick.connection.hang_up()
            stick.address = stick.lan = "10.0.0.77"
            await bench.until(lambda: not here(), 60)
            await bench.until(here, 3600)

        run_bench([stick], run, announce_target=target, **known)


class TestTheStoredConfig:
    def test_the_pn_reaches_the_hub(self):
        config = build_manual_config({"model_id": EVO_6200, "collector_pn": f" {PN} "})
        assert config["collector_pn"] == PN and "inverter_serial" not in config
        hub = hub_config_from([config, build_manual_config({"inverter_serial": SERIAL})])
        assert (hub.expected_pns, hub.expected_serials) == ((PN,), (SERIAL,))

    def test_a_second_inverter_takes_the_listener_of_the_first(self):
        first = build_manual_config({"inverter_serial": SERIAL, "port": 8900}) | {
            "cloud_proxy_host": "example.test",
            "cloud_proxy_port": 1,
        }
        second = build_manual_config({"collector_pn": PN, "advertised_ip": "10.0.0.2"})
        with pytest.raises(setup.EybondConfigError):
            hub_config_from([first, second])
        second = with_shared_listener(second, [first])
        assert second["collector_pn"] == PN and "advertised_ip" not in second
        assert hub_config_from([first, second]).listen_port == 8900

    def test_the_first_inverter_keeps_its_own_listener(self):
        config = {"protocol": EYBOND_PROTOCOL, "advertised_ip": "10.0.0.2"}
        assert with_shared_listener(config, []) == config
