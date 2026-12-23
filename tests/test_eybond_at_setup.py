import pathlib

"""Turning a harvest_config into a running link, and reading the vendor endpoint."""

import asyncio
import contextlib
from dataclasses import dataclass, field

import pytest

from custom_components.svitgrid.eybond_at.hub import (
    ANNOUNCE_UDP_PORT,
    DEFAULT_LISTEN_PORT,
)
from custom_components.svitgrid.eybond_at.identity import DeviceIdentity
from custom_components.svitgrid.eybond_at.register_map import OutputMode
from custom_components.svitgrid.eybond_at.session import TransactionFailed
from custom_components.svitgrid.eybond_at.setup import (
    EYBOND_PROTOCOL,
    EybondConfigError,
    build_manual_config,
    discover_collectors,
    discover_upstream,
    hub_config_from,
    is_eybond_harvest,
    link_config_from,
    looks_like_container_address,
    network_advice,
    no_collectors_advice,
    snapshot_collectors,
    start_eybond_hub,
)


class TestDetection:
    def test_recognises_an_eybond_harvest_config(self):
        assert is_eybond_harvest({"protocol": EYBOND_PROTOCOL}) is True

    def test_ignores_the_solarman_and_modbus_paths(self):
        # Those go to harvest/transport.py, driven by a cloud RegisterSpec.
        assert is_eybond_harvest({"protocol": "solarman_v5"}) is False
        assert is_eybond_harvest({"protocol": "modbus_tcp"}) is False

    def test_ignores_an_absent_config(self):
        assert is_eybond_harvest(None) is False
        assert is_eybond_harvest({}) is False


class TestLinkConfig:
    def test_defaults_are_the_protocol_constants(self):
        config = link_config_from({"protocol": EYBOND_PROTOCOL})
        assert config.listen_port == DEFAULT_LISTEN_PORT
        assert config.announce_port == ANNOUNCE_UDP_PORT
        assert config.slave_id == 1

    def test_defaults_to_local_only_with_no_vendor_proxy(self):
        """Local-only by default, and that is a deliberate trade-off.

        Proxying keeps the customer's SmartESS app alive, but it needs the
        vendor host, which varies per collector and must not be hardcoded.
        `discover_upstream` reads it from the device instead.
        """
        config = link_config_from({"protocol": EYBOND_PROTOCOL})
        assert config.upstream_host is None
        assert config.upstream_port is None

    def test_carries_an_explicit_vendor_proxy(self):
        config = link_config_from(
            {
                "protocol": EYBOND_PROTOCOL,
                "cloud_proxy_host": "dtu_ess.eybond.com",
                "cloud_proxy_port": 18899,
            }
        )
        assert config.upstream_host == "dtu_ess.eybond.com"
        assert config.upstream_port == 18899

    def test_overrides_the_listen_port(self):
        config = link_config_from({"protocol": EYBOND_PROTOCOL, "listen_port": 9899})
        assert config.listen_port == 9899

    def test_rejects_a_proxy_host_with_no_port(self):
        # Half a proxy config silently disables the relay, and the symptom is
        # a dark SmartESS app with nothing in the log.
        with pytest.raises(EybondConfigError):
            link_config_from(
                {"protocol": EYBOND_PROTOCOL, "cloud_proxy_host": "dtu_ess.eybond.com"}
            )

    def test_rejects_a_port_outside_the_valid_range(self):
        for port in (-1, 65536):
            with pytest.raises(EybondConfigError):
                link_config_from({"protocol": EYBOND_PROTOCOL, "listen_port": port})

    def test_allows_an_ephemeral_listen_port(self):
        # 0 means "let the OS choose". The announce advertises the port that
        # was actually bound, so this works end to end.
        assert link_config_from({"protocol": EYBOND_PROTOCOL, "listen_port": 0}).listen_port == 0

    def test_still_rejects_an_ephemeral_port_for_a_port_we_dial(self):
        # 0 is meaningful for a port we BIND and meaningless for one we CONNECT
        # to. Accepting it there would produce a relay that silently never works.
        with pytest.raises(EybondConfigError):
            link_config_from(
                {
                    "protocol": EYBOND_PROTOCOL,
                    "cloud_proxy_host": "dtu_ess.eybond.com",
                    "cloud_proxy_port": 0,
                }
            )

    def test_rejects_a_slave_id_outside_modbus_range(self):
        with pytest.raises(EybondConfigError):
            link_config_from({"protocol": EYBOND_PROTOCOL, "slave_id": 256})


