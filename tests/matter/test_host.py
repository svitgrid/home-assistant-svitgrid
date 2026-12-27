"""The Matter socket host, against a fake of Home Assistant's integration.
The setup code is the Matter SDK's published example, never a real one."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.svitgrid.matter.adapter import CommissionedNode, MatterFailure
from custom_components.svitgrid.matter.host import MatterHost

CODE = "34970112332"
ENTRY = {"id": "sd1", "nodeId": "12", "endpoint": 1, "powerEndpoint": 2}
PAIRING = {"pairingId": "p1"}


class FakeNode:
    def __init__(self, values: dict[str, Any], available: bool = True) -> None:
        self.values = values
        self.available = available

    def has(self, endpoint: int, cluster: int, attribute: int) -> bool:
        return f"{endpoint}/{cluster}/{attribute}" in self.values

    def value(self, endpoint: int, cluster: int, attribute: int) -> Any:
        return self.values.get(f"{endpoint}/{cluster}/{attribute}")


class FakeAdapter:
    def __init__(self) -> None:
        self.is_ready = True
        self.nodes: dict[int, FakeNode] = {}
        self.codes: list[str] = []
        self.commissioned: CommissionedNode | Exception = CommissionedNode(
            12, {"1/6/0": True, "2/144/8": 0, "0/40/2": 4447, "0/40/4": 9}
        )
        self.release = asyncio.Event()
        self.release.set()
        self.switches: list[tuple[int, int, bool]] = []
        self.switch_error: Exception | None = None
        self.watched: set[tuple[int, int]] = set()
        self.on_change = None

    def ready(self) -> bool:
        return self.is_ready

    async def commission(self, code: str) -> CommissionedNode:
        self.codes.append(code)
        await self.release.wait()
        if isinstance(self.commissioned, Exception):
            raise self.commissioned
        return self.commissioned

    def node(self, node_id: int) -> FakeNode | None:
        return self.nodes.get(node_id) if self.is_ready else None

    async def switch(self, node_id: int, endpoint: int, on: bool) -> None:
        self.switches.append((node_id, endpoint, on))
        if self.switch_error is not None:
            raise self.switch_error

    def watch(self, sockets, on_change) -> None:
        self.watched = set(sockets)
        self.on_change = on_change

    def unwatch(self) -> None:
        self.watched = set()


class MemStore:
    """Keeps a copy, as a file does."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data

    async def async_load(self):
        return copy.deepcopy(self.data)

    async def async_save(self, data):
        self.data = json.loads(json.dumps(data))


class Rig:
    def __init__(self, store: MemStore | None = None) -> None:
        self.adapter = FakeAdapter()
        self.store = store or MemStore()
        self.posted: list[list[dict[str, Any]]] = []
        self.fetches: list[str] = []
        self.code_answers: list[Any] = []
        self.results: list[tuple[str, dict[str, Any]]] = []
        self.result_answers: list[Any] = []
        self.now = datetime(2026, 12, 24, 12, tzinfo=UTC)
        self.host = MatterHost(
            store=self.store,
            adapter=self.adapter,
            fetch_code=self._fetch,
            post_result=self._result,
            post_readings=self._post,
            retry_delay=0,
            now=lambda: self.now,
        )

    async def _fetch(self, pairing_id: str):
        self.fetches.append(pairing_id)
        answer = self.code_answers.pop(0) if self.code_answers else (200, CODE)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _result(self, pairing_id: str, result: dict[str, Any]) -> int:
        self.results.append((pairing_id, result))
        answer = self.result_answers.pop(0) if self.result_answers else 200
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _post(self, readings) -> None:
        self.posted.append(readings)

    async def settle(self) -> None:
        """Runs the host's background tasks until they end or wait."""
        for _ in range(50):
            await asyncio.sleep(0)


def metered(on: bool = True, power: Any = 12_500, **more: Any) -> FakeNode:
    return FakeNode({"1/6/0": on, "2/144/4": 230_100, "2/144/5": 52, "2/144/8": power, **more})


# Readings


async def test_reads_the_sockets_and_posts_them():
    rig = Rig()
    rig.adapter.nodes[12] = metered()
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    assert rig.posted == [
        [
            {
                "smartDeviceId": "sd1",
                "on": True,
                "at": "2026-12-24T12:00:00.000Z",
                "reachable": True,
                "powerW": 12.5,
                "voltageV": 230.1,
                "currentMa": 52,
                "energyWh": 0,
            }
        ]
    ]


async def test_counts_energy_from_power_and_keeps_the_count_over_a_restart():
    rig = Rig()
    rig.adapter.nodes[12] = metered()
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    rig.now += timedelta(minutes=6)
    await rig.host.tick()
    assert rig.posted[-1][0]["energyWh"] == pytest.approx(1.25)

    again = Rig(rig.store)
    again.adapter.nodes[12] = metered()
    await again.host.load()
    await again.host.tick()
    assert again.host.served_ids == ["sd1"]
    assert again.posted[-1][0]["energyWh"] == pytest.approx(1.25)


