"""Discovery tests: port of `discovery_test.dart` (packages/tuya_local)."""

from __future__ import annotations

import asyncio
import socket

import pytest

from custom_components.svitgrid.tuya import (
    TUYA_UDP_KEY,
    TuyaDiscovery,
    TuyaDiscoveryListener,
    discover,
    parse_discovery_packet,
)

from .vectors import VECTORS

UDP = VECTORS["udp"]
DEV_ID = VECTORS["dev_id"]


def test_the_lan_udp_key_is_md5_of_the_fixed_string():
    assert TUYA_UDP_KEY.hex() == VECTORS["udp_key"]


@pytest.mark.parametrize(("name", "version"), [("v31", "3.1"), ("v33", "3.3"), ("v35", "3.5")])
def test_parses_a_broadcast_like_tinytuya(name, version):
    d = parse_discovery_packet(bytes.fromhex(UDP[name]))
    assert d is not None
    assert d.device_id == DEV_ID
    assert d.ip == "192.168.1.165"
    assert d.version == version
    assert d.product_key == "keyabcdefghijklm"
    assert d.as_dict() == {"gwId": DEV_ID, "ip": "192.168.1.165", "version": version}


def test_ignores_noise_and_packets_without_a_device_id():
    assert parse_discovery_packet(b"hello") is None
    assert parse_discovery_packet(b'{"ip":"1.2.3.4"}') is None
    assert parse_discovery_packet(bytes.fromhex(UDP["v33"])[:-1]) is None


def test_takes_the_sender_address_when_the_json_has_no_ip():
    d = parse_discovery_packet(b'{"gwId":"abc","version":"3.3"}', from_ip="192.168.1.7")
    assert d is not None
    assert d.ip == "192.168.1.7"


def _send(port: int, data: bytes) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(data, ("127.0.0.1", port))
    finally:
        s.close()


def _free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


@pytest.mark.usefixtures("socket_enabled")
async def test_listener_reports_each_device_from_its_sockets():
    got: list[TuyaDiscovery] = []
    listener = await TuyaDiscoveryListener.bind(got.append, ports=[0, 0])
    try:
        assert len(listener.bound_ports) == 2
        _send(listener.bound_ports[0], bytes.fromhex(UDP["v33"]))
        _send(listener.bound_ports[1], bytes.fromhex(UDP["v35"]))
        _send(listener.bound_ports[1], b"noise")
        async with asyncio.timeout(5):
            while len(got) < 2:  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        assert sorted(d.version for d in got) == ["3.3", "3.5"]
    finally:
        await listener.close()


@pytest.mark.usefixtures("socket_enabled")
async def test_discover_returns_the_device_asked_for():
    port = _free_udp_port()

    async def broadcast():
        await asyncio.sleep(0.1)
        _send(port, b'{"gwId":"other","ip":"10.0.0.2","version":"3.3"}')
        _send(port, bytes.fromhex(UDP["v35"]))

    task = asyncio.create_task(broadcast())
    d = await discover(DEV_ID, wait=3, ports=[port])
    await task
    assert d is not None
    assert (d.device_id, d.ip, d.version) == (DEV_ID, "192.168.1.165", "3.5")


@pytest.mark.usefixtures("socket_enabled")
async def test_discover_returns_none_when_the_device_stays_silent():
    assert await discover(DEV_ID, wait=0.2, ports=[_free_udp_port()]) is None


@pytest.mark.usefixtures("socket_enabled")
async def test_discover_without_an_id_lists_each_device_once():
    port = _free_udp_port()

    async def broadcast():
        await asyncio.sleep(0.1)
        _send(port, bytes.fromhex(UDP["v33"]))
        _send(port, bytes.fromhex(UDP["v33"]))
        _send(port, b'{"gwId":"other","ip":"10.0.0.2","version":"3.4"}')

    task = asyncio.create_task(broadcast())
    found = await discover(wait=0.6, ports=[port])
    await task
    assert sorted((d.device_id, d.version) for d in found) == [(DEV_ID, "3.3"), ("other", "3.4")]