class FakeLink:
    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.queries: list[str] = []

    async def at_query(self, command: str, timeout_s: float = 3.0) -> str:
        self.queries.append(command)
        if self.error is not None:
            raise self.error
        return self.reply


class TestDiscoverUpstream:
    async def test_reads_the_vendor_endpoint_from_the_collector(self):
        """The collector knows its own cloud, so we never hardcode one.

        Captured 2026-08-20: `AT+CLDSRVHOST1:dtu_ess.eybond.com,18899,TCP`.
        """
        link = FakeLink(reply="dtu_ess.eybond.com,18899,TCP")
        assert await discover_upstream(link) == ("dtu_ess.eybond.com", 18899)
        assert link.queries == ["CLDSRVHOST1"]

    async def test_returns_none_for_the_empty_secondary_slot(self):
        # Captured: `AT+CLDSRVHOST2:,28899,TCP` -- a port with no host.
        assert await discover_upstream(FakeLink(reply=",28899,TCP")) is None

    async def test_returns_none_when_the_collector_refuses(self):
        assert await discover_upstream(FakeLink(reply="R001")) is None

    async def test_returns_none_on_a_transport_failure(self):
        # Discovery is best-effort: failing it must not stop the harvest.
        link = FakeLink(error=TransactionFailed("no collector connected"))
        assert await discover_upstream(link) is None

    async def test_returns_none_on_an_unparseable_reply(self):
        for reply in ("", "garbage", "host,notaport,TCP", "host"):
            assert await discover_upstream(FakeLink(reply=reply)) is None

    async def test_ignores_a_non_tcp_transport(self):
        # Only TCP is implemented; a UDP endpoint would be relayed wrongly.
        assert await discover_upstream(FakeLink(reply="host.example,18899,UDP")) is None


@dataclass
class FakeHass:
    is_stopping: bool = False
    tasks: list = field(default_factory=list)

    def async_create_background_task(self, coro, name=None):
        task = asyncio.create_task(coro, name=name)
        self.tasks.append(task)
        return task


class FakeStore:
    def __init__(self):
        self.appended = []

    async def append(self, payload, *, measured_fields=None):
        self.appended.append(payload)


@dataclass
class FakeCadence:
    interval_s: float = 5.0


class TestStartHub:
    """The hub owns a real listening socket, so its lifecycle is the risk."""

    async def test_starts_one_listener_for_several_inverters(self, socket_enabled):
        hass = FakeHass()
        hub, tasks = await start_eybond_hub(
            hass=hass,
            inverters=[
                {
                    "inverter_id": "inv1",
                    "harvest_config": {
                        "protocol": EYBOND_PROTOCOL,
                        "listen_port": 0,
                        "announce_target": "127.0.0.1",
                        "inverter_serial": "11111111111111",
                    },
                },
                {
                    "inverter_id": "inv2",
                    "harvest_config": {
                        "protocol": EYBOND_PROTOCOL,
                        "listen_port": 0,
                        "announce_target": "127.0.0.1",
                        "inverter_serial": "22222222222222",
                    },
                },
            ],
            store=FakeStore(),
            cadence=FakeCadence(),
        )
        try:
            assert hub.listen_port and hub.listen_port > 0
            assert set(tasks) == {"inv1", "inv2"}
        finally:
            hass.is_stopping = True
            for task in tasks.values():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await hub.stop()

    async def test_stopping_the_hub_releases_the_port(self, socket_enabled):
        hass = FakeHass()
        hub, tasks = await start_eybond_hub(
            hass=hass,
            inverters=[
                {
                    "inverter_id": "inv1",
                    "harvest_config": {
                        "protocol": EYBOND_PROTOCOL,
                        "listen_port": 0,
                        "announce_target": "127.0.0.1",
                    },
                }
            ],
            store=FakeStore(),
            cadence=FakeCadence(),
        )
        port = hub.listen_port
        hass.is_stopping = True
        for task in tasks.values():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await hub.stop()
        # Re-bind the same port: raises if the hub leaked it.
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port)
        server.close()
        await server.wait_closed()


