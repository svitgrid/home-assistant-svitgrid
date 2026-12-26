"""Who may hold an inverter's collector slot (svitgrid D-2914).

From the HACS review (hacs/default#13218, items 7 and 8):

* A second host that claims the serial of a collector we already serve does
  not replace it while the first one still answers. A redial from the same
  address still replaces the old connection: that is a collector whose old
  socket has not died yet.
* A collector whose serial is not paired here is closed once it identifies,
  and gets no heartbeat. While a pairing form looks for collectors, the hub
  keeps them, so the user can still pick one.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from custom_components.svitgrid.eybond_at.hub import EybondAtHub, HubConfig
from custom_components.svitgrid.eybond_at.identity import DeviceIdentity
from custom_components.svitgrid.eybond_at.session import CollectorSession, TransactionFailed
from custom_components.svitgrid.eybond_at.setup import discover_collectors

OURS = "99432604107106"
STRANGER = "99000000000777"


class _Writer:
    def __init__(self) -> None:
        self.closed = False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


def _hub(**extra) -> EybondAtHub:
    config = {
        "listen_host": "127.0.0.1",
        "listen_port": 0,
        "announce_target": "127.0.0.1",
        "announce_port": 1,
        "announce_interval_s": 30.0,
        "expected_collectors": 1,
        "expected_serials": (OURS,),
        **extra,
    }
    return EybondAtHub(HubConfig(**config), ip_provider=lambda: "127.0.0.1")


def _connect(hub: EybondAtHub, address: str, key: str, *, answers: bool) -> CollectorSession:
    session = CollectorSession(
        writer=_Writer(), address=address, slave_id=1, txn_timeout_ms=3000, clock=hub._clock
    )

    async def at_query(command, timeout_s=None):
        if not answers:
            raise TransactionFailed("no answer")
        return ""

    session.at_query = at_query
    hub._sessions[key] = session
    hub._accepted(session)
    return session


def _identifies_as(monkeypatch, serial_by_address: dict[str, str]) -> None:
    async def identify(session):
        return DeviceIdentity(11, 0x7803, serial_by_address[session.address], "7803_fixture")

    monkeypatch.setattr("custom_components.svitgrid.eybond_at.hub.identify", identify)


# ── takeover ──────────────────────────────────────────────────────────────
async def test_another_host_cannot_take_a_collector_that_still_answers(monkeypatch):
    hub = _hub()
    _identifies_as(monkeypatch, {"10.0.0.9": OURS, "10.0.0.66": OURS})
    paired = _connect(hub, "10.0.0.9", "paired", answers=True)
    await hub._identify(paired)
    claimer = _connect(hub, "10.0.0.66", "claimer", answers=True)
    await hub._identify(claimer)

    assert hub.session_for(OURS) is paired
    assert paired.connected
    assert not claimer.connected
    assert hub._last_address_by_serial[OURS] == "10.0.0.9"


async def test_another_host_takes_over_once_the_old_collector_stops_answering(monkeypatch):
    # A DHCP change: the collector redials from a new address, and its old
    # socket is half open and answers nothing.
    hub = _hub()
    _identifies_as(monkeypatch, {"10.0.0.9": OURS, "10.0.0.22": OURS})
    old = _connect(hub, "10.0.0.9", "old", answers=False)
    await hub._identify(old)
    new = _connect(hub, "10.0.0.22", "new", answers=True)
    await hub._identify(new)

    assert hub.session_for(OURS) is new
    assert not old.connected
    assert hub._last_address_by_serial[OURS] == "10.0.0.22"


async def test_a_redial_from_the_same_address_replaces_the_old_connection(monkeypatch):
    # Asking the old one first would cost a timeout on every ordinary redial.
    hub = _hub()
    _identifies_as(monkeypatch, {"10.0.0.9": OURS})
    old = _connect(hub, "10.0.0.9", "old", answers=True)
    await hub._identify(old)
    new = _connect(hub, "10.0.0.9", "new", answers=True)
    await hub._identify(new)

    assert hub.session_for(OURS) is new
    assert not old.connected


# ── collectors that are not paired ────────────────────────────────────────
async def test_a_collector_that_is_not_paired_is_closed(monkeypatch):
    hub = _hub()
    _identifies_as(monkeypatch, {"10.0.0.9": OURS, "10.0.0.50": STRANGER})
    ours = _connect(hub, "10.0.0.9", "ours", answers=True)
    stranger = _connect(hub, "10.0.0.50", "stranger", answers=True)
    await hub._identify(ours)
    await hub._identify(stranger)

    assert not stranger.connected
    assert STRANGER not in hub._last_address_by_serial
    assert hub.session_for(OURS) is ours and ours.connected


async def test_without_paired_serials_every_collector_is_kept(monkeypatch):
    # Discovery, and an older entry that carries no serial.
    hub = _hub(expected_collectors=0, expected_serials=())
    _identifies_as(monkeypatch, {"10.0.0.50": STRANGER})
    stranger = _connect(hub, "10.0.0.50", "stranger", answers=True)
    await hub._identify(stranger)

    assert stranger.connected
    assert [s.serial for s in hub.unclaimed()] == [STRANGER]


async def test_a_pairing_search_keeps_collectors_that_are_not_paired_yet(monkeypatch):
    now = [100.0]
    hub = _hub()
    hub._clock = lambda: now[0]
    _identifies_as(monkeypatch, {"10.0.0.50": STRANGER})
    hub.open_for_pairing(60)
    stranger = _connect(hub, "10.0.0.50", "stranger", answers=True)
    await hub._identify(stranger)
    assert stranger.connected

    now[0] += 61
    await hub._close_unpaired()
    assert not stranger.connected


async def test_a_pairing_search_announces_even_with_every_paired_collector_here():
    now = [100.0]
    hub = _hub()
    hub._clock = lambda: now[0]
    sent = []

    class _Udp:
        def sendto(self, data, target):
            sent.append(target[0])

    hub._udp, hub._actual_port = _Udp(), 8899
    ours = _connect(hub, "10.0.0.9", "ours", answers=True)
    ours.identity = DeviceIdentity(11, 0x7803, OURS, "7803_fixture")
    hub._send_announce()
    assert sent == []
    with hub.search(pi30=False):
        assert sent
        # Only a few times: every call makes the paired one redial too.
        for _ in range(20):
            now[0] += 3
            hub._send_announce()
        assert len(sent) == 3
    sent.clear()
    now[0] += 20
    hub._send_announce()
    assert sent == []


async def test_unpaired_collectors_get_no_heartbeat(monkeypatch):
    hub = _hub(tick_interval_s=0.01)
    _identifies_as(monkeypatch, {"10.0.0.50": STRANGER})
    stranger = _connect(hub, "10.0.0.50", "stranger", answers=True)
    stranger.identity = DeviceIdentity(11, 0x7803, STRANGER, "7803_fixture")
    beats = []

    async def heartbeat_if_idle(*_a, **_k):
        beats.append(1)

    stranger.heartbeat_if_idle = heartbeat_if_idle
    task = asyncio.create_task(hub._tick_loop())
    await asyncio.sleep(0.1)
    task.cancel()
    assert beats == []
    assert not stranger.connected


async def test_discovery_on_a_running_hub_opens_a_pairing_search():
    hub = _hub()
    await discover_collectors(None, running_hub=hub, settle_s=0, sleep=_no_sleep)
    assert hub.pairing


async def _no_sleep(_seconds):
    return None


# ── the listener's address ────────────────────────────────────────────────
@pytest.mark.enable_socket
async def test_the_listener_binds_the_advertised_address(socket_enabled):
    hub = _hub(listen_host="0.0.0.0", advertised_ip="127.0.0.1")
    await hub.start()
    try:
        assert hub._server.sockets[0].getsockname()[0] == "127.0.0.1"
    finally:
        await hub.stop()


@pytest.mark.enable_socket
async def test_an_advertised_address_that_is_not_ours_falls_back_to_every_address(
    socket_enabled,
):
    # A bridge-mode container advertises the host's address, which the
    # container cannot bind. The collector still reaches it through the
    # published port.
    hub = _hub(listen_host="0.0.0.0", advertised_ip="203.0.113.7")
    await hub.start()
    try:
        assert hub._server.sockets[0].getsockname()[0] == "0.0.0.0"
    finally:
        await hub.stop()


@pytest.mark.enable_socket
async def test_a_typed_listen_host_wins_over_the_advertised_address(socket_enabled):
    hub = _hub(listen_host="127.0.0.1", advertised_ip="203.0.113.7")
    await hub.start()
    try:
        assert hub._server.sockets[0].getsockname()[0] == "127.0.0.1"
    finally:
        await hub.stop()


async def test_a_form_that_announces_another_address_is_reached_there(monkeypatch):
    """The listener is on the stored address alone (svitgrid D-2914)."""
    opened, closed = [], []

    class Server:
        def __init__(self, host):
            self.host = host
            self.sockets = [MagicMock(getsockname=lambda: (host, 8899))]

        def close(self):
            closed.append(self.host)

        async def wait_closed(self):
            pass

    async def start_server(_on_connection, host, port):
        if host == "203.0.113.7":
            raise OSError("not an address of this host")
        opened.append((host, port))
        return Server(host)

    monkeypatch.setattr(asyncio, "start_server", start_server)
    hub = _hub(listen_host="0.0.0.0", listen_port=8899, advertised_ip="10.0.0.2")
    hub._server = await hub._listen()
    hub._actual_port = 8899
    for address in ("10.0.0.2", None, "203.0.113.7", "10.1.0.2", "10.1.0.2"):
        await hub.listen_also(address)
    assert opened == [("10.0.0.2", 8899), ("10.1.0.2", 8899)]
    await hub.stop()
    assert sorted(closed) == ["10.0.0.2", "10.1.0.2"]
