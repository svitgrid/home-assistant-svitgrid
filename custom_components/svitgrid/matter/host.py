"""Serves a station's Matter Wi-Fi sockets from Home Assistant.

The shape is `tuya/host.py`'s. The differences come from Matter: the device
belongs to the host that paired it, and Home Assistant's Matter server keeps
its keys, its address and a live subscription. So this host holds no
connection. It reads the values the subscription brought, every `interval`,
and posts them.

The API names the sockets to serve under `matterSockets` in the poll config,
and a pairing to run under `matterPairing`. A socket that leaves the list is
no longer served, but the device stays in Home Assistant: this host never
removes a node, so an empty list caused by an error can't unpair a home.

The stored document holds the sockets, the energy counters and the pairings
already attempted. It never holds a setup code.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from ..tuya.host import UNKNOWN_SOCKET, EnergyIntegrator
from .adapter import (
    CODE_INVALID,
    HOST_NOT_READY,
    NO_ON_OFF,
    TIMEOUT,
    CommissionedNode,
    MatterFailure,
    OnChange,
)
from .clusters import (
    NodeView,
    SocketValues,
    choose_endpoints,
    clean_setup_code,
    product_ids,
    read_socket,
)

_LOGGER = logging.getLogger(__name__)

# Pairings remembered, so that none is attempted twice.
_PAIRINGS_KEPT = 20
# A result the API did not take is dropped after this. The pairing itself
# lives for at most 15 minutes.
_RESULT_KEPT = timedelta(hours=1)
_CODE_ATTEMPTS = 3
_READINGS_MAX = 64


class MatterAdapter(Protocol):
    """Home Assistant's Matter integration: an `adapter.HaMatterAdapter`."""

    def ready(self) -> bool: ...

    async def commission(self, code: str) -> CommissionedNode: ...

    def node(self, node_id: int) -> NodeView | None: ...

    async def switch(self, node_id: int, endpoint: int, on: bool) -> None: ...

    def watch(self, sockets: set[tuple[int, int]], on_change: OnChange) -> None: ...

    def unwatch(self) -> None: ...


class MatterStore(Protocol):
    """This integration's storage for the host: one JSON document."""

    async def async_load(self) -> dict[str, Any] | None: ...

    async def async_save(self, data: dict[str, Any]) -> None: ...


# Each answers the HTTP status, and raises when the API can't be reached.
FetchCode = Callable[[str], Awaitable[tuple[int, str | None]]]
PostResult = Callable[[str, dict[str, Any]], Awaitable[int]]
PostReadings = Callable[[list[dict[str, Any]]], Awaitable[None]]


@dataclass
class _Socket:
    smart_device_id: str
    node_id: int
    endpoint: int
    power_endpoint: int | None
    energy: EnergyIntegrator
    on: bool | None = None

    def entry(self) -> dict[str, Any]:
        return {
            "id": self.smart_device_id,
            "nodeId": str(self.node_id),
            "endpoint": self.endpoint,
            "powerEndpoint": self.power_endpoint,
        }


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_entry(entry: Any) -> tuple[str, int, int, int | None] | None:
    """One `matterSockets` entry, or None for one this host can't serve."""
    if not isinstance(entry, dict):
        return None
    sid, node, endpoint = entry.get("id"), entry.get("nodeId"), entry.get("endpoint")
    power = entry.get("powerEndpoint")
    if not isinstance(sid, str) or not sid or not _is_int(endpoint):
        return None
    if not isinstance(node, str) or not (node.isascii() and node.isdigit()):
        return None
    return sid, int(node), endpoint, power if _is_int(power) else None


def _final(status: int) -> bool:
    """Whether the API settled a request, so that a repeat changes nothing."""
    return status < 500 and status not in (408, 429)