class TestHubConfigReconciliation:
    """One listener, so a disagreement cannot be resolved by taking the first."""

    def test_agreeing_inverters_share_one_hub_config(self):
        config = hub_config_from(
            [
                {"protocol": EYBOND_PROTOCOL, "listen_port": 8899},
                {"protocol": EYBOND_PROTOCOL, "listen_port": 8899},
            ]
        )
        assert config.listen_port == 8899

    def test_makes_room_for_every_configured_inverter(self):
        config = hub_config_from([{"protocol": EYBOND_PROTOCOL}] * 12)
        assert config.max_sessions >= 12

    def test_refuses_inverters_that_disagree_on_the_listen_port(self):
        # Silently taking the first would ignore the second's configuration.
        with pytest.raises(EybondConfigError, match="listen_port"):
            hub_config_from(
                [
                    {"protocol": EYBOND_PROTOCOL, "listen_port": 8899},
                    {"protocol": EYBOND_PROTOCOL, "listen_port": 9899},
                ]
            )

    def test_refuses_inverters_that_disagree_on_the_vendor_relay(self):
        with pytest.raises(EybondConfigError, match="upstream_host"):
            hub_config_from(
                [
                    {
                        "protocol": EYBOND_PROTOCOL,
                        "cloud_proxy_host": "a.example",
                        "cloud_proxy_port": 18899,
                    },
                    {
                        "protocol": EYBOND_PROTOCOL,
                        "cloud_proxy_host": "b.example",
                        "cloud_proxy_port": 18899,
                    },
                ]
            )

    def test_refuses_an_empty_fleet(self):
        with pytest.raises(EybondConfigError):
            hub_config_from([])


class TestRoutingKey:
    def test_the_serial_reaches_the_harvest_config(self):
        config = build_manual_config({"model_id": "x", "inverter_serial": "99432604107106"})
        assert config["inverter_serial"] == "99432604107106"

    def test_an_absent_serial_is_omitted_not_blank(self):
        # A blank string would match no collector AND look configured.
        assert "inverter_serial" not in build_manual_config({"model_id": "x"})
        assert "inverter_serial" not in build_manual_config(
            {"model_id": "x", "inverter_serial": "   "}
        )


class TestAnnounceOverrides:
    def test_advertised_ip_reaches_the_link_config(self):
        """The fix for Home Assistant in a bridge-mode container.

        Without it the announce carries the container's 172.x address, the
        collector cannot reach it, and nothing ever connects -- silently.
        """
        config = link_config_from({"protocol": EYBOND_PROTOCOL, "advertised_ip": "192.168.1.50"})
        assert config.advertised_ip == "192.168.1.50"

    def test_no_advertised_ip_means_auto_detect(self):
        assert link_config_from({"protocol": EYBOND_PROTOCOL}).advertised_ip is None

    def test_an_empty_advertised_ip_is_treated_as_absent(self):
        # A blank form field must not become the literal announce address.
        config = link_config_from({"protocol": EYBOND_PROTOCOL, "advertised_ip": ""})
        assert config.advertised_ip is None

    def test_a_unicast_announce_target_reaches_the_link_config(self):
        # For a LAN where broadcast does not cross a VLAN boundary.
        config = link_config_from({"protocol": EYBOND_PROTOCOL, "announce_target": "192.168.1.116"})
        assert config.announce_target == "192.168.1.116"


