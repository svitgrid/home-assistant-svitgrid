"""A LAN connection to one Tuya Wi-Fi device.

Port of `packages/tuya_local/lib/src/device.dart` in the svitgrid monorepo.
That client is proven on a J17 plug (3.5) and an older socket (3.3).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from typing import Any

from .codec import TuyaCmd, TuyaCodec, TuyaMessage, TuyaRequest, TuyaVersion
from .errors import (
    TuyaClosedError,
    TuyaError,
    TuyaKeyRefusedError,
    TuyaProtocolError,
    TuyaTimeoutError,
    TuyaUnreachableError,
)

_LOGGER = logging.getLogger(__name__)

# Default TCP port of the Tuya local protocol.
TUYA_LOCAL_PORT = 6668

# Versions tried, in order, when `TuyaDevice.connect` gets no version.
AUTO_DETECT_ORDER = (TuyaVersion.V35, TuyaVersion.V34, TuyaVersion.V33)

# Pushes kept for a reader that falls behind; the oldest go first.
_PUSH_QUEUE_SIZE = 64

_END = object()


class TuyaPushStream:
    """An async iterator over the data points the device pushes.

    It starts collecting when created and ends when the connection closes.
    Call `close` to stop it earlier.
    """

    def __init__(self, owner: TuyaDevice) -> None:
        self._owner = owner
        self._queue: asyncio.Queue[Any] = asyncio.Queue(_PUSH_QUEUE_SIZE)
        self._ended = False

    def _put(self, item: Any) -> None:
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(item)

    def _end(self) -> None:
        if not self._ended:
            self._ended = True
            self._put(_END)

    def close(self) -> None:
        """Stops this stream."""
        self._owner._streams.discard(self)
        self._end()

    def __aiter__(self) -> TuyaPushStream:
        return self

    async def __anext__(self) -> dict[str, Any]:
        item = await self._queue.get()
        if item is _END:
            self._put(_END)  # Later calls end too.
            raise StopAsyncIteration
        return item


class _Waiter:
    __slots__ = ("future", "match")

    def __init__(self, match: Callable[[TuyaMessage], bool], future: asyncio.Future) -> None:
        self.match = match
        self.future = future


class TuyaDevice:
    """A LAN connection to one Tuya Wi-Fi device.

    Follows tinytuya (MIT) for payloads and the 3.4 and 3.5 session-key
    negotiation. A device accepts only a few connections at a time, so keep
    one open and `close` it when done.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        codec: TuyaCodec,
        device_id: str,
        timeout: float,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._codec = codec
        self.device_id = device_id
        self.timeout = timeout
        self._waiter: _Waiter | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._handshaking = True
        # Set while the reader waits for the handshake to switch keys.
        self._paused: asyncio.Event | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._streams: set[TuyaPushStream] = set()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._reader_task = asyncio.get_running_loop().create_task(
            self._read_loop(), name=f"tuya-read-{device_id}"
        )

    def __repr__(self) -> str:
        return f"TuyaDevice({self.device_id}, version={self.version}, closed={self._closed})"

    @property
    def version(self) -> TuyaVersion:
        """Returns the protocol version in use."""
        return self._codec.version

    @property
    def is_closed(self) -> bool:
        """Returns True once the connection is closed."""
        return self._closed

    def pushes(self) -> TuyaPushStream:
        """Returns a stream of the data points the device pushes on its own.

        STATUS messages (command 8) carry them, such as power readings or a
        switch changed by its button. Each call returns a new stream.
        """
        stream = TuyaPushStream(self)
        if self._closed:
            stream._end()
        else:
            self._streams.add(stream)
        return stream

    def add_push_listener(self, callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Calls `callback` with each push. Returns a function that removes it."""
        self._listeners.append(callback)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(callback)

        return remove

    @classmethod
    async def connect(
        cls,
        ip: str,
        device_id: str,
        local_key: str | bytes,
        version: TuyaVersion | str | None = None,
        *,
        port: int = TUYA_LOCAL_PORT,
        timeout: float = 5.0,  # noqa: ASYNC109 - per-answer limit, not a call deadline
        heartbeat_interval: float | None = None,
    ) -> TuyaDevice:
        """Connects and proves the key.

        3.4 and 3.5 negotiate a session key; 3.3 reads the status once. With
        no `version`, tries 3.5, 3.4 and 3.3 in turn, each on a new
        connection. `heartbeat_interval` (seconds) sends HEART_BEAT to keep
        the connection open: devices close idle ones after about 30 s.

        Raises `TuyaUnreachableError` when the TCP connection fails and
        `TuyaKeyRefusedError` when the device accepts TCP but rejects or
        ignores the handshake (wrong key or version). After connect, a
        command with no answer raises `TuyaTimeoutError`.
        """
        key = local_key.encode("utf-8") if isinstance(local_key, str) else bytes(local_key)
        if len(key) != 16:
            raise ValueError("the local key must be 16 characters")
        if version is not None:
            return await cls._connect_once(
                ip, port, device_id, key, TuyaVersion(version), timeout, heartbeat_interval
            )
        errors: list[TuyaError] = []
        for v in AUTO_DETECT_ORDER:
            try:
                device = await cls._connect_once(
                    ip, port, device_id, key, v, timeout, heartbeat_interval
                )
            except TuyaUnreachableError:
                raise
            except TuyaError as err:
                _LOGGER.debug("Tuya %s at %s: %s did not answer: %s", device_id, ip, v, err)
                errors.append(err)
            else:
                return device
        detail = "; ".join(str(e) for e in errors)
        if all(isinstance(e, TuyaTimeoutError) for e in errors):
            raise TuyaTimeoutError(f"no protocol version answered: {detail}")
        raise TuyaKeyRefusedError(f"no protocol version accepted the key: {detail}")

    @classmethod
    async def _connect_once(
        cls,
        ip: str,
        port: int,
        device_id: str,
        key: bytes,
        version: TuyaVersion,
        timeout: float,  # noqa: ASYNC109
        heartbeat_interval: float | None,
    ) -> TuyaDevice:
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_connection(ip, port)
        except TimeoutError:
            raise TuyaUnreachableError(f"{ip}:{port}: connect timed out") from None
        except OSError as err:
            raise TuyaUnreachableError(f"{ip}:{port}: {err.strerror or err}") from None
        device = cls(reader, writer, TuyaCodec(version=version, local_key=key), device_id, timeout)
        try:
            await device._handshake()
        except BaseException:
            await device.close()
            raise
        device._handshaking = False
        if heartbeat_interval is not None:
            device._heartbeat_task = asyncio.get_running_loop().create_task(
                device._heartbeat_loop(heartbeat_interval), name=f"tuya-heartbeat-{device_id}"
            )
        return device

    async def _handshake(self) -> None:
        if self.version == TuyaVersion.V33:
            await self.status()
            return
        resp = await self._request(
            self._codec.negotiation_start(os.urandom(16)),
            lambda m: m.cmd == TuyaCmd.SESS_KEY_NEG_RESP,
            "session key negotiation",
        )
        self._writer.write(self._codec.negotiation_finish(resp))
        # Frames that came behind the answer use the session key.
        paused, self._paused = self._paused, None
        self._on_data(b"")
        if paused is not None:
            paused.set()

    async def status(self) -> dict[str, Any]:
        """Reads all data points, such as `{"1": True, "19": 125}`."""
        req = TuyaRequest.query(self.version, self.device_id)
        async with self._lock:
            m = await self._request(
                self._codec.encode(req.cmd, req.payload), lambda m: m.cmd == req.cmd, "status"
            )
        dps = m.dps
        if dps is None:
            raise TuyaProtocolError(f"status answer of {len(m.payload)} bytes has no data points")
        return dps

    async def set_dps(self, dps: dict[str, Any]) -> None:
        """Sets data points and waits for the device to acknowledge."""
        req = TuyaRequest.control(self.version, self.device_id, dps)
        async with self._lock:
            await self._request(
                self._codec.encode(req.cmd, req.payload), lambda m: m.cmd == req.cmd, "control"
            )

    async def set_switch(self, on: bool, *, dp: int = 1) -> None:
        """Switches a relay on or off. Most sockets use data point 1."""
        await self.set_dps({str(dp): on})

    async def heartbeat(self) -> None:
        """Sends HEART_BEAT and waits for its answer."""
        req = TuyaRequest.heartbeat(self.device_id)
        async with self._lock:
            await self._request(
                self._codec.encode(req.cmd, req.payload),
                lambda m: m.cmd == TuyaCmd.HEART_BEAT,
                "heartbeat",
            )

    async def _heartbeat_loop(self, interval: float) -> None:
        while not self._closed:
            await asyncio.sleep(interval)
            with contextlib.suppress(TuyaError):
                await self.heartbeat()

    async def _request(
        self, frame: bytes, match: Callable[[TuyaMessage], bool], what: str
    ) -> TuyaMessage:
        if self._closed:
            raise TuyaClosedError("the connection is closed")
        waiter = _Waiter(match, asyncio.get_running_loop().create_future())
        self._waiter = waiter
        try:
            async with asyncio.timeout(self.timeout):
                self._writer.write(frame)
                await self._writer.drain()
                return await waiter.future
        except TimeoutError:
            msg = f"{self.version} {what}: no answer in {round(self.timeout * 1000)} ms"
            # A J17 plug (3.5) accepted TCP and then stayed silent to a wrong
            # key on every version (live check, 2026-12-19). The device is
            # reachable, so silence during the handshake means a wrong key or
            # version.
            if self._handshaking:
                raise TuyaKeyRefusedError(msg) from None
            raise TuyaTimeoutError(msg) from None
        except ConnectionError as err:
            raise TuyaClosedError(f"socket error: {err}") from None
        finally:
            if self._waiter is waiter:
                self._waiter = None

    async def _read_loop(self) -> None:
        try:
            while True:
                while self._paused is not None:
                    await self._paused.wait()
                data = await self._reader.read(65536)
                if not data:
                    self._on_eof()
                    return
                self._on_data(data)
        except OSError as err:
            self._on_socket_error(err)

    def _on_data(self, data: bytes) -> None:
        if self._closed:
            return
        try:
            msgs = self._codec.feed(data)
        except TuyaError as err:
            self._fail(err)
            self._shutdown()
            return
        for m in msgs:
            if self._handshaking and m.cmd == TuyaCmd.SESS_KEY_NEG_RESP:
                # Hold further reads until the handshake switches keys.
                self._paused = asyncio.Event()
            w = self._waiter
            if w is not None and not w.future.done() and w.match(m):
                self._waiter = None
                w.future.set_result(m)
                continue
            dps = m.dps
            if dps is not None:
                self._deliver(dps)

    def _deliver(self, dps: dict[str, Any]) -> None:
        for stream in list(self._streams):
            stream._put(dict(dps))
        for callback in list(self._listeners):
            try:
                callback(dict(dps))
            except Exception:
                _LOGGER.exception("Tuya %s: push listener failed", self.device_id)

    def _on_socket_error(self, err: OSError) -> None:
        if self._closed:
            return
        # A device that resets the connection during the handshake refuses
        # the key, as one that closes it does.
        if self._handshaking:
            self._fail(TuyaKeyRefusedError(f"{self.version}: the device reset the connection"))
        else:
            self._fail(TuyaClosedError(f"socket error: {err}"))
        self._shutdown()

    def _on_eof(self) -> None:
        if self._closed:
            return
        if self._handshaking:
            self._fail(
                TuyaKeyRefusedError(
                    f"{self.version}: the device closed the connection during the handshake"
                )
            )
        else:
            self._fail(TuyaClosedError("the device closed the connection"))
        self._shutdown()

    def _fail(self, err: TuyaError) -> None:
        w, self._waiter = self._waiter, None
        if w is not None and not w.future.done():
            w.future.set_exception(err)

    def _shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._fail(TuyaClosedError("the connection is closed"))
        if self._heartbeat_task is not None and self._heartbeat_task is not asyncio.current_task():
            self._heartbeat_task.cancel()
        if self._paused is not None:
            self._paused.set()
        self._writer.close()
        for stream in list(self._streams):
            stream._end()
        self._streams.clear()
        self._listeners.clear()

    async def close(self) -> None:
        """Closes the connection. Safe to call more than once."""
        self._shutdown()
        current = asyncio.current_task()
        tasks = [
            t
            for t in (self._reader_task, self._heartbeat_task)
            if t is not None and t is not current
        ]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks)
        with contextlib.suppress(OSError, TimeoutError):
            async with asyncio.timeout(1):
                await self._writer.wait_closed()
