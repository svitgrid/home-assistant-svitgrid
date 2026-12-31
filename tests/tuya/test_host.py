"""The Tuya socket host (svitgrid D-4127): a port of the phone loop's tests
(apps/mobile/test/features/smart_devices/tuya/tuya_socket_loop_test.dart).
The keys are fakes, never real ones."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from custom_components.svitgrid.tuya.errors import (
    TuyaKeyRefusedError,
    TuyaTimeoutError,
    TuyaUnreachableError,
)
from custom_components.svitgrid.tuya.host import TuyaCommandFailure, TuyaDps, TuyaHost

FAKE_KEY = "k" * 16
OTHER_KEY = "j" * 16
TUYA_ID = "bf00000000000000000001"


class _Version:
    def __init__(self, label: str) -> None:
        self.label = label


class FakeLink:
    def __init__(self, dps: dict[str, Any], version: str = "3.5") -> None:
        self.dps = dps
        self.version = _Version(version)
        self.switches: list[bool] = []
        self.closed = False
        self.fail_status = False
        self._listeners: list = []

    @property
    def is_closed(self) -> bool:
        return self.closed

    async def status(self) -> dict[str, Any]:
        if self.fail_status:
            raise TuyaTimeoutError("silent")
        return self.dps

    async def set_switch(self, on: bool) -> None:
        self.switches.append(on)
        self.dps = {**self.dps, "1": on}

    def add_push_listener(self, cb):
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    def push(self, dps: dict[str, Any]) -> None:
        for cb in list(self._listeners):
            cb(dps)

    async def close(self) -> None:
        self.closed = True


class FakeNet:
    def __init__(self) -> None:
        self.by_ip: dict[str, Any] = {}
        self.connects: list[str] = []
        self.versions: list[str | None] = []
        self.broadcast_ip: str | None = None
        self.discovers = 0

    async def connect(self, ip: str, device_id: str, local_key: str, version: str | None):
        self.connects.append(ip)
        self.versions.append(version)
        f = self.by_ip.get(ip)
        if f is None:
            raise TuyaUnreachableError(f"{ip}: refused")
        r = f(local_key)
        if isinstance(r, Exception):
            raise r
        return r

    async def discover(self, device_id: str, wait: float) -> str | None:
        self.discovers += 1
        return self.broadcast_ip


class MemStore:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data
        self.saves = 0

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data
        self.saves += 1


ENTRY = {"id": "sd1", "tuyaDeviceId": TUYA_ID, "ip": "192.168.1.47", "protocolVersion": "3.5"}


def make(
    net: FakeNet,
    store: MemStore | None = None,
    key: str = FAKE_KEY,
    *,
    history_store: MemStore | None = None,
    tz: str | None = None,
):
    posted: list[list[dict[str, Any]]] = []
    fetches: list[str] = []
    clock = {"t": datetime(2026, 12, 22, 12, tzinfo=UTC)}
    served = {"key": key}

    async def fetch_key(sid: str):
        fetches.append(sid)
        return {"tuyaDeviceId": TUYA_ID, "localKey": served["key"], "protocolVersion": "3.5"}

    async def post(readings):
        posted.append(readings)

    host = TuyaHost(
        store=store or MemStore(),
        fetch_key=fetch_key,
        post_readings=post,
        connect=net.connect,
        discover=net.discover,
        now=lambda: clock["t"],
        history_store=history_store,
        tz=tz,
    )
    return host, posted, fetches, clock, served


async def test_fetches_the_key_once_keeps_it_reads_and_posts():
    net = FakeNet()
    link = FakeLink({"1": True, "18": 52, "19": 125, "20": 2301})
    net.by_ip["192.168.1.47"] = lambda _k: link
    store = MemStore()
    host, posted, fetches, clock, _ = make(net, store)
    await host.apply_config([ENTRY])
    await host.tick()
    assert fetches == ["sd1"]
    r = posted[-1][0]
    assert r["smartDeviceId"] == "sd1"
    assert r["reachable"] is True and r["on"] is True
    assert r["powerW"] == 12.5 and r["voltageV"] == 230.1 and r["currentMa"] == 52
    assert r["ip"] == "192.168.1.47" and r["protocolVersion"] == "3.5"
    clock["t"] += timedelta(seconds=30)
    await host.tick()
    assert fetches == ["sd1"], "the key is kept"
    assert len(net.connects) == 1, "the connection stays open"
    assert abs(posted[-1][0]["energyWh"] - 12.5 * 30 / 3600) < 1e-9
    # The key and the counter survive a restart: an island has no cloud.
    assert store.data["keys"]["sd1"]["localKey"] == FAKE_KEY
    assert abs(store.data["energy"]["sd1"] - 12.5 * 30 / 3600) < 1e-9


async def test_a_restarted_host_uses_the_stored_key_and_list_with_no_cloud():
    net = FakeNet()
    net.by_ip["192.168.1.47"] = lambda _k: FakeLink({"1": False})
    store = MemStore(
        {
            "sockets": [ENTRY],
            "keys": {"sd1": {"tuyaDeviceId": TUYA_ID, "localKey": FAKE_KEY}},
            "energy": {},
        }
    )
    host, posted, fetches, _, _ = make(net, store)
    await host.load()
    await host.tick()
    assert fetches == []
    assert posted[-1][0]["reachable"] is True


async def test_posts_the_version_a_3_3_socket_speaks():
    net = FakeNet()
    net.by_ip["192.168.1.47"] = lambda _k: FakeLink({"1": False}, version="3.3")
    host, posted, _, _, _ = make(net)
    await host.apply_config([{**ENTRY, "protocolVersion": None}])
    await host.tick()
    assert posted[-1][0]["protocolVersion"] == "3.3"


async def test_a_new_address_is_found_by_the_broadcast_and_posted():
    net = FakeNet()
    net.broadcast_ip = "192.168.1.52"
    net.by_ip["192.168.1.52"] = lambda _k: FakeLink({"1": True})
    host, posted, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    assert net.discovers == 1
    assert posted[-1][0]["ip"] == "192.168.1.52"


async def test_silence_everywhere_reports_unreachable_not_key_refused():
    net = FakeNet()
    host, posted, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    assert posted[-1][0]["reachable"] is False
    assert host.state_of("sd1") == "not_found"


async def test_a_refusal_after_this_socket_broadcast_fetches_the_key_once_more():
    net = FakeNet()
    net.broadcast_ip = "192.168.1.47"
    net.by_ip["192.168.1.47"] = lambda k: (
        FakeLink({"1": True}) if k == OTHER_KEY else TuyaKeyRefusedError("no")
    )
    host, posted, fetches, _, served = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    # The first key was refused at the known address (proves nothing), then
    # at the broadcast address; the host fetched a fresh key.
    assert posted[-1][0]["reachable"] is False
    served["key"] = OTHER_KEY
    host._sessions["sd1"].key_refused_at = None
    host._sessions["sd1"].state = "connecting"
    await host.tick()
    assert fetches.count("sd1") >= 2
    assert posted[-1][0]["reachable"] is True


async def test_a_key_refused_twice_is_reported_and_not_retried_at_once():
    net = FakeNet()
    net.broadcast_ip = "192.168.1.47"
    net.by_ip["192.168.1.47"] = lambda _k: TuyaKeyRefusedError("no")
    host, _, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    assert host.state_of("sd1") == "key_refused"
    connects = len(net.connects)
    await host.tick()
    assert len(net.connects) == connects


async def test_set_state_switches_the_socket_and_returns_the_ack_result():
    net = FakeNet()
    link = FakeLink({"1": False})
    net.by_ip["192.168.1.47"] = lambda _k: link
    host, posted, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    assert await host.execute_set_state("sd1", True) == {"on": True}
    assert link.switches == [True]
    await asyncio.sleep(0)
    assert posted[-1][0]["on"] is True


async def test_set_state_on_a_socket_not_found_fails_with_its_reason():
    net = FakeNet()
    host, _, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    try:
        await host.execute_set_state("sd1", True)
    except TuyaCommandFailure as e:
        assert e.reason == "socket_not_found"
    else:
        raise AssertionError("expected a failure")


async def test_set_state_for_a_socket_this_host_does_not_serve_fails():
    host, _, _, _, _ = make(FakeNet())
    await host.apply_config([])
    try:
        await host.execute_set_state("sd1", True)
    except TuyaCommandFailure as e:
        assert e.reason == "unknown_socket"
    else:
        raise AssertionError("expected a failure")


async def test_a_push_from_the_button_is_posted_at_once():
    net = FakeNet()
    link = FakeLink({"1": False})
    net.by_ip["192.168.1.47"] = lambda _k: link
    host, posted, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    before = len(posted)
    link.push({"1": True})
    await asyncio.sleep(0)
    assert len(posted) == before + 1
    assert posted[-1][0]["on"] is True


async def test_a_broken_connection_reconnects_in_the_same_pass():
    net = FakeNet()
    first = FakeLink({"1": True})
    second = FakeLink({"1": True})
    links = [first, second]
    net.by_ip["192.168.1.47"] = lambda _k: links.pop(0)
    host, posted, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    first.fail_status = True
    await host.tick()
    assert first.closed
    assert posted[-1][0]["reachable"] is True


async def test_a_socket_dropped_from_the_config_is_let_go_and_its_key_forgotten():
    net = FakeNet()
    link = FakeLink({"1": True})
    net.by_ip["192.168.1.47"] = lambda _k: link
    store = MemStore()
    host, _, _, _, _ = make(net, store)
    await host.apply_config([ENTRY])
    await host.tick()
    await host.apply_config([])
    assert link.closed
    assert host.served_ids == []
    assert store.data["keys"] == {}


async def test_stop_closes_the_connections():
    net = FakeNet()
    link = FakeLink({"1": True})
    net.by_ip["192.168.1.47"] = lambda _k: link
    host, _, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    await host.stop()
    assert link.closed


def test_dps_scales_and_ignores_wrong_types():
    d = TuyaDps.parse({"1": True, "18": 52, "19": 125, "20": 2301})
    assert (d.on, d.power_w, d.voltage_v, d.current_ma) == (True, 12.5, 230.1, 52)
    bad = TuyaDps.parse({"1": "on", "19": True})
    assert bad.on is None and bad.power_w is None


# --- On an island the app reads the sockets from the host (D-4127) ---


async def test_keeps_the_socket_name_from_the_config_and_through_a_restart():
    net = FakeNet()
    store = MemStore()
    host, _, _, _, _ = make(net, store)
    await host.apply_config([{**ENTRY, "name": "Бойлер"}])
    assert host.snapshot("sd1")["name"] == "Бойлер"
    # An API that sends no name yet keeps the name already known.
    await host.apply_config([ENTRY])
    assert host.snapshot("sd1")["name"] == "Бойлер"
    assert store.data["sockets"][0]["name"] == "Бойлер"

    again, _, _, _, _ = make(FakeNet(), MemStore(store.data))
    await again.load()
    assert again.snapshot("sd1")["name"] == "Бойлер"


async def test_a_snapshot_carries_the_live_state_and_never_the_key():
    net = FakeNet()
    net.by_ip["192.168.1.47"] = lambda _k: FakeLink({"1": True, "18": 520, "19": 1250, "20": 2301})
    host, _, _, clock, _ = make(net)
    await host.apply_config([{**ENTRY, "name": "Бойлер"}])
    assert host.snapshot("sd1")["reachable"] is None, "not read yet"
    await host.tick()

    snap = host.snapshot("sd1")
    assert snap == {
        "id": "sd1",
        "name": "Бойлер",
        "tuyaDeviceId": TUYA_ID,
        "ip": "192.168.1.47",
        "protocolVersion": "3.5",
        "reachable": True,
        "lastSeen": clock["t"],
        "on": True,
        "powerW": 125.0,
        "voltageV": 230.1,
        "currentA": 0.52,
        "powerAt": clock["t"],
        "todayEnergyKwh": 0.0,
    }
    assert FAKE_KEY not in repr(host.snapshots())
    assert host.snapshot("nope") is None


async def test_an_unreachable_socket_keeps_its_last_seen_time():
    net = FakeNet()
    link = FakeLink({"1": True})
    net.by_ip["192.168.1.47"] = lambda _k: link
    host, _, _, clock, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    seen = clock["t"]
    net.by_ip.clear()
    link.closed = True
    clock["t"] += timedelta(minutes=1)
    await host.tick()
    snap = host.snapshot("sd1")
    assert snap["reachable"] is False
    assert snap["lastSeen"] == seen


async def test_today_energy_restarts_at_local_midnight_in_the_station_zone():
    net = FakeNet()
    link = FakeLink({"1": True, "19": 10000})
    net.by_ip["192.168.1.47"] = lambda _k: link
    store = MemStore()
    host, _, _, clock, _ = make(net, store, tz="Europe/Kyiv")
    # 21:30 UTC is 23:30 in Kyiv.
    clock["t"] = datetime(2026, 12, 22, 21, 30, tzinfo=UTC)
    await host.apply_config([ENTRY])
    await host.tick()
    clock["t"] += timedelta(minutes=6)
    await host.tick()
    assert abs(host.snapshot("sd1")["todayEnergyKwh"] - 0.1) < 1e-9

    # 22:06 UTC is 00:06 the next day in Kyiv: the day starts from zero.
    clock["t"] = datetime(2026, 12, 22, 22, 6, tzinfo=UTC)
    await host.tick()
    assert host.snapshot("sd1")["todayEnergyKwh"] == 0.0
    clock["t"] += timedelta(minutes=3)
    await host.tick()
    assert abs(host.snapshot("sd1")["todayEnergyKwh"] - 0.05) < 1e-9

    # The day's start survives a restart.
    again, _, _, clock2, _ = make(FakeNet(), MemStore(store.data), tz="Europe/Kyiv")
    clock2["t"] = clock["t"]
    await again.load()
    assert abs(again.snapshot("sd1")["todayEnergyKwh"] - 0.05) < 1e-9
    # A day with no power read yet reads zero.
    clock2["t"] += timedelta(days=1)
    assert again.snapshot("sd1")["todayEnergyKwh"] == 0.0


async def test_a_socket_that_reports_no_power_has_no_today_energy():
    net = FakeNet()
    net.by_ip["192.168.1.47"] = lambda _k: FakeLink({"1": True})
    host, _, _, _, _ = make(net)
    await host.apply_config([ENTRY])
    await host.tick()
    assert host.snapshot("sd1")["todayEnergyKwh"] is None
    assert host.snapshot("sd1")["powerW"] is None


async def test_keeps_five_minute_readings_from_reads_and_pushes():
    net = FakeNet()
    link = FakeLink({"1": True, "18": 1000, "19": 2000, "20": 2300})
    net.by_ip["192.168.1.47"] = lambda _k: link
    history_store = MemStore()
    host, _, _, clock, _ = make(net, history_store=history_store)
    start = clock["t"]
    await host.apply_config([ENTRY])
    await host.tick()
    clock["t"] += timedelta(minutes=1)
    link.push({"19": 1000})
    clock["t"] += timedelta(minutes=5)
    await host.tick()

    points = host.readings("sd1", start, clock["t"] + timedelta(minutes=5))
    assert points[0] == {"at": start, "power": 150.0, "voltage": 230.0, "current": 1.0}
    assert points[1]["at"] == start + timedelta(minutes=5)
    assert host.readings("nope", start, clock["t"]) is None
    # A closed slot is saved, so the chart survives a restart.
    assert history_store.saves >= 1
    again, _, _, _, _ = make(FakeNet(), MemStore({"sockets": [ENTRY]}), history_store=history_store)
    await again.load()
    assert again.readings("sd1", start, start + timedelta(minutes=5))[0]["power"] == 150.0


async def test_a_socket_dropped_from_the_config_loses_its_readings():
    net = FakeNet()
    net.by_ip["192.168.1.47"] = lambda _k: FakeLink({"1": True, "19": 100})
    host, _, _, clock, _ = make(net, history_store=MemStore())
    start = clock["t"]
    await host.apply_config([ENTRY])
    await host.tick()
    await host.apply_config([])
    await host.apply_config([ENTRY])
    assert host.readings("sd1", start, start + timedelta(hours=1)) == []


CLAMP = {**ENTRY, "id": "m1", "kind": "meter", "name": "Щиток"}


async def test_a_clamp_posts_its_raw_numbers_and_merges_a_partial_push():
    net = FakeNet()
    link = FakeLink({"103": 100, "113": 200, "131": 1000, "9": "x"})
    net.by_ip["192.168.1.47"] = lambda _k: link
    store = MemStore()
    host, posted, _, clock, _ = make(net, store)
    await host.apply_config([CLAMP])
    await host.tick()
    first = posted[-1][0]
    assert first["meterDps"] == {"103": 100, "113": 200, "131": 1000}
    assert first["reachable"] is True
    assert "on" not in first and "energyWh" not in first

    clock["t"] += timedelta(minutes=1)
    link.push({"103": 150, "131": 1010})
    link.dps = {}
    await host.tick()
    assert posted[-1][0]["meterDps"] == {"103": 150, "113": 200, "131": 1010}
    snap = host.snapshot("m1")
    assert snap["meter"]["powerW"] == 350
    assert snap["meter"]["consumedTodayWh"] == 100
    assert host.readings("m1", clock["t"] - timedelta(hours=1), clock["t"])[0]["power"] == 333.3

    # The day's energy survives a restart of Home Assistant.
    again, _, _, _, _ = make(FakeNet(), MemStore(store.data))
    await again.load()
    assert again.snapshot("m1")["meter"]["consumedTodayWh"] == 100


async def test_a_clamp_that_broke_off_is_unreachable_and_starts_with_new_values():
    net = FakeNet()
    link = FakeLink({"103": 100, "113": 200})
    net.by_ip["192.168.1.47"] = lambda _k: link
    host, posted, _, clock, _ = make(net)
    await host.apply_config([CLAMP])
    await host.tick()
    link.fail_status = True
    net.by_ip.clear()
    clock["t"] += timedelta(minutes=1)
    await host.tick()
    assert posted[-1][0]["reachable"] is False
    assert "meterDps" not in posted[-1][0]
    net.by_ip["192.168.1.47"] = lambda _k: FakeLink({"103": 5})
    clock["t"] += timedelta(minutes=1)
    await host.tick()
    assert posted[-1][0]["meterDps"] == {"103": 5}


async def test_a_clamp_is_never_switched():
    net = FakeNet()
    link = FakeLink({"103": 100})
    net.by_ip["192.168.1.47"] = lambda _k: link
    host, _, _, _, _ = make(net)
    await host.apply_config([CLAMP])
    try:
        await host.execute_set_state("m1", True)
        raise AssertionError("a clamp was switched")
    except TuyaCommandFailure as err:
        assert err.reason == "unknown_socket"
    assert link.switches == []