@dataclass
class StubSession:
    address: str
    identity: object | None


@dataclass
class StubHub:
    sessions: list
    identifying: bool = False
    now: float = 0.0
    pi30_sessions: tuple = ()
    advertised_ip: str | None = None

    def pairing(self, **_):
        return contextlib.nullcontext()

    def refused_since(self, _at):
        return []


def identity(serial, mode=OutputMode.SINGLE, protocol=11):
    return DeviceIdentity(
        protocol_number=protocol,
        device_type=0x7803,
        serial=serial,
        firmware="7803_A6260126v1",
        output_mode=mode,
    )


class TestSnapshot:
    def test_lists_identified_collectors(self):
        hub = StubHub(
            [
                StubSession("192.168.1.116", identity("11111111111111")),
                StubSession("192.168.1.117", identity("22222222222222")),
            ]
        )
        assert [c.serial for c in snapshot_collectors(hub)] == [
            "11111111111111",
            "22222222222222",
        ]

    def test_skips_a_session_that_has_not_identified_yet(self):
        # Offering it would let a user pick a device we cannot route to.
        hub = StubHub([StubSession("192.168.1.116", None)])
        assert snapshot_collectors(hub) == []

    def test_hides_serials_already_configured(self):
        """This is what makes adding the 2nd and 3rd inverter unambiguous."""
        hub = StubHub(
            [
                StubSession("192.168.1.116", identity("11111111111111")),
                StubSession("192.168.1.117", identity("22222222222222")),
            ]
        )
        remaining = snapshot_collectors(hub, exclude={"11111111111111"})
        assert [c.serial for c in remaining] == ["22222222222222"]

    def test_the_label_shows_the_topology(self):
        # The one thing a user can check against reality: three inverters
        # wired one per phase should read L1/L2/L3, not three "standalone".
        hub = StubHub([StubSession("192.168.1.116", identity("111", OutputMode.PHASE_P2))])
        assert snapshot_collectors(hub)[0].label == "111 — phase L2 — 192.168.1.116"

    def test_an_unknown_topology_says_so_rather_than_guessing(self):
        hub = StubHub([StubSession("192.168.1.116", identity("111", OutputMode.UNKNOWN))])
        assert "topology unknown" in snapshot_collectors(hub)[0].label


class TestDiscovery:
    async def test_reuses_a_running_hub_rather_than_opening_a_listener(self):
        """Opening a second listener would collide on the port AND its
        broadcast would yank working collectors onto a listener about to be
        torn down."""
        hub = StubHub([StubSession("192.168.1.116", identity("11111111111111"))])
        found = await discover_collectors(None, running_hub=hub, settle_s=0)
        assert [c.serial for c in found] == ["11111111111111"]

    async def test_waits_for_a_running_hub_with_nothing_connected_yet(self):
        waited = []

        async def fake_sleep(seconds):
            waited.append(seconds)

        hub = StubHub([])
        await discover_collectors(None, running_hub=hub, settle_s=9, sleep=fake_sleep)
        # Answering "none" instantly would be wrong: a collector connects
        # within one announce interval.
        assert waited == [9]

    async def test_does_not_wait_when_the_hub_already_has_collectors(self):
        waited = []

        async def fake_sleep(seconds):
            waited.append(seconds)

        hub = StubHub([StubSession("1.2.3.4", identity("111"))])
        await discover_collectors(None, running_hub=hub, settle_s=9, sleep=fake_sleep)
        assert waited == []

    async def test_opens_a_temporary_listener_when_no_hub_runs(self, socket_enabled):
        # The first EyBond inverter on this installation: nothing is serving
        # yet, so there is nothing to collide with.
        found = await discover_collectors(
            None,
            running_hub=None,
            harvest_config={
                "protocol": EYBOND_PROTOCOL,
                "listen_port": 0,
                "announce_target": "127.0.0.1",
            },
            settle_s=0.05,
        )
        assert found == []


