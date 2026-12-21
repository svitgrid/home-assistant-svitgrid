"""The OCPP host over real WebSockets on localhost (svitgrid D-3732).

Each test starts an OcppHost on a free port, connects as a charger with
aiohttp, and checks what the charger sees, what the cloud is told (relay
events and acks) and what the host refuses.
"""

from __future__ import annotations

import asyncio
import base64
import json

import aiohttp
import pytest

from custom_components.svitgrid.ocpp.host import OcppHost, peer_ipv4
from custom_components.svitgrid.ocpp.queues import PendingCalls, RelayQueue

pytestmark = pytest.mark.usefixtures("socket_enabled")

PW = "h4Q9wZ2mLp7eK8sd"


def entry(cp, dev="sd_1", password=PW, pinned=None):
    return {"id": dev, "chargePointId": cp, "password": password, "pinnedIp": pinned}


class Cloud:
    """The relay route and the charger ack route, as the host calls them."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.acks: dict[str, dict] = {}
        self.relay_status = 200
        self.batches: list[list[dict]] = []
        self.ack_seen = asyncio.Event()

    async def post_relay(self, body: dict) -> int:
        self.batches.append(body["events"])
        if self.relay_status == 200:
            self.events.extend(body["events"])
        return self.relay_status

    async def post_ack(self, command_id: str, body: dict) -> int:
        self.acks[command_id] = body
        self.ack_seen.set()
        return 200


class Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        import time

        return time.time() + self.offset


@pytest.fixture
async def rig():
    cloud = Cloud()
    clock = Clock()
    host = OcppHost(
        post_relay=cloud.post_relay,
        post_ack=cloud.post_ack,
        executor_version="0.37.0",
        host="127.0.0.1",
        port=0,
        clock=clock,
        upload_gap_s=0.05,
    )
    await host.start()
    session = aiohttp.ClientSession()
    yield host, cloud, clock, session
    await session.close()
    await host.stop()


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


async def connect(host, session, cp, password=None, user=None):
    headers = {"Authorization": basic(user or cp, password)} if password is not None else {}
    return await session.ws_connect(
        f"http://127.0.0.1:{host.port}/ocpp/{cp}", protocols=("ocpp1.6",), headers=headers
    )


async def wait_for(pred, limit_s=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + limit_s
    while loop.time() < end:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


async def call(ws, uid, action, payload):
    await ws.send_str(json.dumps([2, uid, action, payload]))
    msg = await asyncio.wait_for(ws.receive(), 5)
    return json.loads(msg.data)


def kinds(cloud, cp=None):
    return [
        (e["kind"], e.get("auth") or e.get("dir") or e.get("code"))
        for e in cloud.events
        if cp is None or e.get("chargePointId") == cp
    ]


# ── auth ──────────────────────────────────────────────────────────────


async def test_good_password_connects_and_gets_the_fixed_answers(rig):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    assert ws.protocol == "ocpp1.6"
    boot = await call(
        ws, "1", "BootNotification", {"chargePointVendor": "Wallbox", "chargePointModel": "Pulsar"}
    )
    assert boot[0] == 3 and boot[1] == "1"
    assert boot[2]["status"] == "Accepted" and boot[2]["interval"] == 60
    hb = await call(ws, "2", "Heartbeat", {})
    assert set(hb[2]) == {"currentTime"}
    start = await call(
        ws, "3", "StartTransaction", {"connectorId": 1, "idTag": "x", "meterStart": 0}
    )
    assert start[2]["idTagInfo"] == {"status": "Accepted"}
    tx = start[2]["transactionId"]
    assert isinstance(tx, int) and 0 < tx < 2**31
    assert (await call(ws, "4", "MeterValues", {"connectorId": 1, "meterValue": []}))[2] == {}
    assert (await call(ws, "5", "StatusNotification", {"connectorId": 1}))[2] == {}
    stop = await call(ws, "6", "StopTransaction", {"transactionId": tx, "meterStop": 5})
    assert stop[2] == {"idTagInfo": {"status": "Accepted"}}
    # The host does not answer a call it does not know.
    assert await call(ws, "7", "DataTransfer", {"vendorId": "x"}) == [
        4,
        "7",
        "NotImplemented",
        "",
        {},
    ]
    await wait_for(lambda: len(cloud.events) >= 15)
    assert kinds(cloud)[0] == ("connect", "ok")
    assert ("frame", "in") in kinds(cloud) and ("frame", "out") in kinds(cloud)
    await ws.close()
    await wait_for(lambda: cloud.events[-1]["kind"] == "close")
    assert cloud.events[-1]["by"] == "charger"


@pytest.mark.parametrize(
    ("password", "user", "expect"),
    [
        (None, None, "missing_password"),
        ("wrongwrongwrong1", None, "bad_password"),
        (PW, "SG-OTHER", "bad_password"),
    ],
)
async def test_a_wrong_password_is_refused_with_1008(rig, password, user, expect):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", password, user)
    msg = await asyncio.wait_for(ws.receive(), 5)
    assert msg.type == aiohttp.WSMsgType.CLOSE
    assert ws.close_code == 1008
    assert msg.extra == expect
    await wait_for(lambda: len(cloud.events) >= 2)
    assert kinds(cloud) == [("connect", expect), ("close", 1008)]
    assert cloud.events[1] == {
        "kind": "close",
        "at": cloud.events[1]["at"],
        "chargePointId": "SG-7K3P",
        "code": 1008,
        "reason": expect,
        "by": "board",
    }


async def test_an_unknown_id_is_refused_and_reported_once_a_minute(rig):
    host, cloud, clock, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    for _ in range(3):
        ws = await connect(host, session, "CP-00142", PW)
        await asyncio.wait_for(ws.receive(), 5)
        assert ws.close_code == 1008
    await wait_for(lambda: len(cloud.events) >= 1)
    await asyncio.sleep(0.2)
    assert kinds(cloud) == [("connect", "unknown_id")]
    clock.offset = 61
    ws = await connect(host, session, "CP-00142", PW)
    await asyncio.wait_for(ws.receive(), 5)
    await wait_for(lambda: len(cloud.events) == 2)


async def test_an_empty_list_refuses_every_charger(rig):
    host, cloud, _, session = rig
    await host.apply_config([], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    await asyncio.wait_for(ws.receive(), 5)
    assert ws.close_code == 1008


async def test_a_charger_without_a_password_is_pending_then_pinned(rig):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-NEW1", password=None)], persist=False)
    ws = await connect(host, session, "SG-NEW1")
    boot = await call(
        ws, "1", "BootNotification", {"chargePointVendor": "A", "chargePointModel": "B"}
    )
    assert boot[2]["status"] == "Accepted"
    await wait_for(lambda: kinds(cloud)[:1] == [("connect", "pending")])
    # The cloud sends a pending charger no call.
    await host.handle_command(
        {
            "commandId": "c1",
            "type": "evse_ocpp",
            "chargerId": "sd_1",
            "ocpp": {"chargePointId": "SG-NEW1", "action": "TriggerMessage", "payload": {}},
        }
    )
    await wait_for(lambda: "c1" in cloud.acks)
    assert cloud.acks["c1"]["error"] == "not_confirmed"

    # The owner confirms the address: the entry changes, the host closes the
    # connection, and the charger comes back from that address as `ok`.
    await host.apply_config([entry("SG-NEW1", password=None, pinned="127.0.0.1")], persist=False)
    await asyncio.wait_for(ws.receive(), 5)
    assert ws.closed
    ws2 = await connect(host, session, "SG-NEW1")
    assert (await call(ws2, "2", "Heartbeat", {}))[0] == 3
    await wait_for(lambda: ("connect", "ok") in kinds(cloud))

    # Pinned to another address: refused.
    await host.apply_config(
        [entry("SG-NEW1", password=None, pinned="192.168.1.248")], persist=False
    )
    ws3 = await connect(host, session, "SG-NEW1")
    await asyncio.wait_for(ws3.receive(), 5)
    assert ws3.close_code == 1008
    await wait_for(lambda: ("connect", "wrong_address") in kinds(cloud))


# ── frames ────────────────────────────────────────────────────────────


async def test_a_frame_over_4096_bytes_closes_the_connection(rig):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    # 2100 Cyrillic letters: under 4096 characters, over 4096 bytes.
    await ws.send_str(
        json.dumps([2, "9", "DataTransfer", {"data": "Г" * 2100}], ensure_ascii=False)
    )
    msg = await asyncio.wait_for(ws.receive(), 5)
    assert msg.type == aiohttp.WSMsgType.CLOSE
    assert ws.close_code == 1009
    await wait_for(lambda: any(e["kind"] == "close" for e in cloud.events))
    close = [e for e in cloud.events if e["kind"] == "close"][-1]
    assert (close["code"], close["by"], close["reason"]) == (1009, "board", "frame_too_long")
    assert not any(e["kind"] == "frame" for e in cloud.events)


# ── cloud calls ───────────────────────────────────────────────────────


def ocpp_cmd(cid, action, payload, cp="SG-7K3P", dev="sd_1"):
    return {
        "commandId": cid,
        "type": "evse_ocpp",
        "chargerId": dev,
        "ocpp": {"chargePointId": cp, "action": action, "payload": payload},
    }


async def test_a_cloud_call_is_sent_and_the_answer_acked(rig):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    await call(ws, "1", "Heartbeat", {})
    await host.handle_command(
        ocpp_cmd("c1", "RemoteStartTransaction", {"connectorId": 1, "idTag": "SVITGRID"}),
        {"failed": ["charger_id_missing"]},
    )
    sent = json.loads((await asyncio.wait_for(ws.receive(), 5)).data)
    assert sent == [2, "sg-1", "RemoteStartTransaction", {"connectorId": 1, "idTag": "SVITGRID"}]
    assert "c1" not in cloud.acks
    await ws.send_str('[3,"sg-1",{"status":"Accepted"}]')
    await wait_for(lambda: "c1" in cloud.acks)
    assert cloud.acks["c1"] == {
        "status": "ok",
        "responseFrame": '[3,"sg-1",{"status":"Accepted"}]',
        "envelopeCheck": {"failed": ["charger_id_missing"]},
        "executorVersion": "0.37.0",
    }
    # Both directions reach the cloud, the call as `out`.
    await wait_for(lambda: any(e.get("frame", "").startswith('[3,"sg-1"') for e in cloud.events))
    assert any(
        e["kind"] == "frame" and e["dir"] == "out" and '"sg-1"' in e["frame"] for e in cloud.events
    )


@pytest.mark.parametrize(
    "action", ["Reset", "UpdateFirmware", "UnlockConnector", "DataTransfer", "GetDiagnostics"]
)
async def test_the_allowlist_refuses_dangerous_actions(rig, action):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    await call(ws, "1", "Heartbeat", {})
    await host.handle_command(ocpp_cmd("c1", action, {"type": "Hard"}))
    await wait_for(lambda: "c1" in cloud.acks)
    assert cloud.acks["c1"]["status"] == "failed"
    assert cloud.acks["c1"]["error"] == "action_not_allowed"
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(ws.receive(), 0.3)


@pytest.mark.parametrize(
    ("cmd", "error"),
    [
        (ocpp_cmd("c1", "TriggerMessage", {}, cp="SG-OTHER"), "unknown_charger"),
        (ocpp_cmd("c1", "TriggerMessage", {}, dev="sd_9"), "unknown_charger"),
        (ocpp_cmd("c1", "TriggerMessage", [1]), "bad_command"),
    ],
)
async def test_a_command_for_no_charger_fails(rig, cmd, error):
    host, cloud, _, _ = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    await host.handle_command(cmd)
    await wait_for(lambda: "c1" in cloud.acks)
    assert cloud.acks["c1"]["error"] == error


async def test_a_command_for_a_charger_that_is_away_fails_not_connected(rig):
    host, cloud, _, _ = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    await host.handle_command(ocpp_cmd("c1", "TriggerMessage", {}))
    await wait_for(lambda: "c1" in cloud.acks)
    assert cloud.acks["c1"]["error"] == "not_connected"


async def test_an_unanswered_call_times_out_after_30_s(rig):
    host, cloud, clock, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    await call(ws, "1", "Heartbeat", {})
    await host.handle_command(ocpp_cmd("c1", "TriggerMessage", {"requestedMessage": "Heartbeat"}))
    await asyncio.wait_for(ws.receive(), 5)
    clock.offset = 29
    assert host.expire_calls() == []
    clock.offset = 30
    await wait_for(lambda: "c1" in cloud.acks, limit_s=3)
    assert cloud.acks["c1"]["error"] == "timeout"
    # A late answer is relayed but acks nothing twice.
    await ws.send_str('[3,"sg-1",{"status":"Accepted"}]')
    await asyncio.sleep(0.2)
    assert cloud.acks["c1"]["error"] == "timeout"


async def test_a_close_fails_the_pending_calls(rig):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    await call(ws, "1", "Heartbeat", {})
    await host.handle_command(ocpp_cmd("c1", "TriggerMessage", {}))
    await asyncio.wait_for(ws.receive(), 5)
    await ws.close()
    await wait_for(lambda: "c1" in cloud.acks)
    assert cloud.acks["c1"]["error"] == "not_connected"


async def test_a_deleted_charger_is_disconnected(rig):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P"), entry("SG-B", dev="sd_2")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    await call(ws, "1", "Heartbeat", {})
    await host.apply_config([entry("SG-B", dev="sd_2")], persist=False)
    msg = await asyncio.wait_for(ws.receive(), 5)
    assert msg.type == aiohttp.WSMsgType.CLOSE
    await wait_for(lambda: cloud.events and cloud.events[-1]["kind"] == "close")
    assert cloud.events[-1]["by"] == "board" and cloud.events[-1]["code"] == 1000
    # It cannot come back.
    ws2 = await connect(host, session, "SG-7K3P", PW)
    await asyncio.wait_for(ws2.receive(), 5)
    assert ws2.close_code == 1008


async def test_an_unchanged_entry_keeps_its_connection(rig):
    host, _, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    await call(ws, "1", "Heartbeat", {})
    await host.apply_config([entry("SG-7K3P"), entry("SG-B", dev="sd_2")], persist=False)
    assert (await call(ws, "2", "Heartbeat", {}))[0] == 3


async def test_a_new_connection_replaces_the_stale_one(rig):
    host, cloud, _, session = rig
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws1 = await connect(host, session, "SG-7K3P", PW)
    await call(ws1, "1", "Heartbeat", {})
    ws2 = await connect(host, session, "SG-7K3P", PW)
    assert (await call(ws2, "2", "Heartbeat", {}))[0] == 3
    msg = await asyncio.wait_for(ws1.receive(), 5)
    assert msg.type == aiohttp.WSMsgType.CLOSE


# ── the relay queue ───────────────────────────────────────────────────


async def test_a_cloud_outage_keeps_the_newest_events_and_counts_the_rest(rig):
    host, cloud, _, session = rig
    host.queue = RelayQueue(cap=8)
    cloud.relay_status = 503
    await host.apply_config([entry("SG-7K3P")], persist=False)
    ws = await connect(host, session, "SG-7K3P", PW)
    for i in range(10):
        await call(ws, str(i), "Heartbeat", {})
    # 1 connect + 20 frames went into a queue of 8.
    await wait_for(lambda: len(cloud.batches) >= 1)
    cloud.relay_status = 200
    await wait_for(lambda: cloud.events, limit_s=70)
    first = cloud.events[0]
    assert first["kind"] == "dropped"
    assert first["count"] == 21 - 8
    frames = [e for e in cloud.events if e["kind"] == "frame"]
    assert len(frames) == 8
    assert json.loads(frames[-1]["frame"])[1] == "9"


def test_relay_queue_keeps_newest_and_puts_a_failed_batch_back():
    q = RelayQueue(cap=3)
    ev = [{"kind": "frame", "n": i} for i in range(5)]
    for e in ev:
        q.push(e)
    assert [e["n"] for e in q.events] == [2, 3, 4]
    assert q.dropped == 2
    batch = q.take("2026-12-20T10:00:00Z")
    assert batch[0] == {"kind": "dropped", "at": "2026-12-20T10:00:00Z", "count": 2}
    assert [e["n"] for e in batch[1:]] == [2, 3, 4]
    q.push({"kind": "frame", "n": 5})
    q.put_back(batch)
    # The batch is older than the new event; past the cap the oldest go.
    assert [e["n"] for e in q.events] == [3, 4, 5]
    assert q.dropped == 3
    assert q.take("2026-12-20T10:00:01Z")[0]["count"] == 3


def test_relay_queue_batches_at_most_32():
    q = RelayQueue(cap=64)
    for i in range(40):
        q.push({"kind": "frame", "n": i})
    assert len(q.take("2026-12-20T10:00:00Z")) == 32
    assert len(q.take("2026-12-20T10:00:00Z")) == 8
    assert q.take("2026-12-20T10:00:00Z") is None


def test_pending_calls_table_holds_eight():
    p = PendingCalls()
    uids = [p.add(f"c{i}", "A", 0.0) for i in range(8)]
    assert uids == [f"sg-{i}" for i in range(1, 9)]
    assert p.add("c9", "A", 0.0) is None
    assert p.match("B", [3, "sg-1", {}]) is None
    assert p.match("A", [3, "sg-1", {}]).command_id == "c0"
    assert p.match("A", [2, "sg-2", "X", {}]) is None
    assert len(p.expire(0.0)) == 7


def test_peer_address_is_ipv4_or_zero():
    assert peer_ipv4("192.168.1.61") == "192.168.1.61"
    assert peer_ipv4("::ffff:10.0.0.2") == "10.0.0.2"
    assert peer_ipv4("fe80::1") == "0.0.0.0"
    assert peer_ipv4(None) == "0.0.0.0"


async def test_the_list_survives_a_restart_in_storage(socket_enabled):
    saved: dict = {}

    class Store:
        async def async_load(self):
            return saved.get("v")

        async def async_save(self, data):
            saved["v"] = data

    cloud = Cloud()
    a = OcppHost(
        post_relay=cloud.post_relay,
        post_ack=cloud.post_ack,
        host="127.0.0.1",
        port=0,
        store=Store(),
    )
    await a.start()
    await a.apply_config([entry("SG-7K3P")])
    await a.stop()
    b = OcppHost(
        post_relay=cloud.post_relay,
        post_ack=cloud.post_ack,
        host="127.0.0.1",
        port=0,
        store=Store(),
    )
    await b.start()
    assert [c.charge_point_id for c in b.chargers] == ["SG-7K3P"]
    await b.apply_config(None)
    assert saved["v"] == {"ocppChargers": []}
    await b.stop()
