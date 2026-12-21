"""The OCPP 1.6J central system on the LAN (svitgrid D-3732).

A port of the board's `ocpp_server.c` onto aiohttp, which Home Assistant
already runs. It is its own `aiohttp.web` site on port 8887, started and
stopped with the config entry, and only on a cloud station: a true island runs
no OCPP (owner, 2026-12-17), so `async_setup_entry` never builds one there.

- The charger list comes from the poll's `config.ocppChargers`. It is kept in
  Home Assistant's storage, so the chargers stay connected while the cloud is
  away. An empty or absent list refuses every charger.
- A charger connects to `ws://<Home Assistant>:8887/ocpp/<chargePointId>`
  with the subprotocol `ocpp1.6` (security profile 1: Basic auth, or the
  confirmed address for a charger without a password). A refused charger is
  closed with code 1008 and the refusal's name, as the board does.
- The host answers the charger's own calls itself and relays every connect,
  frame and close to `POST /api/v3/executors/ocpp-relay`, a batch at most
  every 2 seconds. While the cloud does not answer it keeps the newest 64
  events and counts the rest as `dropped`.
- An `evse_ocpp` command sends one call from the allowlist. Its ack carries
  the charger's answer (`responseFrame`), or a failure after 30 seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web

from .contract import (
    AUTH_OK,
    AUTH_UNKNOWN_ID,
    COMMAND_TIMEOUT_S,
    FRAME_MAX,
    PATH_PREFIX,
    PORT,
    SUBPROTOCOL,
    ChargerEntry,
    Session,
    ack_answered,
    ack_failed,
    answer_charger_call,
    auth_accepts,
    auth_check,
    build_call_frame,
    charger_id_from_path,
    command_parse,
    config_parse,
    event_close,
    event_connect,
    event_frame,
    iso_utc,
    upload_body,
    utf8_len,
)
from .queues import PendingCall, PendingCalls, RelayQueue

_LOGGER = logging.getLogger(__name__)

UPLOAD_GAP_S = 2.0  # the contract: a batch at most every 2 s
UPLOAD_BACKOFF_MAX_S = 60.0
UNKNOWN_ID_GAP_S = 60  # one unknown_id connect event per ID a minute
_UNKNOWN_SLOTS = 4
CLOSE_NORMAL = 1000
CLOSE_ABNORMAL = 1006
CLOSE_POLICY = 1008
CLOSE_TOO_BIG = 1009
_ACK_TRIES = 3

PostRelay = Callable[[dict], Awaitable[int]]
PostAck = Callable[[str, dict], Awaitable[int]]


def peer_ipv4(remote: str | None) -> str:
    """The connecting address as dotted IPv4; an IPv4-mapped IPv6 address
    is unwrapped. "0.0.0.0" for anything else, as the board writes an
    address it cannot read."""
    if not remote:
        return "0.0.0.0"
    try:
        ip = ipaddress.ip_address(remote.split("%", 1)[0])
    except ValueError:
        return "0.0.0.0"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip) if isinstance(ip, ipaddress.IPv4Address) else "0.0.0.0"


@dataclass
class _Conn:
    ws: web.WebSocketResponse
    auth: str
    peer_ip: str
    closing_by_host: bool = False
    replaced: bool = False


@dataclass
class _Slot:
    entry: ChargerEntry
    session: Session = field(default_factory=Session)
    conn: _Conn | None = None


class OcppHost:
    """One integration entry's OCPP central system."""

    def __init__(
        self,
        *,
        post_relay: PostRelay,
        post_ack: PostAck,
        executor_version: str | None = None,
        host: str = "0.0.0.0",
        port: int = PORT,
        store: Any = None,
        clock: Callable[[], float] = time.time,
        command_timeout_s: float = COMMAND_TIMEOUT_S,
        upload_gap_s: float = UPLOAD_GAP_S,
        queue_cap: int | None = None,
    ) -> None:
        self._post_relay = post_relay
        self._post_ack = post_ack
        self._executor_version = executor_version
        self._host = host
        self._port = port
        self._store = store
        self._clock = clock
        self._timeout_s = command_timeout_s
        self._upload_gap_s = upload_gap_s
        self.queue = RelayQueue() if queue_cap is None else RelayQueue(queue_cap)
        self.pending = PendingCalls()
        self._slots: list[_Slot] = []
        self._unknown: dict[str, float] = {}
        self._runner: web.AppRunner | None = None
        self._task: asyncio.Task | None = None
        self._ack_tasks: set[asyncio.Task] = set()
        self._wake = asyncio.Event()
        self._config_raw: list | None = None
        self.listening = False

    # ── lifecycle ────────────────────────────────────────────────────

    @property
    def port(self) -> int:
        """The bound port (the real one when created with port 0)."""
        if self._runner is not None:
            for site in self._runner.sites:
                server = getattr(site, "_server", None)
                if server is not None and server.sockets:
                    return server.sockets[0].getsockname()[1]
        return self._port

    @property
    def chargers(self) -> list[ChargerEntry]:
        return [s.entry for s in self._slots]

    async def start(self) -> None:
        """Loads the stored list, binds the port and starts the upload loop.
        A port another program holds is logged; the entry keeps working
        without OCPP."""
        if self._store is not None:
            try:
                stored = await self._store.async_load()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("OCPP: could not read the stored charger list")
                stored = None
            if isinstance(stored, dict):
                await self.apply_config(stored.get("ocppChargers"), persist=False)
        app = web.Application()
        app.router.add_get(PATH_PREFIX + "{tail:.*}", self._ws_handler)
        self._runner = web.AppRunner(app, handle_signals=False, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._host, self._port, reuse_address=True)
        try:
            await site.start()
            self.listening = True
            _LOGGER.info("OCPP: listening on port %s", self.port)
        except OSError as err:
            _LOGGER.error(
                "OCPP: port %s is taken (%s); OCPP chargers cannot connect", self._port, err
            )
        self._task = asyncio.get_running_loop().create_task(self._loop(), name="svitgrid_ocpp")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        for slot in self._slots:
            if slot.conn is not None:
                slot.conn.closing_by_host = True
                with contextlib.suppress(Exception):
                    await slot.conn.ws.close(code=CLOSE_NORMAL)
        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None
        self.listening = False
        for t in list(self._ack_tasks):
            t.cancel()

    # ── config ───────────────────────────────────────────────────────

    async def apply_config(self, raw: Any, *, persist: bool = True) -> None:
        """Applies the cloud's `ocppChargers` (absent or not a list: none).
        A charger whose entry did not change keeps its connection, its
        session and its pending calls. The others are closed and their calls
        fail with `not_connected`."""
        fresh = config_parse(raw)
        if [s.entry for s in self._slots] == fresh:
            return
        old = {s.entry.charge_point_id: s for s in self._slots}
        nxt: list[_Slot] = []
        for entry in fresh:
            prev = old.get(entry.charge_point_id)
            if prev is not None and prev.entry == entry:
                nxt.append(prev)
                del old[entry.charge_point_id]
            else:
                nxt.append(_Slot(entry))
        self._slots = nxt
        for gone in old.values():
            for call in self.pending.take_for_charger(gone.entry.charge_point_id):
                self._ack(call.command_id, ack_failed("not_connected"), call.ctx)
            if gone.conn is not None:
                gone.conn.closing_by_host = True
                gone.conn.replaced = False
                self._close_soon(gone.conn, gone.entry.charge_point_id)
        _LOGGER.info(
            "OCPP: %d charger(s): %s",
            len(fresh),
            ", ".join(
                f"{e.charge_point_id} ({'password' if e.password else 'pinned address' if e.pinned_ip else 'not confirmed'})"
                for e in fresh
            )
            or "none",
        )
        if persist and self._store is not None:
            try:
                await self._store.async_save(
                    {"ocppChargers": raw if isinstance(raw, list) and fresh else []}
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("OCPP: could not store the charger list")

    def _close_soon(self, conn: _Conn, cp_id: str) -> None:
        async def _close() -> None:
            with contextlib.suppress(Exception):
                await conn.ws.close(code=CLOSE_NORMAL)

        task = asyncio.get_running_loop().create_task(_close(), name=f"svitgrid_ocpp_close_{cp_id}")
        self._ack_tasks.add(task)
        task.add_done_callback(self._ack_tasks.discard)

    def _slot(self, cp_id: str) -> _Slot | None:
        for s in self._slots:
            if s.entry.charge_point_id == cp_id:
                return s
        return None

    # ── relay events ─────────────────────────────────────────────────

    def _at(self) -> str:
        return iso_utc(self._clock())

    def _queue(self, event: dict | None) -> None:
        if event is not None:
            self.queue.push(event)
            self._wake.set()

    def _unknown_report_due(self, cp_id: str) -> bool:
        """An unknown ID is reported at most once a minute, so a stranger that
        retries every second cannot flood the queue."""
        now = self._clock()
        seen = self._unknown.get(cp_id)
        if seen is not None and now - seen < UNKNOWN_ID_GAP_S:
            return False
        if seen is None and len(self._unknown) >= _UNKNOWN_SLOTS:
            oldest = min(self._unknown, key=self._unknown.__getitem__)
            del self._unknown[oldest]
        self._unknown[cp_id] = now
        return True

    # ── the WebSocket ────────────────────────────────────────────────

    async def _ws_handler(self, request: web.Request) -> web.StreamResponse:
        cp_id = charger_id_from_path(request.path)
        peer = peer_ipv4(request.remote)
        ws = web.WebSocketResponse(protocols=(SUBPROTOCOL,), max_msg_size=64 * 1024)
        await ws.prepare(request)

        auth, _ = (
            auth_check(self.chargers, cp_id, request.headers.get("Authorization"), peer)
            if cp_id
            else (AUTH_UNKNOWN_ID, None)
        )
        if cp_id and (auth != AUTH_UNKNOWN_ID or self._unknown_report_due(cp_id)):
            self._queue(event_connect(self._at(), cp_id, peer, auth))
        slot = self._slot(cp_id) if cp_id else None
        if not auth_accepts(auth) or slot is None:
            if cp_id and auth != AUTH_UNKNOWN_ID:
                self._queue(event_close(self._at(), cp_id, CLOSE_POLICY, auth, True))
            _LOGGER.warning("OCPP: refused %s from %s: %s", cp_id or "(bad path)", peer, auth)
            await ws.close(code=CLOSE_POLICY, message=auth.encode())
            return ws

        conn = _Conn(ws, auth, peer)
        old = slot.conn
        slot.conn = conn
        if old is not None:
            # The same charger again: the older connection is stale.
            old.replaced = True
            self._close_soon(old, cp_id)
        _LOGGER.info("OCPP: connected %s from %s (%s)", cp_id, peer, auth)

        too_big = False
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                text = msg.data
                if utf8_len(text) > FRAME_MAX:
                    too_big = True
                    conn.closing_by_host = True
                    await ws.close(code=CLOSE_TOO_BIG, message=b"frame_too_long")
                    break
                await self._on_frame(cp_id, conn, text)
        finally:
            self._on_close(cp_id, conn, ws.close_code, too_big)
        return ws

    async def _on_frame(self, cp_id: str, conn: _Conn, text: str) -> None:
        slot = self._slot(cp_id)
        if slot is None or slot.conn is not conn:
            return
        self._queue(event_frame(self._at(), cp_id, True, text))
        try:
            msg = json.loads(text)
        except (ValueError, RecursionError):
            msg = None
        call = self.pending.match(cp_id, msg) if isinstance(msg, list) else None
        if call is not None:
            ack = ack_answered(text) or ack_failed("bad_answer")
            self._ack(call.command_id, ack, call.ctx)
            _LOGGER.info("OCPP: command %s answered by %s", call.command_id, cp_id)
            return
        answer = answer_charger_call(slot.session, text, int(self._clock()))
        if answer is None:
            return
        self._queue(event_frame(self._at(), cp_id, False, answer))
        with contextlib.suppress(Exception):
            await conn.ws.send_str(answer)

    def _on_close(self, cp_id: str, conn: _Conn, code: int | None, too_big: bool) -> None:
        slot = self._slot(cp_id)
        current = slot is not None and slot.conn is conn
        if current:
            slot.conn = None
        if conn.replaced:
            return
        if too_big:
            self._queue(event_close(self._at(), cp_id, CLOSE_TOO_BIG, "frame_too_long", True))
        elif conn.closing_by_host:
            self._queue(event_close(self._at(), cp_id, CLOSE_NORMAL, None, True))
        else:
            c = code if isinstance(code, int) and 1000 <= code <= 4999 else CLOSE_ABNORMAL
            self._queue(event_close(self._at(), cp_id, c, None, False))
        if current:
            for call in self.pending.take_for_charger(cp_id):
                self._ack(call.command_id, ack_failed("not_connected"), call.ctx)
        _LOGGER.info("OCPP: closed %s", cp_id)

    # ── evse_ocpp ────────────────────────────────────────────────────

    async def handle_command(self, cmd: dict, envelope_check: dict | None = None) -> None:
        """Sends one cloud-built call, or acks why not. The ack of a sent call
        follows when the charger answers or the call times out."""
        command_id = cmd.get("commandId") if isinstance(cmd.get("commandId"), str) else ""
        oc, error = command_parse(cmd)
        if error is not None or oc is None:
            self._ack(command_id, ack_failed(error or "bad_command"), envelope_check)
            return
        slot = self._slot(oc.charge_point_id)
        if slot is None or slot.entry.device_id != oc.charger_id:
            error = "unknown_charger"
        elif not slot.entry.confirmed:
            error = "not_confirmed"
        elif slot.conn is None or slot.conn.auth != AUTH_OK:
            error = "not_connected"
        elif self.pending.has(command_id):
            error = "bad_command"  # the same command twice
        if error is not None:
            _LOGGER.warning("OCPP: command %s (%s) not sent: %s", command_id, oc.action, error)
            self._ack(command_id, ack_failed(error), envelope_check)
            return
        uid = self.pending.add(
            command_id, oc.charge_point_id, self._clock() + self._timeout_s, envelope_check
        )
        if uid is None:
            self._ack(command_id, ack_failed("send_failed"), envelope_check)
            return
        frame = build_call_frame(uid, oc.action, oc.payload)
        if frame is None:
            self.pending.remove(command_id)
            self._ack(command_id, ack_failed("bad_command"), envelope_check)
            return
        self._queue(event_frame(self._at(), oc.charge_point_id, False, frame))
        try:
            await slot.conn.ws.send_str(frame)
        except Exception as err:  # noqa: BLE001
            # Not sent: fail it now, not after 30 s.
            if self.pending.remove(command_id) is not None:
                _LOGGER.warning("OCPP: command %s not sent: %s", command_id, err)
                self._ack(command_id, ack_failed("send_failed"), envelope_check)
            return
        _LOGGER.info(
            "OCPP: command %s: %s sent to %s as %s", command_id, oc.action, oc.charge_point_id, uid
        )

    def _ack(self, command_id: str, body: dict | None, envelope_check: Any) -> None:
        if not command_id or body is None:
            return
        full = dict(body)
        if isinstance(envelope_check, dict) and envelope_check:
            full["envelopeCheck"] = envelope_check
        if self._executor_version:
            full["executorVersion"] = self._executor_version
        task = asyncio.get_running_loop().create_task(
            self._send_ack(command_id, full), name=f"svitgrid_ocpp_ack_{command_id}"
        )
        self._ack_tasks.add(task)
        task.add_done_callback(self._ack_tasks.discard)

    async def _send_ack(self, command_id: str, body: dict) -> None:
        for attempt in range(_ACK_TRIES):
            try:
                status = await self._post_ack(command_id, body)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("OCPP: ack of %s failed: %s", command_id, err)
                status = 0
            if 200 <= status < 500:
                if status >= 400:
                    _LOGGER.warning("OCPP: ack of %s refused (%s)", command_id, status)
                return
            await asyncio.sleep(2.0 * (attempt + 1))

    # ── uploads and timeouts ─────────────────────────────────────────

    def expire_calls(self) -> list[PendingCall]:
        gone = self.pending.expire(self._clock())
        for call in gone:
            _LOGGER.warning("OCPP: command %s: no answer in %ss", call.command_id, self._timeout_s)
            self._ack(call.command_id, ack_failed("timeout"), call.ctx)
        return gone

    async def upload_once(self) -> bool:
        """Sends one batch. False when the cloud did not take it."""
        batch = self.queue.take(self._at())
        if not batch:
            return True
        body = upload_body(batch)
        if body is None:
            return True
        try:
            status = await self._post_relay(body)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("OCPP: relay upload failed: %s", err)
            status = 0
        if 200 <= status < 300:
            return True
        if status == 400:
            # The contract: a batch the API refuses is dropped, so one bad
            # event cannot block the queue.
            _LOGGER.warning("OCPP: relay upload refused (400): %d events dropped", len(batch))
            return True
        _LOGGER.warning("OCPP: relay upload failed (%s); kept for the next try", status)
        self.queue.put_back(batch)
        return False

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        backoff = self._upload_gap_s
        next_upload = 0.0
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
            self._wake.clear()
            try:
                self.expire_calls()
                now = loop.time()
                if now < next_upload or self.queue.waiting == 0:
                    continue
                if await self.upload_once():
                    backoff = self._upload_gap_s
                elif backoff < UPLOAD_BACKOFF_MAX_S:
                    backoff = min(backoff * 2, UPLOAD_BACKOFF_MAX_S)
                next_upload = loop.time() + backoff
            except Exception:  # noqa: BLE001
                _LOGGER.exception("OCPP: loop iteration failed")