async def test_the_sockets_own_energy_count_wins():
    rig = Rig()
    rig.adapter.nodes[12] = metered(**{"2/145/1": SimpleNamespace(energy=5_000_000)})
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    assert rig.posted[-1][0]["energyWh"] == 5000


async def test_a_null_energy_count_is_absent_and_not_replaced_by_ours():
    rig = Rig()
    rig.adapter.nodes[12] = metered(**{"2/145/1": None})
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    assert "energyWh" not in rig.posted[-1][0]


async def test_null_power_is_left_out_of_the_reading():
    rig = Rig()
    rig.adapter.nodes[12] = metered(power=None)
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    reading = rig.posted[-1][0]
    assert reading["reachable"] is True
    assert "powerW" not in reading and "energyWh" not in reading


async def test_time_away_adds_no_energy_and_keeps_the_last_state():
    rig = Rig()
    node = rig.adapter.nodes[12] = metered()
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    node.available = False
    rig.now += timedelta(minutes=2)
    await rig.host.tick()
    away = rig.posted[-1][0]
    assert away["reachable"] is False and away["on"] is True
    assert "powerW" not in away and "energyWh" not in away
    node.available = True
    rig.now += timedelta(minutes=2)
    await rig.host.tick()
    assert rig.posted[-1][0]["energyWh"] == 0


@pytest.mark.parametrize("why", ["not loaded", "removed by the user", "no such endpoint"])
async def test_a_socket_it_cannot_read_is_unreachable(why):
    rig = Rig()
    if why == "not loaded":
        rig.adapter.nodes[12] = metered()
        rig.adapter.is_ready = False
    elif why == "no such endpoint":
        rig.adapter.nodes[12] = FakeNode({"3/6/0": True})
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    assert rig.posted[-1][0]["reachable"] is False


async def test_a_failed_post_does_not_stop_the_next_pass():
    rig = Rig()
    rig.adapter.nodes[12] = metered()
    posts = []

    async def post(readings):
        posts.append(readings)
        if len(posts) == 1:
            raise OSError("no network")

    rig.host._post_readings = post
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    await rig.host.tick()
    assert len(posts) == 2


async def test_a_switch_by_someone_else_is_posted_at_once():
    rig = Rig()
    node = rig.adapter.nodes[12] = metered(on=False)
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    assert rig.adapter.watched == {(12, 1)}
    rig.posted.clear()
    node.values["1/6/0"] = True
    rig.adapter.on_change(12, 1)
    rig.adapter.on_change(12, 1)
    await rig.settle()
    assert [r[0]["on"] for r in rig.posted] == [True], "once, and only for a change"


# The socket list


async def test_a_socket_that_leaves_the_list_is_only_no_longer_served():
    """The adapter offers no way to remove a node, so a list emptied by an
    error can't unpair a home. The energy count survives it too."""
    rig = Rig()
    rig.adapter.nodes[12] = metered()
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    rig.now += timedelta(minutes=6)
    await rig.host.tick()
    await rig.host.apply_config(None)
    assert rig.host.served_ids == [] and rig.adapter.watched == set()
    assert rig.store.data["sockets"] == []
    await rig.host.apply_config([ENTRY])
    await rig.host.tick()
    assert rig.posted[-1][0]["energyWh"] == pytest.approx(1.25)


async def test_skips_entries_it_cannot_serve():
    rig = Rig()
    bad = [
        None,
        {"id": "a"},
        {**ENTRY, "nodeId": "00AB"},
        {**ENTRY, "nodeId": 12},
        {**ENTRY, "endpoint": None},
        {**ENTRY, "id": ""},
    ]
    await rig.host.apply_config([*bad, {**ENTRY, "powerEndpoint": None}])
    assert rig.host.served_ids == ["sd1"]


async def test_the_loop_reads_at_once_and_stops():
    rig = Rig()
    rig.adapter.nodes[12] = metered()
    await rig.host.apply_config([ENTRY])
    rig.host.start()
    await rig.settle()
    assert len(rig.posted) == 1
    await rig.host.stop()
    assert rig.adapter.watched == set()


# set_state


async def test_switches_the_socket_and_posts_at_once():
    rig = Rig()
    rig.adapter.nodes[12] = metered(on=False)
    await rig.host.apply_config([ENTRY])
    assert await rig.host.execute_set_state("sd1", True) == {"on": True}
    await rig.settle()
    assert rig.adapter.switches == [(12, 1, True)]
    assert [r[0]["on"] for r in rig.posted] == [True]
    # The subscription then brings the same state: nothing new to post.
    rig.adapter.nodes[12].values["1/6/0"] = True
    rig.adapter.on_change(12, 1)
    await rig.settle()
    assert len(rig.posted) == 1


async def test_a_socket_not_on_the_list_is_unknown():
    rig = Rig()
    with pytest.raises(MatterFailure) as err:
        await rig.host.execute_set_state("other", True)
    assert err.value.reason == "unknown_socket"
    assert rig.adapter.switches == []


async def test_a_failed_switch_posts_nothing():
    rig = Rig()
    rig.adapter.nodes[12] = metered()
    rig.adapter.switch_error = MatterFailure("socket_timeout")
    await rig.host.apply_config([ENTRY])
    with pytest.raises(MatterFailure) as err:
        await rig.host.execute_set_state("sd1", False)
    await rig.settle()
    assert err.value.reason == "socket_timeout" and rig.posted == []


