"""Finding a collector for a pairing form (svitgrid D-3743), on virtual time.

The search opens a hub of its own, or looks through the running one.
"""

import pytest

from custom_components.svitgrid.eybond_at import setup
from custom_components.svitgrid.eybond_at.hub import RefusedStick
from custom_components.svitgrid.eybond_at.setup import (
    EYBOND_PROTOCOL,
    build_manual_config,
    discover_collectors,
    hub_config_from,
    with_shared_listener,
)

from .eybond_bench import SERIAL, AnenjiStick, Bench, run_bench
from .eybond_pi30_stick import PN, Pi30Stick

pytestmark = pytest.mark.usefixtures("socket_enabled")

QPIRI = "230.0 27.0 230.0 50.0 27.0 {w} {w} {v} 46.0 44.0 56.4 54.0 2 30 060 0 1 1 1 01 0 0 54.0"
EVO_6200, EVO_4200 = "anern_evo_6200", "anern_evo_4200"
ANENJI = "anenji_anj_6200"
OTHER_SERIAL = "99000000000001"


def anern(name="anern", address="10.0.0.9", *, volts="48.0", **kw):
    stick = Pi30Stick(name, address, **kw)
    stick.replies["QPIRI"] = QPIRI.format(w=6200, v=volts)
    return stick


def search(sticks, model_id, *, running=None, exclude=(), before=None):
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
        found, _, took = search(sticks, ANENJI, running=ONE_ANENJI, exclude={SERIAL})
        assert [c.serial for c in found] == [OTHER_SERIAL]
        assert took == 0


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
