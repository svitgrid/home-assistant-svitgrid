"""Two different dead ends must not render the same screen.

"I cannot work out your address" and "I swept your network and nothing
answered" need opposite actions from the user, and both showed the same
Network settings form with the same Docker-networking advice. On 2026-08-21
that cost a debugging round: the collector had simply dropped off WiFi, and
the form said to go and fix container networking that was already correct.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from custom_components.svitgrid.eybond_at.setup import network_screen

CONTAINER_IP = "172.17.0.2"
_BASE = pathlib.Path(__file__).parent.parent / "custom_components/svitgrid"


def render(step_id: str, values: dict, path="translations/en.json", section="config") -> str:
    data = json.loads((_BASE / path).read_text(encoding="utf-8"))
    return data[section]["step"][step_id]["description"].format(**values)


def screen(*args, **kwargs) -> str:
    return render(*network_screen(*args, **kwargs))


@pytest.mark.parametrize("path", ["strings.json", "translations/en.json", "translations/uk.json"])
@pytest.mark.parametrize("section", ["config", "options"])
@pytest.mark.parametrize(
    ("step", "kwargs"),
    [
        ("eybond_network", {}),
        ("eybond_network_unheard", {"failed": True}),
        ("eybond_network_silent", {"failed": True, "announced_from": "192.168.1.34"}),
        ("eybond_network_localhost", {"refused_host": "localhost:8123"}),
        ("eybond_network_container", {"local_ip": CONTAINER_IP}),
    ],
)
def test_every_text_exists_and_has_its_values(path, section, step, kwargs):
    kwargs = {"local_ip": "192.168.1.34", **kwargs}
    found, values = network_screen(kwargs.pop("local_ip"), **kwargs)
    assert found == step
    assert "{" not in render(found, values, path, section)


class TestNothingAnsweredAfterASuccessfulSweep:
    TEXT = screen(CONTAINER_IP, failed=True, announced_from="192.168.1.34")

    def test_says_what_was_announced_and_where(self):
        assert "192.168.1.34" in self.TEXT
        assert "192.168.1.0/24" in self.TEXT

    def test_points_at_the_inverter_not_the_network(self):
        # The addresses are known and working. The remaining causes are the
        # device: unpowered, off WiFi, or on another subnet.
        assert "powered" in self.TEXT

    def test_does_NOT_repeat_the_docker_advice(self):
        # local_ip is still a container address here -- it always is in a
        # bridge container -- and that problem has already been solved.
        assert "--network=host" not in self.TEXT
        assert "-p 8899:8899" not in self.TEXT
        assert CONTAINER_IP not in self.TEXT

    def test_does_NOT_ask_for_addresses_it_already_has(self):
        assert "fill in the addresses below" not in self.TEXT


class TestAContainer:
    """Addresses alone do not make this work: the port has to be published."""

    @pytest.mark.parametrize("failed", [True, False])
    def test_gets_the_remedy(self, failed):
        text = screen(CONTAINER_IP, failed=failed)
        assert CONTAINER_IP in text
        assert "--network=host" in text
        # On Mac and Windows host networking reaches the VM, not the LAN.
        assert "-p 8899:8899" in text


class TestNothingAnsweredWithNoDerivedAddress:
    """Detecting the cause does not generalise; react to the outcome."""

    # 10.0.2.15 is VirtualBox NAT, and nothing detects it.
    @pytest.mark.parametrize("ip", ["192.168.1.34", "10.0.2.15", "192.168.56.10"])
    def test_names_the_usual_causes(self, ip):
        text = screen(ip, failed=True)
        assert ip in text and "8899" in text
        for cause in ("powered on", "already using port", "broadcast", "bridged adapter"):
            assert cause in text


class TestBrowsedViaLocalhost:
    def test_names_the_actual_fix(self):
        text = screen(CONTAINER_IP, refused_host="localhost:8123")
        assert "localhost:8123" in text and "network address" in text

    def test_is_not_shown_for_a_usable_host(self):
        for host in (None, "192.168.1.34:8123"):
            step, _ = network_screen(CONTAINER_IP, refused_host=host)
            assert step == "eybond_network_container"


class TestTheFormShowsTheRightDeadEnd:
    """Flow level: the screen must match the cause."""

    async def test_a_failed_sweep_says_so_instead_of_asking_again(self, hass):
        from unittest.mock import AsyncMock, MagicMock, patch

        from custom_components.svitgrid.config_flow import SvitgridConfigFlow

        flow = SvitgridConfigFlow()
        flow.hass = hass
        request = MagicMock()
        request.headers = {"Host": "192.168.1.34:8123"}

        with (
            patch(
                "custom_components.svitgrid.config_flow.default_local_ip",
                new=MagicMock(return_value="172.17.0.2"),
            ),
            patch("custom_components.svitgrid.config_flow.current_request") as ctx,
            patch(
                "custom_components.svitgrid.config_flow.discover_collectors",
                new=AsyncMock(return_value=[]),
            ),
        ):
            ctx.get.return_value = request
            result = await flow.async_step_eybond_collector()

        assert result["step_id"] == "eybond_network_silent"
        advice = render(result["step_id"], result["description_placeholders"])
        # It announced from a real address; say that, and point at the device.
        assert "192.168.1.34" in advice
        assert "powered" in advice.lower()
        # And do NOT re-explain container networking that is already working.
        assert "--network=host" not in advice

    async def test_a_localhost_browser_is_told_which_url_to_open(self, hass):
        from unittest.mock import MagicMock, patch

        from custom_components.svitgrid.config_flow import SvitgridConfigFlow

        flow = SvitgridConfigFlow()
        flow.hass = hass
        request = MagicMock()
        request.headers = {"Host": "localhost:8123"}

        with (
            patch(
                "custom_components.svitgrid.config_flow.default_local_ip",
                new=MagicMock(return_value="172.17.0.2"),
            ),
            patch("custom_components.svitgrid.config_flow.current_request") as ctx,
        ):
            ctx.get.return_value = request
            result = await flow.async_step_eybond_collector()

        assert result["step_id"] == "eybond_network_localhost"
        advice = render(result["step_id"], result["description_placeholders"])
        assert "localhost" in advice
        assert "network address" in advice
