"""How the end of an Anern's hold reaches the cloud (svitgrid D-3743).

It goes in the `telemetry` of an HTTP batch. After the first batch of a session
the readings go over MQTT, one by one and without `telemetry`, so an end that
came later never arrived.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.svitgrid import reading_sender
from custom_components.svitgrid.api_client import ReadingRejected
from custom_components.svitgrid.mqtt_control import MqttControlState
from custom_components.svitgrid.reading_sender import (
    Cadence,
    HoldEnds,
    SenderHealth,
    drain_once,
    run_sender_loop,
)

from .test_reading_sender import _PubAckPublisher, _store

NOW = "2026-06-24T12:00:00Z"
END = {"at": 1, "cmdId": "cmd-1", "ok": True, "action": "max_charge_current"}
LATER = END | {"at": 2, "cmdId": "cmd-2"}


class Cloud:
    """The real client adds `hold_ends()` to the `telemetry` of each batch."""

    def __init__(self):
        self.end: dict | None = None
        self.hold_ends = lambda: self.end
        self.answer: object = {"mqttPublishReadings": True}
        self.batches: list[tuple[int, dict | None]] = []

    async def push_readings_batch(self, api_key, readings):
        self.batches.append((len(readings), self.hold_ends()))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class Sender:
    def __init__(self, tmp_path):
        self.now = 0.0
        self.store, self.cloud = _store(tmp_path), Cloud()
        self.broker = _PubAckPublisher(acks=True)
        self.control = MqttControlState(mqtt_primary=True, bootstrapped=True)
        self.health = SenderHealth(now=lambda: self.now)
        self.ends = HoldEnds(self.cloud, now=lambda: self.now)
        self.read = 0

    async def drain(self, readings=1):
        """What went over HTTP and over MQTT."""
        for _ in range(readings):
            ts = f"2026-06-24T10:{self.read // 60:02}:{self.read % 60:02}Z"
            self.store._append_sync({"inverterId": "inv-1", "timestamp": ts})
            self.read += 1
        http, mqtt = len(self.cloud.batches), len(self.broker.publish_and_wait_calls)
        await drain_once(
            store=self.store, api_client=self.cloud, api_key="k", now_iso=NOW,
            cadence=Cadence(interval_s=10), publisher=self.broker, control=self.control,
            health=self.health, hold_ends=self.ends,
        )  # fmt: skip
        return len(self.cloud.batches) - http, len(self.broker.publish_and_wait_calls) - mqtt

    def lost(self):
        return {k: v for k, v in self.store._count_by_state_sync().items() if k != "sent"}


@pytest.fixture
def sender(tmp_path):
    return Sender(tmp_path)


async def test_an_end_after_the_first_batch_goes_once_with_the_reading(sender):
    assert await sender.drain() == (0, 1)
    sender.cloud.end = END
    assert await sender.drain() == (1, 0)
    assert sender.cloud.batches == [(1, END)]
    assert [await sender.drain() for _ in range(3)] == [(0, 1)] * 3
    sender.cloud.end = LATER
    assert await sender.drain() == (1, 0)
    assert await sender.drain() == (0, 1)
    assert not sender.lost()


async def test_an_hour_without_an_end_makes_no_request(sender):
    assert [await sender.drain() for _ in range(12)] == [(0, 1)] * 12


async def test_without_a_reading_the_report_waits(sender):
    """A limit that the docs name: no batch is made for the report alone."""
    sender.cloud.end = END
    assert await sender.drain(readings=0) == (0, 0)
    assert await sender.drain() == (1, 0)
    assert sender.cloud.batches == [(1, END)]


async def test_an_end_that_is_taken_back_needs_no_request(sender):
    sender.cloud.end = END
    await sender.drain()
    sender.cloud.end = None
    assert await sender.drain() == (0, 1)


async def test_the_first_batch_of_a_session_has_it_already(sender):
    sender.control.bootstrapped = False
    sender.cloud.end = END
    assert await sender.drain() == (1, 0)
    assert await sender.drain() == (0, 1)


async def test_a_batch_for_a_reading_that_the_broker_missed_has_it_too(sender):
    sender.cloud.answer = None
    sender.cloud.end = END
    await sender.drain()
    sender.broker._acks = False
    sender.cloud.answer = {}
    assert await sender.drain() == (1, 2)
    sender.broker._acks = True
    sender.now = 10_000
    assert await sender.drain() == (0, 1)
    assert not sender.lost()


@pytest.mark.parametrize(
    "answer",
    [None, ReadingRejected(429, "slow down"), ReadingRejected(401, "no"), OSError("offline")],
    ids=["5xx", "429", "401", "offline"],
)
async def test_it_is_tried_again_and_the_readings_do_not_wait(sender, answer):
    sender.cloud.end, sender.cloud.answer = END, answer
    with contextlib.suppress(OSError):  # the loop logs it
        await sender.drain()
    assert len(sender.cloud.batches) == 1
    assert await sender.drain() == (0, 2), "the reading of the failed batch goes over MQTT"
    assert not sender.lost()
    sender.cloud.answer = {}
    assert await sender.drain() == (0, 1), "not before the pause is over"
    sender.now += 15 * 60
    assert await sender.drain() == (1, 0)
    assert await sender.drain() == (0, 1)
    assert not sender.lost()


async def test_a_silent_cloud_does_not_hold_the_readings_back(sender, monkeypatch):
    """It takes the connection and never answers. aiohttp waits for 5 minutes."""
    monkeypatch.setattr(reading_sender, "HOLD_ENDS_TIMEOUT_S", 0.05, raising=False)
    sender.cloud.end = END
    real = sender.cloud.push_readings_batch

    async def silent(**_kw):
        await asyncio.Event().wait()

    sender.cloud.push_readings_batch = silent
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):  # the loop logs it
            await sender.drain()
        assert await sender.drain() == (0, 2), "MQTT works"
    sender.cloud.push_readings_batch = real
    assert await sender.drain() == (0, 1), "not before the pause is over"
    sender.now += 10
    assert await sender.drain() == (1, 0)
    assert not sender.lost()


async def test_a_batch_that_only_http_can_send_has_the_time_it_had(sender, monkeypatch):
    monkeypatch.setattr(reading_sender, "HOLD_ENDS_TIMEOUT_S", 0.05, raising=False)
    sender.control.mqtt_primary = False
    sender.cloud.end = END
    real = sender.cloud.push_readings_batch

    async def slow(**kw):
        await asyncio.sleep(0.2)
        return await real(**kw)

    sender.cloud.push_readings_batch = slow
    assert await sender.drain() == (1, 0)
    assert not sender.lost()


async def test_the_pause_grows(sender):
    sender.cloud.end, sender.cloud.answer = END, None
    for _ in range(3600 // 5):
        await sender.drain()
        sender.now += 5
    assert len(sender.cloud.batches) <= 17
    assert not {k: v for k, v in sender.lost().items() if k != "pending"}
    assert sender.lost().get("pending", 0) <= 1


async def test_a_paused_station_has_not_taken_it(sender):
    sender.cloud.end = END
    sender.cloud.answer = {"stopped": True, "stoppedReason": "payment overdue"}
    await sender.drain()
    sender.cloud.answer = {}
    sender.now += 600
    assert (await sender.drain())[0] == 1


async def test_an_end_that_comes_during_the_batch_goes_with_the_next(sender):
    sender.cloud.end = END
    real = sender.cloud.push_readings_batch

    async def push(**kw):
        answer = await real(**kw)
        sender.cloud.end = LATER
        return answer

    sender.cloud.push_readings_batch = push
    await sender.drain()
    sender.cloud.push_readings_batch = real
    assert await sender.drain() == (1, 0)
    assert await sender.drain() == (0, 1)


async def test_the_loop_reports_it(sender, monkeypatch):
    monkeypatch.setattr(
        "custom_components.svitgrid.reading_sender.ReadingsMqttClient",
        lambda **_kw: sender.broker,
    )
    sender.broker.stop = lambda: None
    loop = asyncio.ensure_future(
        run_sender_loop(
            hass=SimpleNamespace(is_stopping=False),
            store=sender.store,
            api_client=sender.cloud,
            api_key="k",
            cadence=Cadence(interval_s=10),
            tick_s=0,
            control=sender.control,
        )  # fmt: skip
    )
    try:
        sender.cloud.end = END
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        sender.store._append_sync({"inverterId": "inv-1", "timestamp": ts})
        async with asyncio.timeout(5):
            while not sender.cloud.batches:  # noqa: ASYNC110 - it looks at the outside
                await asyncio.sleep(0.01)
    finally:
        loop.cancel()
    assert sender.cloud.batches == [(1, END)]
