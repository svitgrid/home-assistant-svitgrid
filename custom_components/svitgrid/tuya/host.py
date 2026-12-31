"""Serves a station's Tuya Wi-Fi sockets from Home Assistant (svitgrid D-4127).

A port of the phone's `TuyaSocketLoop` (svitgrid
apps/mobile/lib/features/smart_devices/tuya/tuya_socket_loop.dart), which
controls the same sockets in production. The API names Home Assistant as the
controller of a station's sockets only when this integration's version can
serve them; it then lists them under `tuyaSockets` in the poll config.

The host keeps one connection per socket, reads its status every
`interval`, keeps its pushes, and posts readings. A socket that stopped
answering is looked for by its LAN broadcast. A key counts as refused only
when the broadcast came from this socket's own device id, because the old
address may now belong to another device. Then the key is fetched once more
before the socket is reported.

The socket list with each socket's name, the keys and the energy counters
are kept in this integration's storage, so the sockets keep working on an
island, with no cloud. The host also keeps each socket's 5-minute readings
(`history.py`) and today's energy, which the app reads over the LAN on an
island (`tuya_lan.py`). A local key is never logged, and never leaves the
host in a snapshot.

A power clamp (an entry of kind `meter`, svitgrid D-2592) is read the same way
and never switched. The host posts its raw numbers, and keeps their meaning
(`meter.py`) for the app on an island.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .errors import TuyaError, TuyaKeyRefusedError
from .history import SocketHistory
from .meter import meter_from_dps, next_meter_state, raw_numbers, stored_state

_LOGGER = logging.getLogger(__name__)

# The reasons a `set_state` fails, as the phone acks them.
UNKNOWN_SOCKET = "unknown_socket"
SOCKET_NOT_FOUND = "socket_not_found"
KEY_REFUSED = "key_refused"
SOCKET_TIMEOUT = "socket_timeout"

_VERSIONS = ("3.3", "3.4", "3.5")
_NAME_MAX = 100


class TuyaCommandFailure(Exception):
    """A `set_state` the socket could not run. `reason` goes into the ack."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TuyaLink(Protocol):
    """One open connection to a socket: a `tuya.device.TuyaDevice`."""

    @property
    def version(self) -> Any: ...

    @property
    def is_closed(self) -> bool: ...

    async def status(self) -> dict[str, Any]: ...

    async def set_switch(self, on: bool) -> Any: ...

    def add_push_listener(self, cb: Callable[[dict[str, Any]], None]) -> Callable[[], None]: ...

    async def close(self) -> None: ...


class TuyaStore(Protocol):
    """This integration's storage for the host: one JSON document."""

    async def async_load(self) -> dict[str, Any] | None: ...

    async def async_save(self, data: dict[str, Any]) -> None: ...


Connect = Callable[[str, str, str, str | None], Awaitable[TuyaLink]]
Discover = Callable[[str, float], Awaitable[str | None]]
FetchKey = Callable[[str], Awaitable[dict[str, Any] | None]]
PostReadings = Callable[[list[dict[str, Any]]], Awaitable[None]]


@dataclass
class TuyaDps:
    """The data points of a metering socket, with their scales applied.

    DP 1 is the relay, 18 the current in mA, 19 the power in 0.1 W and 20 the
    voltage in 0.1 V (the J17 and most `cz` sockets). A value of the wrong
    type reads as absent.
    """

    on: bool | None = None
    power_w: float | None = None
    voltage_v: float | None = None
    current_ma: float | None = None

    @classmethod
    def parse(cls, dps: dict[str, Any]) -> TuyaDps:
        def scaled(v: Any, div: float) -> float | None:
            if isinstance(v, bool) or not isinstance(v, int | float):
                return None
            return v / div

        on = dps.get("1")
        return cls(
            on=on if isinstance(on, bool) else None,
            power_w=scaled(dps.get("19"), 10),
            voltage_v=scaled(dps.get("20"), 10),
            current_ma=scaled(dps.get("18"), 1),
        )

    def merge(self, newer: TuyaDps) -> TuyaDps:
        """These values, with each one `newer` carries replacing the old one."""
        return TuyaDps(
            on=newer.on if newer.on is not None else self.on,
            power_w=newer.power_w if newer.power_w is not None else self.power_w,
            voltage_v=newer.voltage_v if newer.voltage_v is not None else self.voltage_v,
            current_ma=newer.current_ma if newer.current_ma is not None else self.current_ma,
        )


