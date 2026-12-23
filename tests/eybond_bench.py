"""The EyBond hub and its collectors on virtual time, without a socket.

The waits under test are 15 to 60 s long, and what matters is their order. On
this loop a sleep costs nothing and always ends in the same order, so a test
can use the production numbers and compare a whole tape.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import patch

from custom_components.svitgrid.eybond_at import line_gate
from custom_components.svitgrid.eybond_at.demux import Direction, split_frames
from custom_components.svitgrid.eybond_at.hub import EybondAtHub, HubConfig
from custom_components.svitgrid.eybond_at.modbus_rtu import crc16
from custom_components.svitgrid.eybond_at.pi30_line import frame_request

BROADCAST = "255.255.255.255"
SERIAL = "99432604107106"
PN = "E50000200000000001"


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.now = 100.0
        real_select = self._selector.select

        def select(timeout=None):
            events = real_select(0)
            if not events:
                if timeout is None:
                    raise RuntimeError("the bench waits for something that never comes")
                self.now += max(0.0, timeout)
            return events

        self._selector.select = select

    def time(self) -> float:
        return self.now


class _Server:
    sockets = [type("S", (), {"getsockname": staticmethod(lambda: ("0.0.0.0", 8899))})]

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


class Connection:
    """One TCP connection, seen from both ends. The hub's end is the writer."""

    def __init__(self, bench: Bench, stick: Stick, port: int) -> None:
        self.bench, self.stick, self.port = bench, stick, port
        self.reader = asyncio.StreamReader()
        self.open = True
        self.buf = b""
        self.task = asyncio.ensure_future(bench.hub._on_connection(self.reader, self))

    # the hub's end
    def get_extra_info(self, _name):
        return (self.stick.address, self.port)

    def write(self, data: bytes) -> None:
        self.bench.note(self.stick.name, data.hex())
        if self.open and not self.stick.powerless:
            self.stick.received(self, data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        if self.open:
            self.bench.note(self.stick.name, "closed by the hub")
        self._end()

    async def wait_closed(self) -> None:
        pass

    # the stick's end
    def send(self, data: bytes, delay: float | None = None) -> None:
        def deliver() -> None:
            if self.open and not self.stick.powerless:
                self.reader.feed_data(data)

        delay = self.stick.delay if delay is None else delay
        asyncio.get_running_loop().call_later(delay, deliver)

    def hang_up(self) -> None:
        self._end()

    def _end(self) -> None:
        if self.open:
            self.open = False
            self.reader.feed_eof()
            self.stick.dropped(self)


class Stick:
    """A collector. It redials on every announce, as measured 2026-08-20."""

    def __init__(self, name: str, address: str = "10.0.0.9", *, delay: float = 0.2) -> None:
        self.name, self.address, self.delay = name, address, delay
        self.powerless = False
        # Whether an announce reaches it while it is connected.
        self.redials = True
        self.dials = 0
        self.connection: Connection | None = None

    def dial(self) -> None:
        old, self.connection = self.connection, None
        if old is not None:
            old.hang_up()
        self.dials += 1
        self.bench.note(self.name, "dials")
        self.connection = Connection(self.bench, self, 50000 + self.bench.next_port())
        self.greet(self.connection)

    def announced(self) -> None:
        asyncio.get_running_loop().call_later(0.5, self.answer_announce)

    def answer_announce(self) -> None:
        if not self.powerless and (self.redials or self.connection is None):
            self.dial()

    def dropped(self, connection: Connection) -> None:
        if self.connection is connection:
            self.connection = None

    def lose_power(self) -> None:
        """The TCP connection stays open: nobody is left to close it."""
        self.powerless = True

    def return_from_power_loss(self, address: str | None = None) -> None:
        """The hub's end of the old connection stays open."""
        self.powerless = False
        self.connection = None
        self.address = address or self.address
        self.dial()

    def greet(self, connection: Connection) -> None:
        pass

    def received(self, connection: Connection, data: bytes) -> None:
        pass


class AnenjiStick(Stick):
    """AT text and bare Modbus. `silent` answers nothing, as a cold one can."""

    def __init__(self, name="anenji", address="10.0.0.9", *, serial=SERIAL, silent=False, **kw):
        super().__init__(name, address, **kw)
        self.silent = silent
        self.table = {171: 0x7803, 184: 11}
        for start, text, words in ((186, serial, 12), (626, "7803_A6260126v1", 8)):
            raw = text.encode().ljust(words * 2, b"\0")
            for i in range(words):
                self.table[start + i] = int.from_bytes(raw[2 * i : 2 * i + 2], "big")

    def received(self, connection, data):
        if self.silent:
            return
        connection.buf += data
        try:
            frames, connection.buf = split_frames(connection.buf, Direction.REQUEST)
        except Exception:  # a frame of another protocol: no answer
            connection.buf = b""
            return
        for frame in frames:
            if frame.raw.startswith(b"AT+"):
                connection.send(frame.raw.split(b"?")[0] + b":\r\n")
                continue
            address = int.from_bytes(frame.raw[2:4], "big")
            count = int.from_bytes(frame.raw[4:6], "big")
            words = [self.table.get(address + i, 0) for i in range(count)]
            body = bytes([1, 3, count * 2]) + b"".join(w.to_bytes(2, "big") for w in words)
            connection.send(body + crc16(body).to_bytes(2, "little"))


class Pi30Stick(Stick):
    """A stick with a PI30 inverter. It never answers Modbus.

    `binary` picks its framing, and only a binary one can greet. `replies`
    changes single answers; None there is an inverter that says nothing,
    behind a stick that still answers for itself.
    """

    def __init__(self, name="anern", address="10.0.0.9", *, pn=PN, binary=True, greets=True, **kw):
        super().__init__(name, address, **kw)
        self.pn, self.binary, self.greets = pn, binary, greets
        self.asked: list[str] = []
        self.replies: dict[str, bytes | str | None] = {"QPI": "PI30", "QMN": "VMII-NXPW5KW"}
        self.answers_heartbeats = True

    def greet(self, connection):
        if self.binary and self.greets:
            connection.send(self._frame(1, 1, self.pn.encode()))

    @staticmethod
    def _frame(tid: int, function: int, payload: bytes) -> bytes:
        header = tid.to_bytes(2, "big") + b"\x01\x02" + (len(payload) + 2).to_bytes(2, "big")
        return header + bytes([0xFF, function]) + payload

    def received(self, connection, data):
        if self.binary:
            tid, function, payload = int.from_bytes(data[:2], "big"), data[7], data[8:]
            if len(data) != int.from_bytes(data[4:6], "big") + 6:
                return
            if function == 1 and self.answers_heartbeats:
                self.asked.append("heartbeat")
                connection.send(self._frame(tid, 1, self.pn.encode()))
            elif function == 4 and (reply := self._reply(payload)) is not None:
                connection.send(self._frame(tid, 4, reply))
        elif data.startswith(b"AT+"):
            self.asked.append(data.decode().strip())
            value = self.pn if data == b"AT+DTUPN?\r\n" else ""
            connection.send(data[:-3] + b":" + value.encode() + b"\r\n")
        elif data.endswith(b"\r") and (reply := self._reply(data)) is not None:
            connection.send(reply)

    def _reply(self, request: bytes) -> bytes | None:
        command = request[:-3].decode("latin-1")
        if frame_request(command) != request:
            return None
        self.asked.append(command)
        reply = self.replies.get(command, "NAK")
        return pi30_reply(reply) if isinstance(reply, str) else reply


def pi30_reply(text: str) -> bytes:
    return frame_request("(" + text)


class _Udp:
    def __init__(self, bench: Bench) -> None:
        self.bench = bench

    def sendto(self, _data, target) -> None:
        self.bench.note("announce", target[0])
        for stick in self.bench.sticks:
            if target[0] in (BROADCAST, stick.address):
                stick.announced()

    def close(self) -> None:
        pass


class Bench:
    def __init__(self, sticks, **config) -> None:
        self.sticks = list(sticks)
        self.tape: list[tuple[float, str, str]] = []
        self.started_at = 0.0
        self._ports = 0
        self.closings: list[str] = []
        self.hub = EybondAtHub(
            HubConfig(**config),
            ip_provider=lambda: "10.0.0.2",
            clock=lambda: asyncio.get_running_loop().time(),
            on_diag=lambda text: self.closings.append(text) if "closing: " in text else None,
        )
        for stick in self.sticks:
            stick.bench = self

    def next_port(self) -> int:
        self._ports += 1
        return self._ports

    @property
    def now(self) -> float:
        return asyncio.get_running_loop().time() - self.started_at

    def note(self, who: str, what: str) -> None:
        self.tape.append((round(self.now, 1), who, what))

    def of(self, who: str) -> list[tuple[float, str]]:
        return [(at, what) for at, name, what in self.tape if name == who]

    async def until(self, predicate, limit_s: float = 120.0) -> float:
        """Seconds since the start when `predicate` came true."""
        end = self.now + limit_s
        while not predicate():
            assert self.now < end, f"not within {limit_s} s; tape: {self.tape[-20:]}"
            await asyncio.sleep(0.05)
        return self.now


def run_bench(bench_sticks, scenario, **config) -> Bench:
    """Starts a hub with `config`, runs `scenario(bench)`, stops the hub."""
    loop = VirtualLoop()

    async def datagram(*_a, **_k):
        return _Udp(bench), None

    async def server(*_a, **_k):
        return _Server()

    async def main() -> None:
        bench.started_at = loop.time()
        await bench.hub.start()
        try:
            await scenario(bench)
        finally:
            await bench.hub.stop()
            for task in asyncio.all_tasks() - {asyncio.current_task()}:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    loop.create_datagram_endpoint = datagram
    clock = type("Clock", (), {"monotonic": staticmethod(loop.time)})
    bench = Bench(bench_sticks, **config)
    try:
        with patch.object(asyncio, "start_server", server), patch.object(line_gate, "time", clock):
            loop.run_until_complete(main())
    finally:
        loop.close()
    return bench