class TestContainerDetection:
    """Home Assistant in a container is the case that fails SILENTLY.

    The announce carries a container-internal address, the collector cannot
    reach it, nothing dials back -- and no error is logged anywhere, because
    the datagram was sent successfully.
    """

    @pytest.mark.parametrize("ip", ["172.17.0.2", "172.18.0.5", "172.31.255.254", "10.88.0.3"])
    def test_recognises_container_networks(self, ip):
        assert looks_like_container_address(ip) is True

    @pytest.mark.parametrize(
        "ip", ["192.168.1.34", "10.0.0.5", "172.15.0.1", "172.32.0.1", "127.0.0.1"]
    )
    def test_leaves_genuine_lan_addresses_alone(self, ip):
        # 10.0.0.0/8 and 192.168.0.0/16 are ordinary home networks, and
        # 172.15 / 172.32 sit just outside Docker's 172.16/12.
        assert looks_like_container_address(ip) is False

    def test_no_address_is_not_a_container(self):
        assert looks_like_container_address(None) is False
        assert looks_like_container_address("") is False

    def test_advice_names_the_address_the_user_will_recognise(self):
        advice = network_advice("172.17.0.2")
        assert advice is not None
        assert "172.17.0.2" in advice

    def test_advice_gives_the_remedy_not_just_the_symptom(self):
        """Addresses alone do not make this work.

        The collector opens a connection TO Home Assistant on 8899, and a
        container that does not expose that port cannot receive it whatever
        addresses are set. A form that collected addresses and said nothing
        about the port would send a user away believing they had finished.
        """
        advice = network_advice("172.17.0.2")
        assert "--network=host" in advice
        assert "8899" in advice

    def test_advice_covers_docker_desktop_where_host_networking_does_not_help(self):
        # On Mac and Windows host networking reaches the VM, not the LAN, so
        # the remedy there is publishing the port.
        advice = network_advice("172.17.0.2")
        assert "-p 8899:8899" in advice

    def test_no_advice_when_the_network_is_usable(self):
        # A form that appears when nothing is wrong is worse than no form.
        assert network_advice("192.168.1.34") is None


class TestNoCollectorsAdvice:
    """Detecting the CAUSE does not generalise; react to the outcome.

    `looks_like_container_address` catches Docker and Podman and misses a
    VirtualBox NAT adapter, a host-only adapter, a VLAN without broadcast, a
    port already in use, and an inverter that is switched off. All of those
    look identical from here.
    """

    def test_always_returns_something_actionable(self):
        # "No collectors found" on its own leaves a user nowhere to go.
        for ip in ("192.168.1.34", "10.0.2.15", "192.168.56.10", "172.17.0.2"):
            assert no_collectors_advice(ip)

    def test_a_container_still_gets_the_container_remedy(self):
        advice = no_collectors_advice("172.17.0.2")
        assert "--network=host" in advice

    def test_a_natted_virtual_machine_is_covered_without_being_detected(self):
        """10.0.2.15 is VirtualBox NAT and is NOT container-detected.

        That is the whole point: the advice reaches it anyway.
        """
        assert looks_like_container_address("10.0.2.15") is False
        advice = no_collectors_advice("10.0.2.15")
        assert "bridged adapter" in advice

    def test_names_the_address_and_port_actually_in_use(self):
        advice = no_collectors_advice("192.168.1.34")
        assert "192.168.1.34" in advice
        assert "8899" in advice

    def test_covers_the_causes_that_are_not_networking(self):
        advice = no_collectors_advice("192.168.1.34")
        assert "powered on" in advice  # inverter off
        assert "already using port" in advice  # 8899 taken
        assert "broadcast" in advice  # VLAN


