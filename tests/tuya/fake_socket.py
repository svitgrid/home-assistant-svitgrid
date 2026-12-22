"""A fake Tuya Wi-Fi socket on loopback, for tests.

Port of `test/support/fake_tuya_server.dart` in the svitgrid monorepo
(`packages/tuya_local`). It speaks 3.3, 3.4 or 3.5 like the J17 plug: data
point 1 is the relay, 18 to 20 are current, power and voltage.

On a frame it cannot check (wrong key or version) it stays silent, as the
real J17 plug did on 2026-12-19, or closes the connection with
`close_on_bad_frame`.

Tests that use it need the `socket_enabled` fixture.

    fake = await FakeTuyaSocket.start(TuyaVersion.V35)
    device = await TuyaDevice.connect("127.0.0.1", fake.device_id, fake.local_key,
                                      port=fake.port)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from typing import Any

from custom_components.svitgrid.tuya import TuyaCmd, TuyaCodec, TuyaError, TuyaVersion

FAKE_LOCAL_KEY = "0123456789abcdef"
FAKE_DEVICE_ID = "bf0123456789abcdefgh"


class _Conn:
    def __init__(self, writer: asyncio.StreamWriter, codec: TuyaCodec) -> None:
        self.writer = writer
        self.codec = codec


class FakeTuyaSocket:
    """A loopback TCP server that plays one Tuya socket."""

    def __init__(
        self,
        version: TuyaVersion,
        local_key: str,
        device_id: str,
        *,
        silent: bool,
        close_on_bad_frame: bool,
        ignore_cmds: frozenset[int],
    ) -> None:
        self.version = TuyaVersion(version)
        self.local_key = local_key
        self.device_id = device_id
        # Never answers anything.
        self.silent = silent
        self.close_on_bad_frame = close_on_bad_frame
        # Commands it receives but never answers.
        self.ignore_cmds = ignore_cmds
        self.dps: dict[str, Any] = {"1": True, "18": 52, "19": 125, "20": 2301}
        self.received_cmds: list[int] = []
        self.connections = 0
        self._conns: set[_Conn] = set()
        self._server: asyncio.Server | None = None

    @classmethod
    async def start(
        cls,
        version: TuyaVersion | str,
        local_key: str = FAKE_LOCAL_KEY,
        device_id: str = FAKE_DEVICE_ID,
        *,
        silent: bool = False,
        close_on_bad_frame: bool = False,
        ignore_cmds: frozenset[int] | set[int] = frozenset(),
    ) -> FakeTuyaSocket:
        """Starts the fake on 127.0.0.1 and a free port."""
        f = cls(
            TuyaVersion(version),
            local_key,
            device_id,
            silent=silent,
            close_on_bad_frame=close_on_bad_frame,
            ignore_cmds=frozenset(ignore_cmds),
        )
        f._server = await asyncio.start_server(f._serve, "127.0.0.1", 0)
        return f

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.sockets[0].getsockname()[1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        conn = _Conn(
            writer,
            TuyaCodec(
                version=self.version,
                local_key=self.local_key.encode("utf-8"),
                device_side=True,
            ),
        )
        self._conns.add(conn)
        try:
            while data := await reader.read(65536):
                if not self._on_data(conn, data):
                    break
        except OSError:
            pass
        finally:
            self._conns.discard(conn)
            writer.close()

    def _on_data(self, conn: _Conn, data: bytes) -> bool:
        """Handles bytes. Returns False to close the connection."""
        if self.silent:
            return True
        while True:
            try:
                msgs = conn.codec.feed(data)
            except TuyaError:
                return not self.close_on_bad_frame
            if not msgs:
                return True
            for m in msgs:
                self.received_cmds.append(m.cmd)
                if m.cmd in self.ignore_cmds:
                    continue
                try:
                    if not self._handle(conn, m):
                        return False
                except TuyaError:
                    return not self.close_on_bad_frame
            data = b""

    def _handle(self, conn: _Conn, m: Any) -> bool:
        """Answers one message. Returns False to close the connection."""
        codec, w = conn.codec, conn.writer
        if m.cmd == TuyaCmd.SESS_KEY_NEG_START:
            w.write(codec.negotiation_respond(m, os.urandom(16)))
        elif m.cmd == TuyaCmd.SESS_KEY_NEG_FINISH:
            try:
                codec.negotiation_complete(m)
            except TuyaError:
                return False
        elif m.cmd in (TuyaCmd.DP_QUERY, TuyaCmd.DP_QUERY_NEW):
            w.write(codec.encode(m.cmd, self._status_json(self.dps)))
        elif m.cmd in (TuyaCmd.CONTROL, TuyaCmd.CONTROL_NEW):
            changed = dict(m.dps or {})
            self.dps.update(changed)
            w.write(codec.encode(m.cmd, b""))
            w.write(codec.encode(TuyaCmd.STATUS, self._status_json(changed)))
        elif m.cmd == TuyaCmd.HEART_BEAT:
            w.write(codec.encode(TuyaCmd.HEART_BEAT, b""))
        return True

    def _status_json(self, dps: dict[str, Any]) -> bytes:
        if self.version == TuyaVersion.V33:
            body: dict[str, Any] = {"devId": self.device_id, "dps": dps}
        else:
            body = {"protocol": 4, "t": 1797689481, "data": {"dps": dps}}
        return json.dumps(body, separators=(",", ":")).encode("utf-8")

    def push(self, dps: dict[str, Any]) -> None:
        """Sends a STATUS push to every connected client."""
        self.dps.update(dps)
        for c in list(self._conns):
            c.writer.write(c.codec.encode(TuyaCmd.STATUS, self._status_json(dps)))

    async def close(self) -> None:
        """Closes every connection and the server."""
        for c in list(self._conns):
            c.writer.close()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(2):
                    await self._server.wait_closed()
