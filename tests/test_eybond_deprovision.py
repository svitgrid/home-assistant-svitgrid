"""The owner deleted the station in the app, so the cloud answers 410.

The phone takes the Wi-Fi stick back at once, and a stick obeys the last call
it hears. The hub used to run on and to call it until Home Assistant restarted
(svitgrid D-3743).
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.svitgrid import async_setup_entry, async_unload_entry
from custom_components.svitgrid.api_client import (
    DeviceEvicted,
    DeviceStopped,
    ReadingRejected,
)
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.eybond_at import setup as eybond_setup
from custom_components.svitgrid.eybond_at.session import CollectorSession
from custom_components.svitgrid.lifecycle import DEPROVISIONED

from .test_init_harvest_wiring import _make_entry

pytestmark = pytest.mark.usefixtures("socket_enabled", "enable_custom_integrations")

ANENJI = {"inverter_serial": "99432604107106"}
ANERN = {"collector_pn": "E50000200000000001", "model_id": "anern_evo_6200"}
ROOT = "custom_components.svitgrid."
CALLS_EVERY_S = 0.05


class Station:
    """One entry with real loops and a real hub on 127.0.0.1."""

    def __init__(self, hass, client, calls, udp_port):
        self.hass, self.client, self.calls, self.udp_port = hass, client, calls, udp_port
        self.poll = asyncio.Event()  # the cloud answers the poll once it is set
        self.answer: object = DeviceEvicted("Device key revoked (owner household removed)")
        self.entries: list = []

        async def poll(**_kw):
            await self.poll.wait()
            self.poll.clear()
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        client.poll_commands = poll

    def entry(self, stick, *, device="ed-1", entry_id="e1", **data):
        entry = _make_entry(None)
        config = {
            "protocol": "eybond_at",
            "listen_host": "127.0.0.1",
            "listen_port": 0,
            "announce_target": "127.0.0.1",
            "announce_port": self.udp_port,
            "advertised_ip": "127.0.0.1",
        }
        inverter = {**entry.data["inverters"][0], "entity_map": {}}
        inverter |= {"harvest_config": config | stick}
        data = {**entry.data, "edge_device_id": device, "inverters": [inverter]} | data
        made = type(entry)(domain=DOMAIN, version=2, data=data, entry_id=entry_id)
        made.add_to_hass(self.hass)
        self.entries.append(made)
        return made

    def state(self, entry):
        return self.hass.data[DOMAIN][entry.entry_id]

    async def start(self, entry):
        assert await async_setup_entry(self.hass, entry)
        return self.state(entry)["eybond_hub"]

    async def is_called(self) -> bool:
        await asyncio.sleep(CALLS_EVERY_S)  # one that is on its way
        self.calls.clear()
        await asyncio.sleep(6 * CALLS_EVERY_S)
        return bool(self.calls)


@pytest.fixture
async def station(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    calls: list[bytes] = []

    class Ear(asyncio.DatagramProtocol):
        def datagram_received(self, data, _addr):
            calls.append(data)

    ear, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        Ear, local_addr=("127.0.0.1", 0)
    )
    real = eybond_setup.hub_config_from

    def often(configs):
        config = real(configs)
        config.announce_interval_s = CALLS_EVERY_S
        return config

    with (
        patch.object(eybond_setup, "hub_config_from", often),
        patch(ROOT + "run_mqtt_wake_loop", new_callable=AsyncMock),
        patch(ROOT + "register_views"),
        patch(ROOT + "register_panel", new_callable=AsyncMock),
        patch(ROOT + "remove_panel"),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock()),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
        patch(ROOT + "SvitgridApiClient") as client_class,
    ):
        client = client_class.return_value
        client.get_preset = AsyncMock(return_value=None)
        client.get_trusted_keys = AsyncMock(return_value=[])
        home = Station(hass, client, calls, ear.get_extra_info("sockname")[1])
        yield home
        for entry in home.entries:
            await async_unload_entry(hass, entry)
        await asyncio.sleep(0)
    ear.close()


async def until(predicate, limit_s=5.0):
    async with asyncio.timeout(limit_s):
        while not predicate():  # noqa: ASYNC110 - it looks at the outside
            await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def a_stick(port):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        yield reader
    finally:
        writer.close()


@pytest.mark.parametrize("stick", [ANENJI, ANERN], ids=["anenji", "anern"])
async def test_a_deleted_station_lets_its_stick_go(station, stick):
    entry = station.entry(stick)
    hub = await station.start(entry)
    port = hub.listen_port
    assert await station.is_called()
    # It is being read when the answer comes.
    async with a_stick(port) as connection:
        await until(lambda: hub.sessions)
        station.poll.set()
        await until(lambda: station.state(entry)["lifecycle"].state == DEPROVISIONED)
        async with asyncio.timeout(2):
            while await connection.read(1024):
                pass  # what the hub had asked, and then the end
    assert not await station.is_called()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)
    assert station.state(entry)["eybond_hub"] is None, "no form or loop may use it"


async def test_an_upload_that_is_refused_for_good_stops_it_too(station):
    entry = station.entry(ANENJI)
    hub = await station.start(entry)
    station.state(entry)["lifecycle"].deprovision("gone", "2026-12-24T00:00:00Z")
    await until(lambda: not hub.sessions and station.state(entry)["eybond_hub"] is None)
    assert not await station.is_called()


async def test_a_station_deleted_while_it_starts_calls_nobody(station):
    station.poll.set()
    real = eybond_setup.start_eybond_hub

    async def slowly(**kw):
        hub = await real(**kw)
        await asyncio.sleep(0.1)  # the 410 comes now
        return hub

    with patch(ROOT + "start_eybond_hub", slowly):
        entry = station.entry(ANENJI)
        await station.start(entry)
    assert station.state(entry)["lifecycle"].state == DEPROVISIONED
    await until(lambda: station.state(entry)["eybond_hub"] is None)
    assert not await station.is_called()


async def test_after_a_restart_it_stays_silent_until_the_next_pairing(station):
    old = station.entry(ANENJI)
    await station.start(old)
    station.poll.set()
    await until(lambda: station.state(old)["eybond_hub"] is None)
    await asyncio.sleep(0.1)  # the answer is on the disk
    await async_unload_entry(station.hass, old)
    assert await station.start(old) is None
    assert not await station.is_called()
    # The old entry may still be there when the owner pairs again.
    new = station.entry(ANENJI, device="ed-2", entry_id="e2", api_key="new-key")
    assert await station.start(new) is not None
    assert await station.is_called()


@pytest.mark.parametrize(
    "answer",
    [
        {"commands": [], "serverTime": None},  # what the client makes of 401, 403 and 5xx
        TimeoutError(),
        OSError("no network"),
        DeviceStopped("payment overdue"),
    ],
    ids=["refused or 5xx", "timeout", "offline", "paused"],
)
async def test_nothing_else_stops_the_hub(station, answer):
    entry = station.entry(ANENJI)
    hub = await station.start(entry)
    station.answer = answer
    station.poll.set()
    await until(lambda: not station.poll.is_set())
    await asyncio.sleep(0.05)
    assert station.state(entry)["eybond_hub"] is hub
    assert await station.is_called()


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_upload_does_not_stop_the_hub(station, status):
    from custom_components.svitgrid.reading_sender import _http_send

    entry = station.entry(ANENJI)
    hub = await station.start(entry)
    state = station.state(entry)
    station.client.push_readings_batch = AsyncMock(side_effect=ReadingRejected(status, "no"))
    await _http_send(
        store=state["store"], api_client=station.client, api_key="k",
        now_iso="2026-12-24T00:00:00Z", cadence=None, lifecycle=state["lifecycle"],
        keys=[("ha-xyz", "2026-12-24T00:00:00Z")], readings=[{}], publisher=None,
    )  # fmt: skip
    assert state["lifecycle"].active and state["eybond_hub"] is hub
    assert await station.is_called()


async def test_a_removed_entry_stops_the_hub(station):
    entry = station.entry(ANENJI)
    await station.start(entry)
    await async_unload_entry(station.hass, entry)
    assert not await station.is_called()


async def test_a_stick_that_redials_while_the_hub_stops_is_not_let_in(station):
    hub = await station.start(station.entry(ANENJI))
    port, refused = hub.listen_port, []
    real = CollectorSession.close

    async def close(session, reason="closed"):
        if not refused:
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.1", port)
            refused.append(session)
        await real(session, reason)

    async with a_stick(port):
        await until(lambda: hub.sessions)
        with patch.object(CollectorSession, "close", close):
            station.poll.set()
            await until(lambda: refused)
    assert not await station.is_called()