class TestBothFlowsShareTheSteps:
    """A new household uses the CONFIG flow; a second inverter uses OPTIONS.

    Both need to pick a collector and both need the network form. Duplicating
    the steps would guarantee they drift, and the config flow is the one every
    new user meets -- so a gap there is the expensive one.
    """

    def test_both_flow_classes_inherit_the_shared_steps(self):
        from custom_components.svitgrid.config_flow import (
            EybondCollectorSteps,
            SvitgridConfigFlow,
            SvitgridOptionsFlow,
        )

        assert issubclass(SvitgridConfigFlow, EybondCollectorSteps)
        assert issubclass(SvitgridOptionsFlow, EybondCollectorSteps)

    def test_each_flow_supplies_its_own_finish(self):
        # The steps are identical; only what happens with the result differs.
        from custom_components.svitgrid.config_flow import (
            EybondCollectorSteps,
            SvitgridConfigFlow,
            SvitgridOptionsFlow,
        )

        base = EybondCollectorSteps._eybond_finish
        assert SvitgridConfigFlow._eybond_finish is not base
        assert SvitgridOptionsFlow._eybond_finish is not base

    def test_only_the_options_flow_hides_configured_serials(self):
        # A new household has none to hide.
        from custom_components.svitgrid.config_flow import (
            EybondCollectorSteps,
            SvitgridConfigFlow,
            SvitgridOptionsFlow,
        )

        base = EybondCollectorSteps._eybond_exclude_serials
        assert SvitgridConfigFlow._eybond_exclude_serials is base
        assert SvitgridOptionsFlow._eybond_exclude_serials is not base

    def test_both_flows_resolve_a_running_hub(self):
        """Discovery must never open a second listener while one serves.

        It collides on the port, and its broadcast would pull working
        collectors onto a listener about to be torn down.
        """
        from custom_components.svitgrid.config_flow import (
            EybondCollectorSteps,
            SvitgridConfigFlow,
            SvitgridOptionsFlow,
        )

        base = EybondCollectorSteps._eybond_running_hub
        assert SvitgridConfigFlow._eybond_running_hub is not base
        assert SvitgridOptionsFlow._eybond_running_hub is not base

    def test_the_shared_step_ids_are_translated_in_both_sections(self):
        """The config flow reads `config.step.*` and options reads
        `options.step.*`. A shared step needs both, or one renders raw keys."""
        import json

        d = json.loads(pathlib.Path("custom_components/svitgrid/translations/en.json").read_text())
        for section in ("config", "options"):
            steps = d[section]["step"]
            assert "eybond_collector" in steps, section
            assert "eybond_network" in steps, section


class TestFinalizeDoesNotClobberThePicker:
    """The cloud payload does not contain what the picker collected.

    inverter_serial, advertised_ip and announce_target are chosen locally --
    the serial from the device list, the addresses from the network form.
    Rebuilding harvest_config from the cloud response would drop all three,
    leaving the hub announcing from a container address with no routing key.
    The inverter would never publish and nothing would say why.
    """

    def test_locally_chosen_values_survive_a_cloud_payload(self):
        picker = build_manual_config(
            {
                "model_id": "anenji_anj_6200",
                "inverter_serial": "99432604107106",
                "advertised_ip": "192.168.1.34",
                "announce_target": "192.168.1.116",
            }
        )
        from_cloud = build_manual_config({"model_id": "anenji_anj_6200"})
        merged = {**from_cloud, **{k: v for k, v in picker.items() if v}}

        assert merged["inverter_serial"] == "99432604107106"
        assert merged["advertised_ip"] == "192.168.1.34"
        assert merged["announce_target"] == "192.168.1.116"

    def test_the_cloud_still_fills_a_gap(self):
        # A blank model id IS a gap; a serial the user picked is not.
        picker = build_manual_config({"model_id": "", "inverter_serial": "111"})
        from_cloud = build_manual_config({"model_id": "anenji_anj_11kw"})
        merged = {**from_cloud, **{k: v for k, v in picker.items() if v}}

        assert merged["model_id"] == "anenji_anj_11kw"
        assert merged["inverter_serial"] == "111"

    def test_the_network_settings_reach_the_hub_config(self):
        # End to end: what the picker collected must survive translation.
        picker = build_manual_config(
            {
                "model_id": "x",
                "inverter_serial": "111",
                "advertised_ip": "192.168.1.34",
                "announce_target": "192.168.1.116",
            }
        )
        config = link_config_from(picker)
        assert config.advertised_ip == "192.168.1.34"
        assert config.announce_target == "192.168.1.116"

    def test_the_config_flow_carries_its_model_id_into_the_picker(self):
        """Asked on the connection form, so the picker must not re-ask.

        Asking twice and discarding the first answer is the kind of small
        wrongness that makes a user distrust the rest of the form.
        """
        from custom_components.svitgrid.config_flow import (
            EybondCollectorSteps,
            SvitgridConfigFlow,
            SvitgridOptionsFlow,
        )

        base = EybondCollectorSteps._eybond_known_model_id
        assert SvitgridConfigFlow._eybond_known_model_id is not base
        # The options flow asks for the model first, too.
        assert SvitgridOptionsFlow._eybond_known_model_id is not base


