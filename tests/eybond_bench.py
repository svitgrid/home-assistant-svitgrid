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

BROADCAST = "255.255.255.255"
SERIAL = "99432604107106"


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
                if timeout > 0:
                    # A timer a hair ahead would spin for ever. A plain 0 is
                    # work that is ready, and takes no time.
                    self.now += max(1e-6, timeout)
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
        self.forgotten = False
        self.buf = b""
        self.task = asyncio.ensure_future(bench.hub._on_connection(self.reader, self))

    # the hub's end
    def get_extra_info(self, _name):
        return (self.stick.address, self.port)

    def write(self, data: bytes) -> None:
        self.bench.note(self.stick.name, data.hex())
        if self.open and not self.stick.powerless and not self.forgotten:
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
        # Where it hears an announce. Behind a router not where it dials from.
        self.lan = address
        self.powerless = False
        # Whether an announce reaches it while it is connected.
        self.redials = True
        self.dial_after = 0.5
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
        asyncio.get_running_loop().call_later(self.dial_after, self.answer_announce)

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
        """The hub's end of the old connection stays open, and nobody answers."""
        self.powerless = False
        if self.connection is not None:
            self.connection.forgotten = True
        self.connection = None
        self.address = self.lan = address or self.address
        self.dial()

    def greet(self, connection: Connection) -> None:
        pass

    def received(self, connection: Connection, data: bytes) -> None:
        pass


class AnenjiStick(Stick):
    """AT text and bare Modbus. `silent` answers nothing, as a cold one can."""

    def __init__(self, name="anenji", address="10.0.0.9", *, serial=SERIAL, silent=False, **kw):
        super().__init__(name, address, **kw)
        self.silent, self.serial = silent, serial
        self.cut_to: int | None = None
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
            if frame.raw[1] == 0x10:
                self.table[address] = int.from_bytes(frame.raw[7:9], "big")
                body = frame.raw[:6]
                connection.send(body + crc16(body).to_bytes(2, "little"))
                continue
            words = [self.table.get(address + i, 0) for i in range(count)]
            body = bytes([1, 3, count * 2]) + b"".join(w.to_bytes(2, "big") for w in words)
            connection.send((body + crc16(body).to_bytes(2, "little"))[: self.cut_to])


class _Udp:
    def __init__(self, bench: Bench) -> None:
        self.bench = bench

    def sendto(self, _data, target) -> None:
        self.bench.note("announce", target[0])
        for stick in self.bench.sticks:
            if target[0] in (BROADCAST, stick.lan):
                stick.announced()

    def close(self) -> None:
        pass


class Cloud:
    """The vendor's server, as the relay sees it: it is the writer."""

    def __init__(self, bench: Bench) -> None:
        self.bench = bench
        self.reader = asyncio.StreamReader()

    def asks(self, request: bytes) -> None:
        self.reader.feed_data(request)

    def write(self, data: bytes) -> None:
        self.bench.note("cloud gets", data.hex())

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.reader.feed_eof()

    async def wait_closed(self) -> None:
        pass


class Bench:
    def __init__(self, sticks, **config) -> None:
        self.sticks = list(sticks)
        self.tape: list[tuple[float, str, str]] = []
        self.started_at = 0.0
        self._ports = 0
        self.clouds: list[Cloud] = []
        self.closings: list[str] = []
        self._config = config
        self.late_until_ms: dict[str, int] = {}
        self.hub = self.another_hub()
        for stick in self.sticks:
            stick.bench = self

    def another_hub(self) -> EybondAtHub:
        """As after a reload of the entry."""
        return EybondAtHub(
            HubConfig(**self._config),
            late_until_ms=self.late_until_ms,
            ip_provider=lambda: "10.0.0.2",
            clock=lambda: asyncio.get_running_loop().time(),
            on_diag=lambda text: self.closings.append(text) if "closing: " in text else None,
        )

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

    async def cloud(*_a, **_k):
        bench.clouds.append(Cloud(bench))
        return bench.clouds[-1].reader, bench.clouds[-1]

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
        with (
            patch.object(asyncio, "start_server", server),
            patch.object(asyncio, "open_connection", cloud),
            patch.object(line_gate, "time", clock),
        ):
            loop.run_until_complete(main())
    finally:
        loop.close()
    return bench