class MatterHost:
    """Serves the sockets the API lists for this integration."""

    def __init__(
        self,
        *,
        store: MatterStore,
        adapter: MatterAdapter,
        fetch_code: FetchCode,
        post_result: PostResult,
        post_readings: PostReadings,
        interval: timedelta = timedelta(seconds=30),
        retry_delay: float = 2.0,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._adapter = adapter
        self._fetch_code = fetch_code
        self._post_result = post_result
        self._post_readings = post_readings
        self._interval = interval
        self._retry_delay = retry_delay
        self._now = now or (lambda: datetime.now(UTC))
        self._sockets: dict[str, _Socket] = {}
        self._energy: dict[str, float] = {}
        # Every pairing attempted, by id: `{at, result, posted}`.
        self._pairings: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._busy = asyncio.Lock()
        self._posting_results = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._pairing_task: asyncio.Task[None] | None = None
        self._pairing_queue: list[str] = []
        self._posts: set[asyncio.Task[None]] = set()

    @property
    def served_ids(self) -> list[str]:
        return list(self._sockets)

    async def load(self) -> None:
        """Reads the stored document, once."""
        if self._loaded:
            return
        self._loaded = True
        data = await self._store.async_load() or {}
        self._energy = {k: float(v) for k, v in (data.get("energy") or {}).items()}
        self._pairings = dict(data.get("pairings") or {})
        for record in self._pairings.values():
            if record["result"] is None:
                # Home Assistant stopped during the pairing, and nobody knows
                # how it ended. A pairing is attempted once.
                record["result"] = {"ok": False, "reason": TIMEOUT}
        self._apply_entries(data.get("sockets") or [])

    async def apply_config(self, entries: Any, pairing: Any = None) -> None:
        """Takes the poll config's `matterSockets` and `matterPairing`. An
        absent list means none: the API lists a socket only for its host."""
        await self.load()
        before = [s.entry() for s in self._sockets.values()]
        self._apply_entries(entries if isinstance(entries, list) else [])
        if [s.entry() for s in self._sockets.values()] != before:
            await self._save()
        pairing_id = pairing.get("pairingId") if isinstance(pairing, dict) else None
        if isinstance(pairing_id, str) and pairing_id:
            await self._start_pairing(pairing_id)

    def _apply_entries(self, entries: list[Any]) -> None:
        sockets: dict[str, _Socket] = {}
        for parsed in map(_parse_entry, entries):
            if parsed is None:
                continue
            sid, node_id, endpoint, power_endpoint = parsed
            held = self._sockets.get(sid)
            if held is None or (held.node_id, held.endpoint) != (node_id, endpoint):
                held = _Socket(
                    sid,
                    node_id,
                    endpoint,
                    power_endpoint,
                    EnergyIntegrator(start_wh=self._energy.get(sid, 0.0)),
                )
            held.power_endpoint = power_endpoint
            sockets[sid] = held
        self._sockets = sockets
        self._watch()

    def _watch(self) -> None:
        self._adapter.watch(
            {(s.node_id, s.endpoint) for s in self._sockets.values()}, self._on_change
        )

    async def _save(self) -> None:
        await self._store.async_save(
            {
                "sockets": [s.entry() for s in self._sockets.values()],
                "energy": dict(self._energy),
                "pairings": self._pairings,
            }
        )

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        tasks = [t for t in (self._task, self._pairing_task, *self._posts) if t is not None]
        self._task = self._pairing_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._adapter.unwatch()

    async def _run(self) -> None:
        await self.load()
        while True:
            await self.tick()
            await asyncio.sleep(self._interval.total_seconds())

    async def tick(self) -> None:
        """One pass: read every socket, then post. Also posts the pairing
        results the API has not taken yet."""
        if self._busy.locked():
            return
        async with self._busy:
            try:
                self._watch()
                counted = dict(self._energy)
                readings = [self._read(s) for s in self._sockets.values()]
                if self._energy != counted:
                    await self._save()
                for i in range(0, len(readings), _READINGS_MAX):
                    await self._post_readings(readings[i : i + _READINGS_MAX])
            except Exception:  # noqa: BLE001
                # A failed pass must not stop the loop. The next pass retries.
                _LOGGER.debug("Matter pass failed", exc_info=True)
        await self._post_results()

    def _read(self, s: _Socket) -> dict[str, Any]:
        node = self._adapter.node(s.node_id)
        values = SocketValues()
        if node is not None and node.available:
            values = read_socket(node, s.endpoint, s.power_endpoint)
        now = self._now()
        if values.on is None:
            # Away, or without the On/Off endpoint it was paired with.
            s.energy.forget()
            return self._reading(s, now, values, reachable=False)
        s.on = values.on
        if values.power_w is not None and not values.counts_energy:
            s.energy.add(values.power_w, now)
            self._energy[s.smart_device_id] = s.energy.wh
        return self._reading(s, now, values, reachable=True)

    def _reading(
        self, s: _Socket, at: datetime, values: SocketValues, *, reachable: bool
    ) -> dict[str, Any]:
        energy_wh = values.energy_wh
        if reachable and not values.counts_energy:
            energy_wh = self._energy.get(s.smart_device_id)
        reading = {
            "smartDeviceId": s.smart_device_id,
            "on": bool(s.on),
            "at": at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "reachable": reachable,
            "powerW": values.power_w,
            "voltageV": values.voltage_v,
            "currentMa": values.current_ma,
            "energyWh": energy_wh,
        }
        return {k: v for k, v in reading.items() if v is not None}

    def _on_change(self, node_id: int, endpoint: int) -> None:
        """A socket turned on or off, by anyone: the cloud hears at once."""
        for s in self._sockets.values():
            if (s.node_id, s.endpoint) == (node_id, endpoint):
                before = s.on
                reading = self._read(s)
                if s.on != before:
                    self._post_soon(reading)

    def _post_soon(self, reading: dict[str, Any]) -> None:
        async def post() -> None:
            with contextlib.suppress(Exception):
                await self._post_readings([reading])

        task = asyncio.get_running_loop().create_task(post())
        self._posts.add(task)
        task.add_done_callback(self._posts.discard)

    async def execute_set_state(self, smart_device_id: str, on: bool) -> dict[str, Any]:
        """Runs a delivered `set_state` and returns the ack result. Raises
        `MatterFailure` when the socket can't be switched."""
        await self.load()
        s = self._sockets.get(smart_device_id)
        if s is None:
            raise MatterFailure(UNKNOWN_SOCKET)
        await self._adapter.switch(s.node_id, s.endpoint, on)
        # The subscription may bring the new state after the command's answer.
        self._post_soon({**self._read(s), "on": on, "reachable": True})
        s.on = on
        return {"on": on}

    async def _start_pairing(self, pairing_id: str) -> None:
        if pairing_id in self._pairings:
            return
        self._pairings[pairing_id] = {
            "at": self._now().isoformat(),
            "result": None,
            "posted": False,
        }
        while len(self._pairings) > _PAIRINGS_KEPT:
            del self._pairings[next(iter(self._pairings))]
        # Saved before the attempt, so that a restart does not repeat it.
        await self._save()
        self._pairing_queue.append(pairing_id)
        # One at a time, and never in the caller: the poll must not wait.
        if self._pairing_task is None or self._pairing_task.done():
            self._pairing_task = asyncio.get_running_loop().create_task(self._pair_queued())

    async def _pair_queued(self) -> None:
        while self._pairing_queue:
            await self._pair(self._pairing_queue.pop(0))

    async def _pair(self, pairing_id: str) -> None:
        try:
            result = await self._attempt(pairing_id)
        except MatterFailure as err:
            result = {"ok": False, "reason": err.reason}
        except Exception as err:  # noqa: BLE001
            # The type only: the text may quote the setup code.
            _LOGGER.error("Matter pairing %s failed: %s", pairing_id, type(err).__name__)
            result = {"ok": False, "reason": HOST_NOT_READY}
        self._pairings[pairing_id]["result"] = result
        await self._save()
        await self._post_results()

    async def _attempt(self, pairing_id: str) -> dict[str, Any]:
        if not self._adapter.ready():
            raise MatterFailure(HOST_NOT_READY)
        code = clean_setup_code(await self._code(pairing_id))
        if code is None:
            raise MatterFailure(CODE_INVALID)
        node = await self._adapter.commission(code)
        chosen = choose_endpoints(node.attributes)
        if chosen is None:
            # It stays in Home Assistant, where the user can remove it.
            raise MatterFailure(NO_ON_OFF)
        vendor_id, product_id = product_ids(node.attributes)
        return {
            "ok": True,
            "nodeId": str(node.node_id),
            "endpoint": chosen.on_off,
            "powerEndpoint": chosen.power,
            "vendorId": vendor_id,
            "productId": product_id,
        }

    async def _code(self, pairing_id: str) -> str | None:
        """The pairing's setup code. Raises `MatterFailure` when the pairing
        has expired or the API can't be reached."""
        for attempt in range(_CODE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(self._retry_delay)
            try:
                status, code = await self._fetch_code(pairing_id)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Matter setup code fetch failed: %s", type(err).__name__)
                continue
            if status == 200:
                return code
            if _final(status):
                break
        raise MatterFailure(TIMEOUT)

    async def _post_results(self) -> None:
        async with self._posting_results:
            for pairing_id, record in list(self._pairings.items()):
                if record["posted"] or record["result"] is None:
                    continue
                age = self._now() - datetime.fromisoformat(record["at"])
                settled = age > _RESULT_KEPT
                if not settled:
                    try:
                        settled = _final(await self._post_result(pairing_id, record["result"]))
                    except Exception as err:  # noqa: BLE001 - the next pass retries
                        _LOGGER.debug("Matter pairing result not sent: %s", type(err).__name__)
                if settled:
                    record["posted"] = True
                    await self._save()