class EnergyIntegrator:
    """A counter in Wh built from power samples (trapezoid rule).

    The J17 has no energy data point. A gap longer than `max_gap` adds
    nothing, because the power during it is unknown. The counter never goes
    down.
    """

    def __init__(self, start_wh: float = 0.0, max_gap: timedelta = timedelta(minutes=10)) -> None:
        self.wh = start_wh
        self._max_gap = max_gap
        self._last_w: float | None = None
        self._last_at: datetime | None = None

    def add(self, power_w: float, at: datetime) -> None:
        last_at, last_w = self._last_at, self._last_w
        if last_at is not None and at <= last_at:
            return
        if last_at is not None and last_w is not None and at - last_at <= self._max_gap:
            hours = (at - last_at).total_seconds() / 3600
            self.wh += (last_w + power_w) / 2 * hours
        self._last_w = power_w
        self._last_at = at

    def forget(self) -> None:
        """Ends the current segment, as after the socket stopped answering."""
        self._last_w = None
        self._last_at = None


@dataclass
class _Session:
    smart_device_id: str
    tuya_device_id: str
    ip: str | None
    energy: EnergyIntegrator
    link: TuyaLink | None = None
    remove_push: Callable[[], None] | None = None
    connecting: asyncio.Future[TuyaLink | None] | None = None
    dps: TuyaDps = field(default_factory=TuyaDps)
    state: str = "connecting"
    key_refused_at: datetime | None = None
    metered: bool = False
    name: str | None = None
    entry_version: str | None = None
    last_seen: datetime | None = None
    power_at: datetime | None = None
    # Whether the last read or switch reached the socket; None before any.
    reached: bool | None = None
    # A power clamp: its raw numbers since this connection opened, and what
    # they mean.
    is_meter: bool = False
    raw: dict[str, int | float] = field(default_factory=dict)
    meter: dict[str, Any] | None = None

    def reading(self, at: datetime, *, reachable: bool) -> dict[str, Any]:
        self.metered = self.metered or self.dps.power_w is not None
        r: dict[str, Any] = {
            "smartDeviceId": self.smart_device_id,
            **({} if self.is_meter else {"on": bool(self.dps.on)}),
            "at": at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "reachable": reachable,
        }
        if reachable and self.is_meter:
            r["meterDps"] = dict(self.raw)
        elif reachable:
            if self.dps.power_w is not None:
                r["powerW"] = self.dps.power_w
            if self.dps.voltage_v is not None:
                r["voltageV"] = self.dps.voltage_v
            if self.dps.current_ma is not None:
                r["currentMa"] = self.dps.current_ma
            if self.metered:
                r["energyWh"] = self.energy.wh
        if self.ip:
            r["ip"] = self.ip
        version = _version_label(self.link)
        if version is not None:
            r["protocolVersion"] = version
        return r

    async def close_link(self) -> None:
        if self.remove_push is not None:
            self.remove_push()
            self.remove_push = None
        link, self.link = self.link, None
        if link is not None:
            with contextlib.suppress(Exception):
                await link.close()


def _is_num(v: Any) -> bool:
    return not isinstance(v, bool) and isinstance(v, int | float)


def _zone(name: str | None) -> tzinfo:
    """The station's time zone; UTC when it is unknown or invalid."""
    if name:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Unknown time zone %r; today's socket energy uses UTC", name)
    return UTC


