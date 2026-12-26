"""The owner deleted the station in the app, so the cloud answers 410.

The phone takes the Wi-Fi stick back at once, and a stick obeys the last call
it hears. The hub used to run on and to call it until Home Assistant restarted
(svitgrid D-3743).
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.svitgrid import (
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.svitgrid.api_client import (
    DeviceEvicted,
    DeviceStopped,
    ReadingRejected,
)
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.eybond_at import setup as eybond_setup
from custom_components.svitgrid.eybond_at.pi30_rules import Hold, Row
from custom_components.svitgrid.eybond_at.session import CollectorSession
from custom_components.svitgrid.keystore import SvitgridKeystore
from custom_components.svitgrid.lifecycle import DEPROVISIONED
from custom_components.svitgrid.pi30_holds import pi30_hold_store
from custom_components.svitgrid.reading_store import ReadingStore
from custom_components.svitgrid.signing import generate_keypair, serialize_private_key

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
        self.living: set[str] = set()  # the keys of stations that are not deleted
        self.port = 0  # of the hub: any free one

        async def poll(*, api_key, **_kw):
            if api_key in self.living:
                await asyncio.Event().wait()
            await self.poll.wait()
            self.poll.clear()
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        client.poll_commands = poll

    def entry(self, stick, *, device="ed-1", entry_id="e1", inverter_id="ha-xyz", **data):
        entry = _make_entry(None)
        config = {
            "protocol": "eybond_at",
            "listen_host": "127.0.0.1",
            "listen_port": self.port,
            "announce_target": "127.0.0.1",
            "announce_port": self.udp_port,
            "advertised_ip": "127.0.0.1",
        }
        inverter = {**entry.data["inverters"][0], "entity_map": {}}
        inverter |= {"inverter_id": inverter_id, "harvest_config": config | stick}
        data = {**entry.data, "edge_device_id": device, "inverters": [inverter]} | data
        made = type(entry)(domain=DOMAIN, version=2, data=data, entry_id=entry_id)
        made.add_to_hass(self.hass)
        self.entries.append(made)
        return made

    def state(self, entry):
        return self.hass.data[DOMAIN][entry.entry_id]

    def hub(self, entry):
        """None too while the entry reloads."""
        return self.hass.data[DOMAIN].get(entry.entry_id, {}).get("eybond_hub")

    async def start(self, entry):
        async with entry.setup_lock:
            entry.mock_state(self.hass, ConfigEntryState.SETUP_IN_PROGRESS)
            assert await async_setup_entry(self.hass, entry)
            entry.mock_state(self.hass, ConfigEntryState.LOADED)
        return self.state(entry)["eybond_hub"]

    def pair_again(self, stick, **data):
        """The owner deleted the station and pairs at once. The add-on has not
        heard of the deletion yet."""
        self.living.add("new-key")
        return self.entry(stick, device="ed-2", entry_id="e2", api_key="new-key", **data)

    def reload_for_real(self):
        """Makes a reload do what Home Assistant does. Returns who was reloaded."""
        reloaded = []

        async def reload(entry_id):
            entry = self.hass.config_entries.async_get_entry(entry_id)
            reloaded.append(entry_id)
            async with entry.setup_lock:
                await async_unload_entry(self.hass, entry)
            await self.start(entry)

        self.hass.config_entries.async_reload.side_effect = reload
        return reloaded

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


async def test_a_value_that_is_owed_keeps_the_hub_until_a_new_pairing(station):
    entry = station.entry(ANERN)
    hub = await station.start(entry)
    hold = Hold("cmd-1", 2**42, {"maxChargeCurrent": Row(60, (80,))})
    store = pi30_hold_store(station.hass)
    await store.save("ha-xyz", "max_charge_current", hold, ())
    station.poll.set()
    await until(lambda: station.state(entry)["eybond_hub"] is None)
    await asyncio.sleep(0.1)
    assert await station.is_called(), "its stick is away"
    new = station.entry(ANENJI, device="ed-2", entry_id="e2", inverter_id="new")
    assert await station.start(new) is not None
    assert hub.listen_port and hub._server is None
    assert set(await store.open_holds()) == {"ha-xyz"}


def a_free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize("stick", [ANENJI, ANERN], ids=["anenji", "anern"])
async def test_a_station_paired_again_before_the_answer_gets_the_stick(station, stick):
    """Delete, pair the same stick, and only then the 410 of the old station."""
    station.port = a_free_port()
    reloaded = station.reload_for_real()
    old = station.entry(stick)
    assert await station.start(old) is not None
    new = station.pair_again(stick)
    assert await station.start(new) is None, "the old hub has the port"
    station.poll.set()
    await until(lambda: station.hub(new) is not None)
    assert station.state(old)["eybond_hub"] is None
    assert reloaded == ["e2"]
    async with a_stick(station.port):
        await until(lambda: station.hub(new).sessions)
    assert await station.is_called()


async def test_the_answer_comes_while_the_new_station_starts(station):
    station.port = a_free_port()
    reloaded = station.reload_for_real()
    old = station.entry(ANENJI)
    await station.start(old)
    real = eybond_setup.start_eybond_hub

    async def slowly(**kw):
        try:
            return await real(**kw)
        finally:
            station.poll.set()
            await until(lambda: station.state(old)["eybond_hub"] is None)

    new = station.pair_again(ANENJI)
    with patch(ROOT + "start_eybond_hub", slowly):
        assert await station.start(new) is None
    await until(lambda: reloaded == ["e2"] and station.hub(new) is not None)
    assert await station.is_called()


async def test_the_old_entry_is_removed_before_the_answer(station):
    station.port = a_free_port()
    reloaded = station.reload_for_real()
    old = station.entry(ANENJI)
    await station.start(old)
    new = station.pair_again(ANENJI)
    assert await station.start(new) is None
    await async_unload_entry(station.hass, old)
    await async_remove_entry(station.hass, old)
    await until(lambda: station.hub(new) is not None)
    assert reloaded == ["e2"]


async def test_only_a_living_station_that_waits_for_the_port_is_reloaded(station):
    reloaded = station.reload_for_real()
    old = station.entry(ANENJI)
    await station.start(old)
    has_one = station.pair_again(ANENJI)  # another port, so it has its hub
    assert await station.start(has_one) is not None
    no_stick = station.entry(ANENJI, device="ed-3", entry_id="e3", api_key="new-key")
    relay = {**no_stick.data["inverters"][0], "harvest_config": None}
    station.hass.config_entries.async_update_entry(
        no_stick, data={**no_stick.data, "inverters": [relay]}
    )
    await station.start(no_stick)
    deleted = station.entry(ANERN, device="ed-4", entry_id="e4", api_key="new-key")
    await station.start(deleted)
    station.state(deleted)["lifecycle"].deprovision("gone", "2026-12-24T00:00:00Z")
    await until(lambda: station.state(deleted)["eybond_hub"] is None)
    station.poll.set()
    await until(lambda: station.state(old)["eybond_hub"] is None)
    await asyncio.sleep(0.1)
    assert reloaded == []


async def test_paired_again_while_a_value_is_owed(station):
    """The new station takes the port, and with it the value that is owed."""
    station.port = a_free_port()
    reloaded = station.reload_for_real()
    old = station.entry(ANERN)
    await station.start(old)
    store = pi30_hold_store(station.hass)
    hold = Hold("cmd-1", 2**42, {"maxChargeCurrent": Row(60, (80,))})
    await store.save("ha-xyz", "max_charge_current", hold, ())
    new = station.pair_again(ANERN, inverter_id="new")
    assert await station.start(new) is None
    station.poll.set()
    await until(lambda: station.hub(new) is not None)
    assert reloaded == ["e2"]
    assert set(await store.open_holds()) == {"new"}
    assert await station.is_called()


async def test_one_of_two_inverters_is_deleted(station):
    """The station lives on, so no 410 comes, but a command does."""
    reloaded = station.reload_for_real()
    key = serialize_private_key(generate_keypair()[0])
    entry = station.entry(ANENJI, private_key_pem=key)
    first = entry.data["inverters"][0]
    second = {
        **first,
        "inverter_id": "ha-second",
        "harvest_config": {**first["harvest_config"], "inverter_serial": "99432604107107"},
    }
    station.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "inverters": [first, second]}
    )
    hub = await station.start(entry)
    assert hub._config.expected_collectors == 2
    station.client.ack_command = AsyncMock()
    command = {"commandId": "c1", "command": "remove_inverter"}
    station.answer = {"commands": [command | {"payload": {"inverterId": "ha-second"}}]}
    station.poll.set()
    await until(lambda: reloaded and station.hub(entry))
    config = station.hub(entry)._config
    assert (config.expected_collectors, config.expected_serials) == (1, ("99432604107106",))
    assert station.client.ack_command.await_args.kwargs["body"]["success"] is True


# ── a true island ──────────────────────────────────────────────────────────

REFUSAL = {"error": "Device key revoked", "nextReportAfterSec": 3600, "stop": False}


@pytest.fixture
async def island(station):
    """Paired with the cloud, and the cloud copy is off: no poll and no upload.
    Another inverter of it is read over the LAN."""
    client, hass = station.client, station.hass
    client.report_island_status = AsyncMock(return_value=(200, {"accepted": 1}))
    client.get_island_outage_schedule = AsyncMock(side_effect=OSError("offline"))
    client.get_register_spec = AsyncMock(return_value=None)
    station.keys = SvitgridKeystore(hass)
    await station.keys.save(
        api_key="k", public_key_hex="04" + "b" * 128, private_key_pem="pem",
        signing_key_id="s", trusted_key_ids=[], trusted_public_keys_hex={},
    )  # fmt: skip
    await station.keys.async_add_island_key("phone-1", "i" * 43, label="p", paired_at="2026")
    station.lan_reads = []

    async def read_over_lan(**kw):
        station.lan_reads.append(kw["inverter_id"])
        await asyncio.Event().wait()

    async def make(stick, **data):
        made = station.entry(stick, cloud_ingest_enabled=False, **data)
        deye = {
            **made.data["inverters"][0],
            "inverter_id": "deye",
            "harvest_config": {
                "protocol": "solarman_v5", "ip": "127.0.0.1", "port": 1, "slave_id": 1,
                "model_id": "deye_sg04lp3", "logger_serial": "1234567890",
            },
        }  # fmt: skip
        hass.config_entries.async_update_entry(
            made, data={**made.data, "inverters": [*made.data["inverters"], deye]}
        )
        return made

    station.island = make
    with (
        patch(ROOT + "run_direct_harvest_loop", read_over_lan),
        patch(ROOT + "run_settings_sync_loop", AsyncMock()),  # it would dial the Deye
        patch(ROOT + "island_report.build_report", AsyncMock(return_value=[{"inverterId": "x"}])),
    ):
        yield station


def _refused_report(client):
    client.report_island_status.return_value = (410, REFUSAL)


def _refused_schedule(client):
    client.report_island_status.return_value = (200, {"nextReportAfterSec": 3600, "stop": True})
    client.get_island_outage_schedule.side_effect = DeviceEvicted("Device key revoked")


@pytest.mark.parametrize("stick", [ANENJI, ANERN], ids=["anenji", "anern"])
@pytest.mark.parametrize("refuse", [_refused_report, _refused_schedule])
async def test_a_true_island_whose_key_is_revoked_lets_its_stick_go(island, stick, refuse):
    reloaded = island.reload_for_real()
    refuse(island.client)
    entry = await island.island(stick)
    await island.start(entry)
    await until(lambda: reloaded == ["e1"] and entry.entry_id in island.hass.data[DOMAIN])
    await until(lambda: "sticks_closed" in island.state(entry))
    assert island.hub(entry) is None and not await island.is_called()
    # The rest of the island goes on.
    state = island.state(entry)
    assert island.lan_reads == ["deye", "deye"] and state["lifecycle"].active
    assert set(await island.keys.async_get_island_keys()) == {"i" * 43}
    assert state["scheduler_task"] is not None and not state["scheduler_task"].done()
    assert "re-pair" in state["activity"].diagnostics_line()
    # Also after a restart, and the cloud is not asked any more.
    island.client.report_island_status.reset_mock()
    island.client.get_island_outage_schedule.reset_mock()
    await async_unload_entry(island.hass, entry)
    assert await island.start(entry) is None and not await island.is_called()
    island.client.report_island_status.assert_not_called()
    island.client.get_island_outage_schedule.assert_not_called()
    assert reloaded == ["e1"]


@pytest.mark.parametrize("failed_saves", [0, 1])
async def test_an_island_lets_its_stick_go_once_the_refusal_is_saved(island, failed_saves):
    """Both loops hear the refusal. A failed save is tried again by whichever
    loop comes next, and there is one reload."""
    reloaded = island.reload_for_real()
    _refused_report(island.client)
    island.client.get_island_outage_schedule.side_effect = DeviceEvicted("Device key revoked")
    entry = await island.island(ANENJI)
    save, tries = ReadingStore.note_key_revoked, []

    async def full_disk(store):
        tries.append(1)
        if len(tries) <= failed_saves:
            raise OSError("no space left on device")
        await asyncio.sleep(0.05)  # the other loop hears of it meanwhile
        await save(store)

    with patch.object(ReadingStore, "note_key_revoked", full_disk):
        await island.start(entry)
        await until(lambda: "sticks_closed" in island.hass.data[DOMAIN].get(entry.entry_id, {}))
        await asyncio.sleep(0.1)
    assert reloaded == ["e1"] and len(tries) == 2
    assert island.hub(entry) is None and not await island.is_called()


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
async def test_another_answer_leaves_a_true_island_alone(island, status):
    reloaded = island.reload_for_real()
    island.client.report_island_status.return_value = (status, REFUSAL)
    entry = await island.island(ANENJI)
    hub = await island.start(entry)
    await until(lambda: island.client.report_island_status.await_count)
    await asyncio.sleep(0.05)
    assert island.hub(entry) is hub and reloaded == [] and await island.is_called()


async def test_an_island_without_a_cloud_pairing_is_never_asked(island):
    _refused_report(island.client)
    entry = await island.island(ANENJI, local_only=True, api_key=None)
    hub = await island.start(entry)
    await asyncio.sleep(0.05)
    assert island.hub(entry) is hub and await island.is_called()
    island.client.report_island_status.assert_not_called()
    island.client.get_island_outage_schedule.assert_not_called()


async def test_a_new_pairing_of_a_closed_island_reads_the_stick(island):
    """Its device is another one, so the old answer does not count for it."""
    island.reload_for_real()
    _refused_report(island.client)
    old = await island.island(ANENJI)
    await island.start(old)
    await until(lambda: island.hub(old) is None and old.entry_id in island.hass.data[DOMAIN])
    await until(lambda: "sticks_closed" in island.state(old))
    island.client.report_island_status.return_value = (200, {"accepted": 1})
    new = await island.island(ANENJI, device="ed-2", entry_id="e2", api_key="new-key")
    assert await island.start(new) is not None
    assert await island.is_called()


def _cloud_lists(island, *inverter_ids):
    answer = {"region": None, "group": None, "factual": [], "inverterIds": list(inverter_ids)}
    island.client.get_island_outage_schedule.side_effect = None
    island.client.get_island_outage_schedule.return_value = answer


@pytest.mark.parametrize("stick", [ANENJI, ANERN], ids=["anenji", "anern"])
async def test_a_true_island_lets_the_stick_of_a_deleted_inverter_go(island, stick):
    """It polls no command, so it hears it in the list of its inverters."""
    reloaded = island.reload_for_real()
    entry = await island.island(stick)
    gone = entry.data["inverters"][0]["inverter_id"]
    _cloud_lists(island, gone, "deye")
    asked = island.client.get_island_outage_schedule
    with patch(ROOT + "outage_schedule.FETCH_INTERVAL_S", 0.05):
        hub = await island.start(entry)
        await until(lambda: asked.await_count >= 3)
        assert island.hub(entry) is hub and await island.is_called()
        _cloud_lists(island, "deye")
        await until(lambda: reloaded and entry.entry_id in island.hass.data[DOMAIN])
        await asyncio.sleep(0.2)
    assert reloaded == ["e1"] and [i["inverter_id"] for i in entry.data["inverters"]] == ["deye"]
    assert island.hub(entry) is None and not await island.is_called()
    assert island.lan_reads == ["deye", "deye"] and island.state(entry)["lifecycle"].active


async def test_a_deleted_lan_inverter_stays_on_a_true_island(island):
    reloaded = island.reload_for_real()
    entry = await island.island(ANENJI)
    stick = entry.data["inverters"][0]["inverter_id"]
    asked = island.client.get_island_outage_schedule
    _cloud_lists(island, stick, "deye")
    with patch(ROOT + "outage_schedule.FETCH_INTERVAL_S", 0.05):
        await island.start(entry)
        await until(lambda: asked.await_count >= 2)
        _cloud_lists(island, stick)
        seen = asked.await_count
        await until(lambda: asked.await_count >= seen + 4)
    assert reloaded == [] and len(entry.data["inverters"]) == 2


async def test_a_true_island_without_a_stick_stays_as_it_is(island):
    reloaded = island.reload_for_real()
    _refused_report(island.client)
    entry = await island.island(ANENJI)
    deye = entry.data["inverters"][1]
    island.hass.config_entries.async_update_entry(entry, data={**entry.data, "inverters": [deye]})
    await island.start(entry)
    await until(lambda: island.client.report_island_status.await_count)
    await asyncio.sleep(0.05)
    assert reloaded == [] and island.lan_reads == ["deye"]
    assert "re-pair" not in island.state(entry)["activity"].diagnostics_line()


async def test_a_closed_island_gives_back_the_value_that_it_owes(island):
    """Its hub is for that alone, and a second closed island gets no hold."""
    reloaded = island.reload_for_real()
    store = pi30_hold_store(island.hass)
    hold = Hold("cmd-1", 2**42, {"maxChargeCurrent": Row(60, (80,))})
    entry = await island.island(ANERN)
    neighbour = await island.island(ANENJI, device="ed-9", entry_id="e9", inverter_id="other")
    await island.start(entry)
    await store.save("ha-xyz", "max_charge_current", hold, ())
    await island.start(neighbour)
    for one in (entry, neighbour):
        await island.state(one)["store"].note_key_revoked()
    for one in (neighbour, entry):
        await island.hass.config_entries.async_reload(one.entry_id)
    await asyncio.sleep(0.3)
    assert reloaded == ["e9", "e1"], "they do not reload each other"
    assert island.hub(entry) is None, "no form or loop may use it"
    assert island.state(entry)["sticks"] is not None and await island.is_called()
    (held,) = (await store.open_holds())["ha-xyz"].values()
    assert held.reached, "it is due now, not when the event ends"


async def test_a_deleted_inverter_of_a_true_island_gives_its_value_back_first(island):
    """While the hub still runs. A stick that is away gets it later, for that alone."""
    reloaded = island.reload_for_real()
    store = pi30_hold_store(island.hass)
    hold = Hold("cmd-1", 2**42, {"maxChargeCurrent": Row(60, (80,))})
    entry = await island.island(ANERN)
    _cloud_lists(island, "ha-xyz", "deye")
    tried = []

    async def give_back(executor):
        tried.append((executor.inverter_id, island.hub_runs()))

    with (
        patch(ROOT + "outage_schedule.FETCH_INTERVAL_S", 0.05),
        patch(ROOT + "executors.pi30_rule_executor.Pi30RuleExecutor.give_back", give_back),
    ):
        hub = await island.start(entry)
        island.hub_runs = lambda: hub._server is not None
        await store.save("ha-xyz", "max_charge_current", hold, ())
        asked = island.client.get_island_outage_schedule
        await until(lambda: asked.await_count >= 2)
        _cloud_lists(island, "deye")
        await until(lambda: reloaded and entry.entry_id in island.hass.data[DOMAIN])
        await asyncio.sleep(0.2)
    assert tried[0] == ("ha-xyz", True)
    assert reloaded == ["e1"] and [i["inverter_id"] for i in entry.data["inverters"]] == ["deye"]
    assert "ha-xyz" not in island.state(entry)["readings_tasks"], "it is not read any more"
    assert "ha-xyz" in await store.open_holds() and await island.is_called()
