"""For an Anenji collector everything is sequential (owner, 2026-11-30, D-2826).

The same cases are in svitgrid's `packages/inverter_protocol`
(`sequential_test.dart`) and in the board's host tests.
"""

import asyncio
import contextlib
import struct

import pytest

from custom_components.svitgrid.eybond_at.hub import EybondAtHub, HubConfig
from custom_components.svitgrid.eybond_at.identity import DeviceIdentity
from custom_components.svitgrid.eybond_at.modbus_rtu import crc16
from custom_components.svitgrid.eybond_at.session import CollectorSession, TransactionFailed

SERIAL = "99432604107106"


def _frame(body: bytes) -> bytes:
    return body + struct.pack("<H", crc16(body))


def _words(values) -> bytes:
    return _frame(bytes([1, 3, len(values) * 2]) + b"".join(struct.pack(">H", v) for v in values))


def _register(address: int, serial: str) -> int:
    if address == 171:
        return 0x7803
    if address == 184:
        return 11
    if 186 <= address < 198:
        raw = serial.encode().ljust(24, b"\0")
        return struct.unpack(">H", raw[(address - 186) * 2 : (address - 186) * 2 + 2])[0]
    return 0


class Stick:
    """One collector: many connections, one serial line."""

    def __init__(self, serial: str = SERIAL, delay: float = 0.03, silent: bool = False) -> None:
        self.serial, self.delay, self.silent = serial, delay, silent
        self.requests = self.in_flight = self.max_in_flight = self.open = self.dials = 0
        self._line = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []

    async def dial(self, port: int) -> None:
        self.dials += 1
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self.open += 1
        self._tasks.append(asyncio.create_task(self._serve(reader, writer)))

    async def _serve(self, reader, writer) -> None:
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            while True:
                head = await reader.readexactly(3)
                if head == b"AT+":
                    line = await reader.readuntil(b"\r\n")
                    reply = b"AT+" + line.split(b"?")[0] + b":\r\n"
                else:
                    request = head + await reader.readexactly(5)
                    address, count = struct.unpack(">HH", request[2:6])
                    reply = _words([_register(address + i, self.serial) for i in range(count)])
                self.requests += 1
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
                if self.silent:
                    continue
                async with self._line:
                    await asyncio.sleep(self.delay)
                    self.in_flight -= 1
                    writer.write(reply)
                    await writer.drain()
        self.open -= 1
        writer.close()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


async def _wait(predicate, limit: float = 10.0) -> bool:
    for _ in range(int(limit / 0.01)):
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def _hub(**extra) -> EybondAtHub:
    config = {
        "listen_host": "127.0.0.1",
        "listen_port": 0,
        "announce_target": "127.0.0.1",
        "announce_port": 1,
        "announce_interval_s": 30.0,
        "tick_interval_s": 0.01,
        "expected_collectors": 1,
        "expected_serials": (SERIAL,),
        **extra,
    }
    return EybondAtHub(HubConfig(**config), ip_provider=lambda: "127.0.0.1")


@pytest.mark.enable_socket
async def test_seven_connections_of_one_collector_are_read_one_at_a_time(socket_enabled):
    hub, stick = _hub(), Stick()
    await hub.start()
    try:
        for _ in range(7):
            await stick.dial(hub.listen_port)
        assert await _wait(lambda: stick.open == 1 and hub.session_for(SERIAL), 20)
        print(f"requests {stick.requests}, most in flight {stick.max_in_flight}")
        assert stick.max_in_flight == 1
    finally:
        await hub.stop()
        await stick.stop()


@pytest.mark.enable_socket
async def test_two_collectors_behind_one_address_both_work(socket_enabled):
    # Both paired: a collector that is not is closed (svitgrid D-2914).
    hub = _hub(expected_collectors=2, expected_serials=(SERIAL, "99000000000002"))
    a, b = Stick(), Stick("99000000000002")
    await hub.start()
    try:
        await a.dial(hub.listen_port)
        await b.dial(hub.listen_port)
        assert await _wait(lambda: hub.session_for(a.serial) and hub.session_for(b.serial))
    finally:
        await hub.stop()
        await a.stop()
        await b.stop()