def _version_label(link: TuyaLink | None) -> str | None:
    if link is None:
        return None
    v = getattr(link, "version", None)
    label = getattr(v, "label", None) or getattr(v, "value", None) or v
    return label if isinstance(label, str) and label in _VERSIONS else None


class TuyaHost:
    """Serves the sockets the API lists for this integration."""

    def __init__(
        self,
        *,
        store: TuyaStore,
        fetch_key: FetchKey,
        post_readings: PostReadings,
        connect: Connect,
        discover: Discover,
        interval: timedelta = timedelta(seconds=30),
        discover_wait: float = 8.0,
        key_retry_after: timedelta = timedelta(minutes=15),
        now: Callable[[], datetime] | None = None,
        history_store: TuyaStore | None = None,
        tz: str | None = None,
    ) -> None:
        self._store = store
        self._fetch_key = fetch_key
        self._post_readings = post_readings
        self._connect = connect
        self._discover = discover
        self._interval = interval
        self._discover_wait = discover_wait
        self._key_retry_after = key_retry_after
        self._now = now or (lambda: datetime.now(UTC))
        self._sessions: dict[str, _Session] = {}
        self._keys: dict[str, dict[str, Any]] = {}
        self._energy: dict[str, float] = {}
        # The counter's value when the station's local day began, per socket.
        self._day: dict[str, dict[str, Any]] = {}
        # Each clamp's last state, for its day's energy over a restart.
        self._meters: dict[str, dict[str, Any]] = {}
        self._history_store = history_store
        self._history = SocketHistory()
        self._tz: tzinfo = _zone(tz)
        self._loaded = False
        self._busy = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    @property
    def served_ids(self) -> list[str]:
        return list(self._sessions)

    def state_of(self, smart_device_id: str) -> str | None:
        s = self._sessions.get(smart_device_id)
        return s.state if s else None

    async def load(self) -> None:
        """Reads the stored list, keys and counters, once."""
        if self._loaded:
            return
        self._loaded = True
        data = await self._store.async_load() or {}
        self._keys = dict(data.get("keys") or {})
        self._energy = {k: float(v) for k, v in (data.get("energy") or {}).items()}
        self._day = {
            k: {"date": v["date"], "wh": float(v["wh"])}
            for k, v in (data.get("day") or {}).items()
            if isinstance(v, dict) and isinstance(v.get("date"), str) and _is_num(v.get("wh"))
        }
        self._meters = {
            k: state
            for k, v in (data.get("meters") or {}).items()
            if (state := stored_state(v)) is not None
        }
        if self._history_store is not None:
            self._history.load(await self._history_store.async_load())
        await self._apply_entries(data.get("sockets") or [], save=False)

    async def apply_config(self, entries: Any) -> None:
        """Takes the poll config's `tuyaSockets`. An absent list means none:
        the API lists the sockets only for their controller."""
        await self.load()
        await self._apply_entries(entries if isinstance(entries, list) else [], save=True)

    async def _apply_entries(self, entries: list[Any], *, save: bool) -> None:
        wanted: dict[str, dict[str, Any]] = {}
        for e in entries:
            if not isinstance(e, dict):
                continue
            sid, tid = e.get("id"), e.get("tuyaDeviceId")
            if isinstance(sid, str) and sid and isinstance(tid, str) and tid:
                wanted[sid] = e
        for sid in list(self._sessions):
            if sid not in wanted:
                # Removed, or another controller serves it now: let go of the
                # socket, which accepts only a few connections.
                await self._sessions.pop(sid).close_link()
                self._keys.pop(sid, None)
                self._day.pop(sid, None)
                self._meters.pop(sid, None)
        self._history.forget_except(set(wanted))
        for sid, e in wanted.items():
            ip = e.get("ip") if isinstance(e.get("ip"), str) else None
            s = self._sessions.get(sid)
            if s is None or s.tuya_device_id != e["tuyaDeviceId"]:
                if s is not None:
                    await s.close_link()
                    # Another clamp has counters of its own.
                    self._meters.pop(sid, None)
                s = self._sessions[sid] = _Session(
                    smart_device_id=sid,
                    tuya_device_id=e["tuyaDeviceId"],
                    ip=ip,
                    energy=EnergyIntegrator(start_wh=self._energy.get(sid, 0.0)),
                    name=None if s is None else s.name,
                    # A socket that measured power before the restart.
                    metered=sid in self._day,
                    meter=self._meters.get(sid),
                )
            elif s.ip is None and ip:
                s.ip = ip
            # The display name, for the app on an island. An entry without
            # one (an API that predates the field) keeps the name known.
            name = e.get("name")
            if isinstance(name, str) and name.strip():
                s.name = name.strip()[:_NAME_MAX]
            if s.name is not None:
                wanted[sid] = {**e, "name": s.name}
            s.is_meter = e.get("kind") == "meter"
            version = e.get("protocolVersion")
            s.entry_version = version if version in _VERSIONS else None
        self._entries = list(wanted.values())
        if save:
            await self._save()

    async def _save(self) -> None:
        await self._store.async_save(
            {
                "sockets": getattr(self, "_entries", []),
                "keys": self._keys,
                "energy": {sid: s.energy.wh for sid, s in self._sessions.items()},
                "day": dict(self._day),
                "meters": {
                    sid: s.meter for sid, s in self._sessions.items() if s.is_meter and s.meter
                },
            }
        )

    async def _save_history(self) -> None:
        if self._history_store is not None and self._history.take_dirty():
            await self._history_store.async_save(self._history.to_json())

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for s in self._sessions.values():
            await s.close_link()

    async def _run(self) -> None:
        await self.load()
        while True:
            await self.tick()
            await asyncio.sleep(self._interval.total_seconds())

    async def tick(self) -> None:
        """One pass: read every socket, then post."""
        if self._busy.locked():
            return
        async with self._busy:
            try:
                readings = []
                for s in list(self._sessions.values()):
                    r = await self._read(s)
                    if r is not None:
                        readings.append(r)
                await self._post(readings)
                if readings:
                    await self._save()
                await self._save_history()
            except Exception:  # noqa: BLE001
                # A failed pass must not stop the loop. The next pass retries.
                _LOGGER.debug("Tuya pass failed", exc_info=True)

    async def execute_set_state(
        self, smart_device_id: str, on: bool, ip: str | None = None
    ) -> dict[str, Any]:
        """Runs a delivered `set_state` and returns the ack result. Raises
        `TuyaCommandFailure` when the socket cannot be switched."""
        await self.load()
        s = self._sessions.get(smart_device_id)
        if s is None or s.is_meter:
            raise TuyaCommandFailure(UNKNOWN_SOCKET)
        if s.ip is None and ip:
            s.ip = ip
        link = await self._ensure_connected(s, refuse_retry_wait=True)
        if link is None:
            raise TuyaCommandFailure(KEY_REFUSED if s.state == "key_refused" else SOCKET_NOT_FOUND)
        try:
            await link.set_switch(on)
        except TuyaError as err:
            await s.close_link()
            raise TuyaCommandFailure(SOCKET_TIMEOUT) from err
        s.dps = s.dps.merge(TuyaDps(on=on))
        s.last_seen = self._now()
        s.reached = True
        asyncio.get_running_loop().create_task(
            self._post_quietly([s.reading(self._now(), reachable=True)])
        )
        return {"on": on}

    async def _read(self, s: _Session) -> dict[str, Any] | None:
        for attempt in (1, 2):
            link = await self._ensure_connected(s)
            if link is None:
                s.energy.forget()
                s.reached = False
                return s.reading(self._now(), reachable=False)
            try:
                self._apply(s, await link.status())
                s.reached = True
                return s.reading(self._now(), reachable=True)
            except TuyaError:
                # The connection broke: one more try at once, as step 1 of
                # the recovery ladder.
                await s.close_link()
                if attempt == 2:
                    s.energy.forget()
                    s.reached = False
                    return s.reading(self._now(), reachable=False)
        return None

    def _apply_meter(self, s: _Session, raw: dict[str, Any]) -> None:
        now = self._now()
        s.raw.update(raw_numbers(raw))
        s.last_seen = now
        reading = meter_from_dps(s.raw)
        s.meter = next_meter_state(
            s.meter, reading, now, lambda at: self._local_date(at).isoformat()
        )
        self._history.add(s.smart_device_id, now, power_w=reading.get("powerW"))

    def _apply(self, s: _Session, raw: dict[str, Any]) -> None:
        if s.is_meter:
            self._apply_meter(s, raw)
            return
        dps = TuyaDps.parse(raw)
        now = self._now()
        s.dps = s.dps.merge(dps)
        s.last_seen = now
        if dps.power_w is not None:
            s.metered = True
            s.power_at = now
            self._roll_day(s, now)
            s.energy.add(dps.power_w, now)
        self._history.add(
            s.smart_device_id,
            now,
            power_w=dps.power_w,
            voltage_v=dps.voltage_v,
            current_a=dps.current_ma / 1000 if dps.current_ma is not None else None,
        )

    def _local_date(self, at: datetime) -> date:
        return at.astimezone(self._tz).date()

    def _roll_day(self, s: _Session, now: datetime) -> None:
        """Starts today's energy from the counter's value at the first power
        sample of each local day. The segment across midnight counts for the
        new day."""
        today = self._local_date(now).isoformat()
        day = self._day.get(s.smart_device_id)
        if day is None or day["date"] != today:
            self._day[s.smart_device_id] = {"date": today, "wh": s.energy.wh}

    def _today_kwh(self, s: _Session) -> float | None:
        if not s.metered:
            return None
        day = self._day.get(s.smart_device_id)
        if day is None or day["date"] != self._local_date(self._now()).isoformat():
            return 0.0
        return max(0.0, s.energy.wh - day["wh"]) / 1000

    def snapshot(self, smart_device_id: str) -> dict[str, Any] | None:
        """What the host knows of one socket, for the app on an island: never
        its key. `reachable` is None until the host has tried it."""
        s = self._sessions.get(smart_device_id)
        if s is None:
            return None
        held = self._keys.get(smart_device_id) or {}
        held_version = held.get("protocolVersion")
        return {
            "id": s.smart_device_id,
            **({"isMeter": True, "meter": s.meter} if s.is_meter else {}),
            "name": s.name,
            "tuyaDeviceId": s.tuya_device_id,
            "ip": s.ip,
            "protocolVersion": _version_label(s.link)
            or (held_version if held_version in _VERSIONS else None)
            or s.entry_version,
            "reachable": s.reached,
            "lastSeen": s.last_seen,
            "on": s.dps.on,
            "powerW": s.dps.power_w,
            "voltageV": s.dps.voltage_v,
            "currentA": s.dps.current_ma / 1000 if s.dps.current_ma is not None else None,
            "powerAt": s.power_at,
            "todayEnergyKwh": self._today_kwh(s),
        }

    def snapshots(self) -> list[dict[str, Any]]:
        return [snap for sid in self._sessions if (snap := self.snapshot(sid)) is not None]

    def readings(
        self, smart_device_id: str, from_dt: datetime, to_dt: datetime
    ) -> list[dict[str, Any]] | None:
        """The socket's 5-minute averages that start in [from_dt, to_dt), or
        None for a socket this host does not serve."""
        if smart_device_id not in self._sessions:
            return None
        return self._history.points(smart_device_id, from_dt, to_dt)

    async def _ensure_connected(
        self, s: _Session, *, refuse_retry_wait: bool = False
    ) -> TuyaLink | None:
        if s.link is not None and not s.link.is_closed:
            return s.link
        if s.connecting is None:
            s.connecting = asyncio.ensure_future(self._connect_ladder(s, refuse_retry_wait))
            s.connecting.add_done_callback(lambda _f: setattr(s, "connecting", None))
        return await asyncio.shield(s.connecting)

    async def _connect_ladder(self, s: _Session, refuse_retry_wait: bool) -> TuyaLink | None:
        if (
            s.state == "key_refused"
            and not refuse_retry_wait
            and s.key_refused_at is not None
            and self._now() - s.key_refused_at < self._key_retry_after
        ):
            return None
        s.state = "connecting"
        key = await self._key(s)
        if key is None:
            s.state = "not_found"
            return None
        if s.ip:
            try:
                return self._connected(s, await self._open(s.ip, s, key))
            except TuyaError:
                # Silence or a refusal at the old address proves nothing about
                # the key: the router may have given it to another device.
                pass
        found = await self._discover(s.tuya_device_id, self._discover_wait)
        if found is None:
            s.state = "not_found"
            return None
        s.ip = found
        try:
            return self._connected(s, await self._open(found, s, key))
        except TuyaKeyRefusedError:
            # The broadcast came from this socket and it refuses the key. Fetch
            # the key once more: it changes when the socket is paired again.
            self._keys.pop(s.smart_device_id, None)
            key = await self._key(s)
            if key is None:
                s.state = "not_found"
                return None
            try:
                return self._connected(s, await self._open(found, s, key))
            except TuyaKeyRefusedError:
                s.state = "key_refused"
                s.key_refused_at = self._now()
                return None
            except TuyaError:
                s.state = "not_found"
                return None
        except TuyaError:
            s.state = "not_found"
            return None

    async def _key(self, s: _Session) -> dict[str, Any] | None:
        held = self._keys.get(s.smart_device_id)
        if held and held.get("tuyaDeviceId") == s.tuya_device_id and held.get("localKey"):
            return held
        try:
            fresh = await self._fetch_key(s.smart_device_id)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Tuya key fetch failed for %s", s.smart_device_id)
            return None
        if not fresh or not isinstance(fresh.get("localKey"), str) or not fresh["localKey"]:
            return None
        self._keys[s.smart_device_id] = {
            "tuyaDeviceId": fresh.get("tuyaDeviceId") or s.tuya_device_id,
            "localKey": fresh["localKey"],
            "protocolVersion": fresh.get("protocolVersion"),
        }
        await self._save()
        return self._keys[s.smart_device_id]

    async def _open(self, ip: str, s: _Session, key: dict[str, Any]) -> TuyaLink:
        version = key.get("protocolVersion")
        return await self._connect(
            ip, s.tuya_device_id, key["localKey"], version if version in _VERSIONS else None
        )

    def _connected(self, s: _Session, link: TuyaLink) -> TuyaLink:
        s.link = link
        # Values from before the break must not pass for new ones.
        s.raw = {}
        s.state = "connected"
        s.key_refused_at = None
        version = _version_label(link)
        held = self._keys.get(s.smart_device_id)
        if held is not None and version is not None:
            held["protocolVersion"] = version

        def on_push(dps: dict[str, Any]) -> None:
            before = s.dps.on
            self._apply(s, dps)
            # A press on the socket's own button reaches the cloud at once.
            if s.dps.on is not None and s.dps.on != before:
                asyncio.get_running_loop().create_task(
                    self._post_quietly([s.reading(self._now(), reachable=True)])
                )

        with contextlib.suppress(Exception):
            s.remove_push = link.add_push_listener(on_push)
        return link

    async def _post(self, readings: list[dict[str, Any]]) -> None:
        for i in range(0, len(readings), 64):
            await self._post_readings(readings[i : i + 64])

    async def _post_quietly(self, readings: list[dict[str, Any]]) -> None:
        with contextlib.suppress(Exception):
            await self._post(readings)