class TestAddressLabel:
    """Behind Docker Desktop every collector appears to come from the same NAT
    gateway, so the address identifies nothing -- three collectors would show
    three identical addresses. Routing uses the SERIAL, so nothing breaks; the
    address is just noise that invites a user to act on the wrong number."""

    def test_shows_an_address_on_the_same_lan(self):
        hub = StubHub([StubSession("192.168.1.116", identity("111"))])
        found = snapshot_collectors(hub, lan_ip="192.168.1.34")[0]
        assert found.shows_a_real_address is True
        assert "192.168.1.116" in found.label

    def test_hides_a_nat_gateway_address(self):
        # 192.168.65.1 is Docker Desktop's gateway, seen on the bench.
        hub = StubHub([StubSession("192.168.65.1", identity("111"))])
        found = snapshot_collectors(hub, lan_ip="192.168.1.34")[0]
        assert found.shows_a_real_address is False
        assert "192.168.65.1" not in found.label
        assert "111" in found.label  # the serial still identifies it

    def test_shows_the_address_when_there_is_no_lan_reference(self):
        # Without an advertised_ip there is nothing to compare against, so
        # showing it is better than hiding information we cannot judge.
        hub = StubHub([StubSession("192.168.65.1", identity("111"))])
        assert snapshot_collectors(hub)[0].shows_a_real_address is True

    def test_the_topology_survives_either_way(self):
        hub = StubHub([StubSession("192.168.65.1", identity("111", OutputMode.PHASE_P2))])
        assert "phase L2" in snapshot_collectors(hub, lan_ip="192.168.1.34")[0].label

    async def test_the_advertised_ip_reaches_the_label_decision(self):
        """The production path, not just the parameter.

        Twice today a value was collected correctly and never arrived at its
        destination -- build_manual_config dropped the network settings, and
        pair_finalize overwrote them. This asserts the LAN reference actually
        travels from harvest_config into the label decision.
        """
        hub = StubHub([StubSession("192.168.65.1", identity("111"))])
        found = await discover_collectors(
            None,
            running_hub=hub,
            harvest_config={
                "protocol": EYBOND_PROTOCOL,
                "advertised_ip": "192.168.1.34",
            },
            settle_s=0,
        )
        assert found[0].shows_a_real_address is False
        assert "192.168.65.1" not in found[0].label

    async def test_without_an_advertised_ip_the_address_is_shown(self):
        hub = StubHub([StubSession("192.168.65.1", identity("111"))])
        found = await discover_collectors(
            None,
            running_hub=hub,
            harvest_config={"protocol": EYBOND_PROTOCOL},
            settle_s=0,
        )
        assert found[0].shows_a_real_address is True