@pytest.mark.enable_socket
async def test_a_silent_connection_does_not_hold_the_address_for_long(socket_enabled):
    hub, silent, ours = _hub(txn_timeout_ms=150), Stick("99000000000777", silent=True), Stick()
    await hub.start()
    try:
        await silent.dial(hub.listen_port)
        await ours.dial(hub.listen_port)
        assert await _wait(lambda: hub.session_for(ours.serial), 2)
    finally:
        await hub.stop()
        await silent.stop()
        await ours.stop()


class _Writer:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.sent.append(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


class _Bench:
    def __init__(self) -> None:
        self.now = 1.0
        self.writer = _Writer()
        self.session = CollectorSession(
            writer=self.writer,
            address="a",
            slave_id=1,
            txn_timeout_ms=3000,
            clock=lambda: self.now,
        )


async def _read(session, address=171, count=1, **kw):
    task = asyncio.create_task(session.read_registers(address, count, **kw))
    await asyncio.sleep(0.15)
    return task


async def test_an_answer_after_5_s_is_still_the_answer():
    b = _Bench()
    task = await _read(b.session)
    b.now += 5
    await b.session.tick()
    await b.session.feed(_words([7]))
    assert await task == [7]
    assert b.session.connected
    assert b.session.answer_timeout_ms == 15000


async def test_a_caller_that_gave_up_gets_nothing_and_neither_does_the_next():
    b = _Bench()
    with pytest.raises(TransactionFailed):
        await b.session.read_registers(171, 1, timeout_s=0.02)
    second = await _read(b.session, 184)
    assert len(b.writer.sent) == 1, "the line is closed until it answers"
    await b.session.feed(_words([1111]))
    await asyncio.sleep(0.8)
    assert len(b.writer.sent) == 2
    await b.session.feed(_words([2222]))
    assert await second == [2222]
    assert b.session.connected


async def test_an_answer_of_another_shape_is_dropped_not_handed_over():
    b = _Bench()
    task = await _read(b.session)
    await b.session.feed(_words([1, 2, 3]))
    await b.session.feed(_words([7]))
    assert await task == [7]
    assert b.session.connected


async def test_an_answer_cut_in_half_frees_the_line():
    b = _Bench()
    task = await _read(b.session)
    await b.session.feed(_words([7])[:4])
    b.now += 3.1
    await b.session.tick()
    with pytest.raises(TransactionFailed):
        await task
    assert b.session.connected
    b.now += 1
    again = await _read(b.session, 184)
    await b.session.feed(_words([11]))
    assert await again == [11]


async def test_the_rest_of_a_cut_answer_closes_the_connection():
    b = _Bench()
    task = await _read(b.session)
    await b.session.feed(_words([7])[:3])
    b.now += 3.1
    await b.session.tick()
    with pytest.raises(TransactionFailed):
        await task
    b.now += 1
    again = await _read(b.session, 184)
    await b.session.feed(_words([7])[3:] + _words([11]))
    with pytest.raises(TransactionFailed):
        await again
    assert not b.session.connected


async def test_no_answer_for_20_s_closes():
    b = _Bench()
    task = await _read(b.session)
    b.now += 20.1
    await b.session.tick()
    with pytest.raises(TransactionFailed):
        await task
    assert not b.session.connected


class _Udp:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def sendto(self, data, target) -> None:
        self.sent.append(target[0])

    def close(self) -> None:
        pass


def _announcing(now, **extra) -> tuple[EybondAtHub, _Udp]:
    hub = _hub(announce_interval_s=3.0, **extra)
    hub._clock = lambda: now[0]
    hub._udp, hub._actual_port = _Udp(), 8899
    return hub, hub._udp


def test_no_announce_while_a_collector_identifies():
    now = [100.0]
    hub, udp = _announcing(now, announce_target="255.255.255.255")
    session = CollectorSession(
        writer=_Writer(), address="10.0.0.9", slave_id=1, txn_timeout_ms=3000, clock=hub._clock
    )
    hub._sessions["x"] = session
    hub._accepted(session)
    hub._send_announce()
    assert udp.sent == []
    now[0] += 16
    hub._send_announce()
    assert udp.sent != []


def test_announces_back_off_for_a_collector_that_was_here_and_only_then():
    now = [100.0]
    hub, udp = _announcing(now)
    hub._last_address_by_serial[SERIAL] = "10.0.0.9"
    hub._seen_serials.add(SERIAL)
    sent_at = []
    for _ in range(100):
        before = len(udp.sent)
        hub._send_announce()
        if len(udp.sent) > before:
            sent_at.append(now[0] - 100)
        now[0] += 3
    assert sent_at[:6] == [0, 3, 9, 21, 45, 93]
    assert max(b - a for a, b in zip(sent_at, sent_at[1:], strict=False)) <= 60

    hub, udp = _announcing(now)
    for _ in range(10):
        hub._send_announce()
        now[0] += 3
    assert len(udp.sent) == 10


async def test_recovers_a_collector_after_its_address_changes(monkeypatch):
    now = [100.0]
    broadcast = "10.0.0.255"
    old_address, new_address = "10.0.0.9", "10.0.0.22"
    hub, udp = _announcing(now, announce_target=broadcast)

    async def identified_at(address, serial):
        session = CollectorSession(
            writer=_Writer(), address=address, slave_id=1, txn_timeout_ms=3000, clock=hub._clock
        )

        async def identify(_session):
            return DeviceIdentity(11, 0x7803, serial, "7803_fixture")

        monkeypatch.setattr("custom_components.svitgrid.eybond_at.hub.identify", identify)
        await hub._identify(session)
        return session

    await identified_at(old_address, SERIAL)
    for _ in range(10):
        hub._send_announce()
        now[0] += 60
    assert udp.sent == [old_address] * 10

    hub._send_announce()
    assert udp.sent[-1] == broadcast
    for _ in range(19):
        now[0] += 3
        hub._send_announce()
    assert udp.sent.count(broadcast) == 1

    stranger = await identified_at("10.0.0.23", "99000000000002")
    hub._sessions["stranger"] = stranger
    assert hub.session_for(SERIAL) is None
    now[0] += 3
    hub._send_announce()
    assert udp.sent.count(broadcast) == 2

    expected = await identified_at(new_address, SERIAL)
    hub._sessions["expected"] = expected
    hub._send_announce()
    assert hub.session_for(SERIAL) is expected
    assert udp.sent.count(broadcast) == 2

    del hub._sessions["expected"]
    hub._came_or_went(SERIAL)
    udp.sent.clear()
    hub._send_announce()
    assert udp.sent == [new_address]


def test_recovery_retries_targets_on_a_subnet_that_cannot_broadcast():
    now = [100.0]
    old_address, alternate, new_address = "10.0.0.9", "10.0.0.10", "10.0.0.22"
    hub, udp = _announcing(now, announce_target=f"{old_address},{alternate},{new_address}")
    hub._last_address_by_serial[SERIAL] = old_address

    for _ in range(10):
        hub._send_announce()
        now[0] += 60
    assert udp.sent == [old_address] * 10

    hub._send_announce()
    assert udp.sent[-2:] == [alternate, new_address]
    now[0] += 3
    hub._send_announce()
    assert udp.sent.count(new_address) == 1
    now[0] += 60
    hub._send_announce()
    assert udp.sent.count(new_address) == 2


def _passes(hub, udp, now, seconds):
    sent_at = []
    for _ in range(seconds // 3):
        before = len(udp.sent)
        hub._send_announce()
        if len(udp.sent) > before:
            sent_at.append(now[0])
        now[0] += 3
    return [b - a for a, b in zip(sent_at, sent_at[1:], strict=False)]


def test_one_that_was_here_a_moment_ago_is_called_often():
    now = [100.0]
    hub, udp = _announcing(now)
    hub._last_address_by_serial[SERIAL] = "10.0.0.9"
    hub._seen_serials.add(SERIAL)
    hub._came_or_went(SERIAL)
    assert max(_passes(hub, udp, now, 120)) <= 6
    assert max(_passes(hub, udp, now, 480)) <= 15
    assert 30 < max(_passes(hub, udp, now, 900)) <= 60


def test_a_loss_ends_the_gap_that_grew_for_another():
    now = [1000.0]
    hub, udp = _announcing(now)
    hub._last_address_by_serial[SERIAL] = "10.0.0.9"
    hub._seen_serials.add(SERIAL)
    _passes(hub, udp, now, 300)
    hub._send_announce()
    before = len(udp.sent)
    hub._came_or_went("99000000000002")
    hub._send_announce()
    assert len(udp.sent) > before


def test_one_pass_is_one_copy_to_a_known_collector():
    hub, udp = _announcing(
        [100.0], announce_target="255.255.255.255,10.0.0.255", expected_collectors=2
    )
    hub._last_address_by_serial[SERIAL] = "10.0.0.9"
    passes = []
    for _ in range(4):
        udp.sent.clear()
        hub._send_announce()
        passes.append(sorted(udp.sent))
    assert all(len(p) == 1 for p in passes)
    assert {p[0] for p in passes} == {"10.0.0.9", "255.255.255.255", "10.0.0.255"}


# ── Two of ours, one missing (svitgrid D-4229) ─────────────────────────────
# A collector redials on every announce it hears, the connected ones too. With
# two sticks paired and one never here since the start, the hub broadcast every
# 3 s for good, and the healthy stick reconnected 100 times in 300 s. The phone
# slows the announce in this case (`_slowForMissing` in svitgrid's
# `eybond_at/hub.dart`): the normal interval for 30 s, then once a minute.
MISSING = "99000000000002"


class _Here:
    def __init__(self, serial: str, address: str) -> None:
        self.serial = self.route_id = serial
        self.address = address
        self.identity = object()
        self.identifying = False
        self.connected = True
        self.last_answer_ms = None


def _two_of_ours(now, **extra):
    hub, udp = _announcing(
        now,
        announce_target="255.255.255.255",
        expected_collectors=2,
        expected_serials=(SERIAL, MISSING),
        **extra,
    )
    hub._sessions["healthy"] = _Here(SERIAL, "10.0.0.9")
    hub._last_address_by_serial[SERIAL] = "10.0.0.9"
    hub._seen_serials.add(SERIAL)
    return hub, udp


def _heard_by(udp, address, start):
    return sum(1 for t in udp.sent[start:] if t in (address, "255.255.255.255"))


def test_a_missing_stick_does_not_make_the_healthy_one_redial():
    now = [100.0]
    hub, udp = _two_of_ours(now)
    for _ in range(100):
        hub._send_announce()
        now[0] += 3
    # 30 s at 3 s (10), then one a minute over 270 s (5).
    assert _heard_by(udp, "10.0.0.9", 0) <= 16


def test_the_missing_stick_is_still_called_once_a_minute():
    now = [100.0]
    hub, udp = _two_of_ours(now)
    sent_at = []
    for _ in range(200):
        before = len(udp.sent)
        hub._send_announce()
        if len(udp.sent) > before:
            sent_at.append(now[0])
        now[0] += 3
    late = [t for t in sent_at if t >= 130]
    assert late, "a missing stick was never called again"
    assert max(b - a for a, b in zip(late, late[1:], strict=False)) <= 63


def test_the_missing_sticks_own_address_is_called_without_the_healthy_one():
    now = [100.0]
    hub, udp = _two_of_ours(now)
    hub._last_address_by_serial[MISSING] = "10.0.0.22"
    hub._seen_serials.add(MISSING)
    for _ in range(100):
        hub._send_announce()
        now[0] += 3
    assert "10.0.0.22" in udp.sent[-20:]
    assert _heard_by(udp, "10.0.0.9", 0) <= 16


def test_a_short_redial_of_the_healthy_stick_keeps_the_announce_slow():
    now = [100.0]
    hub, udp = _two_of_ours(now)
    for _ in range(20):
        hub._send_announce()
        now[0] += 3
    healthy = hub._sessions.pop("healthy")
    hub._send_announce()
    now[0] += 3
    hub._sessions["healthy"] = healthy
    start = len(udp.sent)
    for _ in range(15):
        hub._send_announce()
        now[0] += 3
    assert _heard_by(udp, "10.0.0.9", start) <= 2


def test_with_none_of_ours_here_the_announce_is_fast_again():
    now = [100.0]
    hub, udp = _two_of_ours(now)
    for _ in range(20):
        hub._send_announce()
        now[0] += 3
    del hub._sessions["healthy"]
    for _ in range(6):
        hub._send_announce()
        now[0] += 3
    start = len(udp.sent)
    for _ in range(5):
        hub._send_announce()
        now[0] += 3
    assert len(udp.sent) - start >= 2


def test_discovery_is_never_slowed():
    now = [100.0]
    hub, udp = _announcing(
        now, announce_target="255.255.255.255", expected_collectors=0, expected_serials=()
    )
    hub._sessions["one"] = _Here(SERIAL, "10.0.0.9")
    for _ in range(40):
        hub._send_announce()
        now[0] += 3
    assert len(udp.sent) == 40