# Pairing


async def test_pairs_and_posts_the_result():
    rig = Rig()
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    assert rig.fetches == ["p1"] and rig.adapter.codes == [CODE]
    assert rig.results == [
        (
            "p1",
            {
                "ok": True,
                "nodeId": "12",
                "endpoint": 1,
                "powerEndpoint": 2,
                "vendorId": 4447,
                "productId": 9,
            },
        )
    ]


async def test_each_pairing_runs_once_also_across_a_restart():
    rig = Rig()
    for _ in range(3):
        await rig.host.apply_config([], PAIRING)
        await rig.settle()
    await rig.host.tick()
    again = Rig(rig.store)
    await again.host.load()
    await again.host.apply_config([], PAIRING)
    await again.settle()
    await again.host.tick()
    assert len(rig.fetches) == len(rig.adapter.codes) == len(rig.results) == 1
    assert again.fetches == [] and again.results == []


async def test_the_poll_does_not_wait_for_a_pairing_and_a_second_one_queues():
    rig = Rig()
    rig.adapter.release.clear()
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    await rig.host.apply_config([], {"pairingId": "p2"})
    await rig.settle()
    assert rig.fetches == ["p1"] and rig.results == []
    rig.adapter.release.set()
    await rig.settle()
    assert rig.fetches == ["p1", "p2"]
    assert [p for p, _ in rig.results] == ["p1", "p2"]


async def test_a_pairing_cut_by_a_restart_is_reported_and_not_repeated():
    rig = Rig()
    rig.adapter.release.clear()
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    await rig.host.stop()
    assert rig.results == []
    again = Rig(rig.store)
    await again.host.load()
    await again.host.apply_config([], PAIRING)
    await again.host.tick()
    assert again.adapter.codes == []
    assert again.results == [("p1", {"ok": False, "reason": "timeout"})]


async def test_the_result_is_posted_again_until_the_api_takes_it():
    rig = Rig()
    rig.result_answers = [OSError("no network"), 503]
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    assert len(rig.results) == 1
    again = Rig(rig.store)
    again.result_answers = [429, 200]
    await again.host.load()
    for _ in range(4):
        await again.host.tick()
    assert len(again.results) == 2
    assert again.results[-1] == rig.results[0]


async def test_a_refused_or_stale_result_is_dropped():
    rig = Rig()
    rig.result_answers = [404]
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    await rig.host.tick()
    assert len(rig.results) == 1

    rig.result_answers = [503]
    await rig.host.apply_config([], {"pairingId": "p2"})
    await rig.settle()
    rig.now += timedelta(hours=2)
    await rig.host.tick()
    assert len(rig.results) == 2


async def test_without_the_matter_integration_it_answers_host_not_ready():
    rig = Rig()
    rig.adapter.is_ready = False
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    assert rig.fetches == [], "the code is not even asked for"
    assert rig.results == [("p1", {"ok": False, "reason": "host_not_ready"})]


async def test_passes_on_the_reason_a_pairing_failed():
    rig = Rig()
    rig.adapter.commissioned = MatterFailure("device_not_found")
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    assert rig.results == [("p1", {"ok": False, "reason": "device_not_found"})]


async def test_a_device_with_no_on_off_is_refused():
    rig = Rig()
    rig.adapter.commissioned = CommissionedNode(13, {"0/40/2": 1})
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    assert rig.results == [("p1", {"ok": False, "reason": "no_on_off"})]


async def test_a_mistyped_code_never_reaches_the_server():
    rig = Rig()
    rig.code_answers = [(200, "34970112333")]
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    assert rig.adapter.codes == []
    assert rig.results == [("p1", {"ok": False, "reason": "code_invalid"})]


async def test_the_code_fetch_is_repeated_only_when_that_can_help():
    rig = Rig()
    rig.code_answers = [OSError("no network"), (503, None)]
    await rig.host.apply_config([], PAIRING)
    await rig.settle()
    assert len(rig.fetches) == 3 and rig.results[0][1]["ok"] is True

    rig.code_answers = [(404, None)]
    await rig.host.apply_config([], {"pairingId": "p2"})
    await rig.settle()
    assert rig.fetches.count("p2") == 1
    assert rig.results[1] == ("p2", {"ok": False, "reason": "timeout"})


@pytest.mark.parametrize("fails", [False, True])
async def test_the_setup_code_is_neither_logged_nor_stored(caplog, fails):
    caplog.set_level(logging.DEBUG)
    rig = Rig()
    if fails:
        rig.adapter.commissioned = RuntimeError(f"bad code {CODE}")
    await rig.host.apply_config([ENTRY], PAIRING)
    await rig.settle()
    await rig.host.tick()
    assert rig.adapter.codes == [CODE]
    assert rig.results[0][1]["ok"] is not fails
    assert CODE not in caplog.text
    assert CODE not in json.dumps(rig.store.data)
    assert CODE not in json.dumps(rig.results)
