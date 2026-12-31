"""Durable local SQLite store for produced readings (Sub-project 1)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from .local_time import local_day_of, local_day_window

_LOGGER = logging.getLogger(__name__)

ReadingListener = Callable[[dict[str, Any]], Awaitable[None]]

# Give-up ceiling for per-row send retries (0.17.1). A row that has failed
# this many times is permanently rejected server-side (per-item ok:false /
# batch 4xx) — before this cap existed, such rows were re-sent every 5s
# sender tick FOREVER (`attempts` was incremented but never read), and
# `ORDER BY ts ASC` let the poisoned oldest rows monopolize every batch.
# Prod measured 3 installs at ~17k no-op POSTs/day each. Transient 5xx and
# auth (401) failures deliberately do NOT increment attempts (see
# reading_sender), so an outage never burns this budget.
MAX_SEND_ATTEMPTS = 10

# Tracks db_paths whose schema has already been created in this process so that
# _create_schema (DDL) is not executed on every connection open.
_INITIALIZED: set[str] = set()


# The keys the island string check reads (telegram/strings.py).
_PV_POWER_KEYS = ("pvPower", "pvPower1", "pvPower2", "pvPower3", "pvPower4")


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    # PRAGMAs are connection-scoped; always apply them.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    if db_path not in _INITIALIZED:
        _create_schema(conn)
        _INITIALIZED.add(db_path)
    return conn


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS readings_raw (
            inverter_id     TEXT NOT NULL,
            ts              TEXT NOT NULL,
            payload         TEXT NOT NULL,
            sync_state      TEXT NOT NULL DEFAULT 'pending',
            attempts        INTEGER NOT NULL DEFAULT 0,
            last_attempt_at TEXT,
            PRIMARY KEY (inverter_id, ts)
        );
        CREATE INDEX IF NOT EXISTS idx_raw_sync ON readings_raw (sync_state, ts);
        CREATE INDEX IF NOT EXISTS idx_raw_inv_ts ON readings_raw (inverter_id, ts);

        CREATE TABLE IF NOT EXISTS readings_hourly (
            inverter_id  TEXT NOT NULL,
            hour_start   TEXT NOT NULL,
            sample_count INTEGER NOT NULL,
            avgs         TEXT NOT NULL,
            peaks        TEXT NOT NULL,
            energy       TEXT NOT NULL,
            PRIMARY KEY (inverter_id, hour_start)
        );

        CREATE TABLE IF NOT EXISTS readings_daily (
            inverter_id  TEXT NOT NULL,
            day          TEXT NOT NULL,
            sample_count INTEGER NOT NULL,
            avgs         TEXT NOT NULL,
            peaks        TEXT NOT NULL,
            energy       TEXT NOT NULL,
            PRIMARY KEY (inverter_id, day)
        );

        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

        CREATE TABLE IF NOT EXISTS grid_events (
            inverter_id  TEXT NOT NULL,
            confirmed_at TEXT NOT NULL,
            state        TEXT NOT NULL,
            signals_json TEXT,
            PRIMARY KEY (inverter_id, confirmed_at)
        );
        """
    )
    conn.commit()


def _from_second(second_iso: str) -> str:
    """A bound in whole seconds for a comparison with `readings_raw.ts`.

    SQLite compares the times as text, and most have a fraction: "10.3Z" is
    before "10Z". Without its "Z" the bound is before each time of its own
    second and after each earlier one, for both `ts >=` and `ts <`.
    """
    return second_iso.removesuffix("Z")


def _hours_from(second_iso: str, hours: int) -> str:
    at = datetime.fromisoformat(second_iso) + timedelta(hours=hours)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _median_gap_seconds(ts_list: list[str]) -> float | None:
    """Return the median gap in seconds between consecutive timestamps.

    ts_list must be sorted descending (newest first) — the same order returned
    by ``ORDER BY ts DESC``.  Returns None when fewer than 2 entries are given.
    """
    if len(ts_list) < 2:
        return None
    # Parse each ISO-8601 UTC timestamp, skipping malformed entries.
    parsed = []
    for ts in ts_list:
        with contextlib.suppress(ValueError, AttributeError):
            parsed.append(datetime.fromisoformat(ts.replace("Z", "+00:00")))
    if len(parsed) < 2:
        return None
    # Gaps between consecutive entries (list is desc → older − newer yields positive).
    gaps = [abs((parsed[i] - parsed[i + 1]).total_seconds()) for i in range(len(parsed) - 1)]
    # Median: sort and pick middle element (or average of two middle for even N).
    gaps_sorted = sorted(gaps)
    n = len(gaps_sorted)
    mid = n // 2
    if n % 2 == 1:
        return float(gaps_sorted[mid])
    return float((gaps_sorted[mid - 1] + gaps_sorted[mid]) / 2)


def history_box_inverters(state: dict | None) -> list[str]:
    """The `boxInverters` of a history-upload state, sorted; [] when none
    (svitgrid D-2313)."""
    ids = (state or {}).get("boxInverters")
    if not isinstance(ids, list):
        return []
    return sorted({i for i in ids if isinstance(i, str) and i})


# How long after the return a way-back upload keeps trying
# (`history_upload.GIVE_UP_AFTER`).
HISTORY_GIVE_UP_AFTER = timedelta(days=30)


def history_may_need_rows(state: dict | None, now: datetime) -> bool:
    """Whether a history-upload state could still send stored raw rows
    (svitgrid D-2341): an island, or an upload inside its 30-day window. The
    state does not say which inverters it covers, so any such state counts."""
    if not isinstance(state, dict):
        return False
    status = state.get("status")
    if status == "island":
        return True
    if status != "uploading":
        return False
    try:
        returned = datetime.fromisoformat(str(state.get("returnAt")).replace("Z", "+00:00"))
    except ValueError:
        return True
    if returned.tzinfo is None:
        returned = returned.replace(tzinfo=UTC)
    return now - returned <= HISTORY_GIVE_UP_AFTER


def history_keeps_inverters(state: dict | None) -> set[str]:
    """The box inverters whose rows a history-upload state still needs: those
    of an island or an upload in progress, none once it is done."""
    if not state or state.get("status") not in ("island", "uploading"):
        return set()
    return set(history_box_inverters(state))


class ReadingStore:
    """Tiered SQLite store. Sync `_*_sync` core; async wrappers offload to the
    HA executor so the event loop never blocks on disk I/O."""

    def __init__(self, hass: HomeAssistant | None, db_path: str) -> None:
        self._hass = hass
        self._db_path = db_path
        # Whether this entry uploads readings to the cloud. Default True so
        # non-island installs are unaffected; _start_local_store stamps it False
        # in pure island mode. Surfaced in sync_status() so the
        # panel can render "local only" instead of a false ⚠ pending-sync
        # warning — in island mode the cloud sender never runs, so readings
        # legitimately sit in sync_state='pending' forever.
        self.cloud_ingest_enabled: bool = True
        # Edge device id this store's lifecycle rows belong to, stamped by
        # _start_local_store from the config entry. readings.db is ONE file per
        # Home Assistant install (not per config entry), and `deprovisioned` is
        # terminal in LifecycleState — so an unscoped latch outlived the device
        # it was written about and muted the install forever, through restarts,
        # re-installs and re-pairing alike. None on the YAML path, which keeps
        # the pre-0.21.7 unscoped rows.
        self.device_id: str | None = None
        # One-shot guard: the legacy-row purge runs on the first scoped read,
        # not on every /lifecycle panel poll.
        self._legacy_lifecycle_purged: bool = False
        # Lazily created asyncio.Event — do NOT create at __init__ time because
        # that would bind to whatever loop happens to be current at construction,
        # which may differ from the running loop used by the sender.
        self._data_event: asyncio.Event | None = None
        # Awaited with each reading once it is written (island Telegram alerts).
        self._reading_listeners: list[ReadingListener] = []
        self._telemetry_listeners: list[Callable[[dict[str, Any]], None]] = []
        self.latest_telemetry: dict[str, dict[str, Any]] = {}

    def add_telemetry_listener(
        self, listener: Callable[[dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Subscribe to measured values from direct harvesters."""
        self._telemetry_listeners.append(listener)
        return lambda: self._telemetry_listeners.remove(listener)

    def add_reading_listener(self, listener: ReadingListener) -> Callable[[], None]:
        """Await `listener(reading)` after each append. Returns the remover."""
        self._reading_listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._reading_listeners.remove(listener)

        return remove

    def _ensure_event(self) -> asyncio.Event:
        """Return the data-available Event, creating it in the running loop on first use."""
        if self._data_event is None:
            self._data_event = asyncio.Event()
        return self._data_event

    def _signal_data_available(self) -> None:
        """Set the data-available event.  Must be called from the event-loop thread."""
        if self._data_event is not None:
            self._data_event.set()

    async def wait_for_data(self, wait_s: float) -> None:  # noqa: ASYNC109
        """Wait until a reading is appended or *wait_s* seconds elapse (never raises)."""
        event = self._ensure_event()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout=wait_s)
        event.clear()

    # ── sync core (unit-tested directly) ──────────────────────────────
    def _append_sync(self, reading: dict[str, Any]) -> None:
        ts = reading["timestamp"]
        inverter_id = reading["inverterId"]
        conn = _connect(self._db_path)
        try:
            # INSERT OR REPLACE resets sync_state='pending' and attempts=0 on
            # collision. This is intentional: the publisher emits each
            # (inverter_id, ts) exactly once, so a replace means a fresh
            # capture — not a re-queue of partially-synced state.
            conn.execute(
                "INSERT OR REPLACE INTO readings_raw "
                "(inverter_id, ts, payload, sync_state, attempts) "
                "VALUES (?, ?, ?, 'pending', 0)",
                (inverter_id, ts, json.dumps(reading, separators=(",", ":"))),
            )
            conn.commit()
        finally:
            conn.close()

    def _recent_sync(self, inverter_id: str, limit: int) -> list[dict[str, Any]]:
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT inverter_id, ts, payload, sync_state, attempts "
                "FROM readings_raw WHERE inverter_id = ? ORDER BY ts DESC LIMIT ?",
                (inverter_id, limit),
            )
            return [_row_to_dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def _count_by_state_sync(self) -> dict[str, int]:
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT sync_state, COUNT(*) c FROM readings_raw GROUP BY sync_state"
            )
            return {r["sync_state"]: r["c"] for r in cur.fetchall()}
        finally:
            conn.close()

    def _cap_boundary(self, now_iso: str, cap_s: int) -> str:
        from datetime import datetime, timedelta

        now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        return (now - timedelta(seconds=cap_s)).isoformat().replace("+00:00", "Z")

    def _get_sendable_sync(self, now_iso: str, cap_s: int, limit: int) -> list[dict]:
        floor = self._cap_boundary(now_iso, cap_s)
        conn = _connect(self._db_path)
        try:
            # `attempts < MAX_SEND_ATTEMPTS` is belt-and-braces: mark_failed
            # flips a row to 'skipped' at the cap, but legacy rows written
            # before 0.17.1 may sit at high attempts while still 'failed'.
            cur = conn.execute(
                "SELECT inverter_id, ts, payload, sync_state, attempts "
                "FROM readings_raw WHERE sync_state IN ('pending','failed') "
                "AND attempts < ? AND ts >= ? ORDER BY ts ASC LIMIT ?",
                (MAX_SEND_ATTEMPTS, floor, limit),
            )
            return [_row_to_dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def _mark_sent_sync(self, keys: list[tuple[str, str]]) -> None:
        conn = _connect(self._db_path)
        try:
            conn.executemany(
                "UPDATE readings_raw SET sync_state='sent' WHERE inverter_id=? AND ts=?",
                keys,
            )
            conn.commit()
        finally:
            conn.close()

    def _mark_failed_sync(self, keys: list[tuple[str, str]], now_iso: str) -> None:
        conn = _connect(self._db_path)
        try:
            # Give-up at the cap: the row stops being sendable and stops
            # head-of-line-blocking fresh readings behind it.
            conn.executemany(
                "UPDATE readings_raw SET "
                "sync_state = CASE WHEN attempts + 1 >= ? THEN 'skipped' ELSE 'failed' END, "
                "attempts = attempts + 1, "
                "last_attempt_at=? WHERE inverter_id=? AND ts=?",
                [(MAX_SEND_ATTEMPTS, now_iso, inv, ts) for (inv, ts) in keys],
            )
            conn.commit()
        finally:
            conn.close()

    def _skip_aged_sync(self, now_iso: str, cap_s: int) -> int:
        floor = self._cap_boundary(now_iso, cap_s)
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "UPDATE readings_raw SET sync_state='skipped' "
                "WHERE sync_state IN ('pending','failed') AND ts < ?",
                (floor,),
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def _hour_of(self, ts: str) -> str:
        return ts[:13] + ":00:00Z"  # "2026-06-24T10:..." → "2026-06-24T10:00:00Z"

    def _day_of(self, ts: str, tz_name: str | None = None) -> str:
        """The calendar date owning *ts*.

        With *tz_name* this is the HOUSEHOLD-LOCAL date -- the bucket key for
        ``readings_daily`` and the boundary for "today". Without it, the plain
        UTC prefix (the pre-fix behaviour), which every UTC household and the
        existing test suite still exercise.
        """
        if not tz_name or tz_name == "UTC":
            return ts[:10]  # "2026-06-24"
        return local_day_of(ts, tz_name)

    def _five_min_of(self, ts: str) -> str:
        # Floor a UTC ISO timestamp to its 5-minute bucket start.
        # "2026-06-24T10:17:30Z" → "2026-06-24T10:15:00Z"
        return ts[:14] + f"{(int(ts[14:16]) // 5) * 5:02d}:00Z"

    def _rollup_sync(self, now_iso: str, tz_name: str | None = None) -> dict[str, int]:
        from . import rollup as _r

        cur_hour = self._hour_of(now_iso)
        # Days are HOUSEHOLD-LOCAL: readings_daily is what the Month/Year bars
        # read, and a user's "day" is their wall clock, not UTC. Hours stay UTC
        # (an hour_start is an absolute instant); only the day bucket is local.
        cur_day = self._day_of(now_iso, tz_name)
        conn = _connect(self._db_path)
        hours = days = 0
        try:
            # COMPLETED hours: group raw rows whose hour < current hour
            buckets: dict[tuple[str, str], list[dict]] = {}
            of_cut_days: dict[tuple[str, str], dict] = {}
            for inv, start, rows_of_day in self._rows_by_local_day(conn, tz_name):
                stored = self._stored_of_cut_day(conn, inv, start, rows_of_day)
                of_cut_days |= {(inv, hour): energy for hour, energy in stored.items()}
                for ts, payload in rows_of_day:
                    if (hour := self._hour_of(ts)) < cur_hour:
                        buckets.setdefault((inv, hour), []).append({"payload": payload})
            for (inv, hour), rows in buckets.items():
                agg = _r.aggregate_hour(rows)
                self._keep_energy_of_whole_hour(conn, inv, hour, agg)
                _r.keep_counters(agg["energy"], of_cut_days.get((inv, hour), {}))
                conn.execute(
                    "INSERT OR REPLACE INTO readings_hourly "
                    "(inverter_id, hour_start, sample_count, avgs, peaks, energy) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        inv,
                        hour,
                        agg["sample_count"],
                        json.dumps(agg["avgs"]),
                        json.dumps(agg["peaks"]),
                        json.dumps(agg["energy"]),
                    ),
                )
                hours += 1
            # COMPLETED days: group hourly rows whose day < current day
            cur = conn.execute(
                "SELECT inverter_id, hour_start, sample_count, avgs, peaks, energy "
                "FROM readings_hourly"
            )
            dbuckets: dict[tuple[str, str], list[dict]] = {}
            # The first hour with each daily counter of each inverter.
            counted_from: dict[tuple[str, str], str] = {}
            for r in cur.fetchall():
                for counter in _r.INTEGRALS:
                    if f'"{counter}"' in r["energy"]:
                        key = (r["inverter_id"], counter)
                        first = counted_from.get(key, r["hour_start"])
                        counted_from[key] = min(first, r["hour_start"])
                day = self._day_of(r["hour_start"], tz_name)
                if day >= cur_day:
                    continue
                dbuckets.setdefault((r["inverter_id"], day), []).append(
                    {
                        "sample_count": r["sample_count"],
                        "avgs": json.loads(r["avgs"]),
                        "peaks": json.loads(r["peaks"]),
                        "energy": json.loads(r["energy"]),
                    }
                )
            for (inv, day), hrows in dbuckets.items():
                day_start, _ = local_day_window(day, tz_name)
                told = {c for (i, c), at in counted_from.items() if i == inv and at < day_start}
                agg = _r.merge_day(hrows, told=told)
                conn.execute(
                    "INSERT OR REPLACE INTO readings_daily "
                    "(inverter_id, day, sample_count, avgs, peaks, energy) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        inv,
                        day,
                        agg["sample_count"],
                        json.dumps(agg["avgs"]),
                        json.dumps(agg["peaks"]),
                        json.dumps(agg["energy"]),
                    ),
                )
                days += 1
            conn.commit()
            return {"hours": hours, "days": days}
        finally:
            conn.close()

    def _rows_by_local_day(self, conn, tz_name: str | None):
        """All raw rows as `(inverter, start, [(ts, payload)])` of each local day,
        without the totals of the day before."""
        inv, start, end = None, "", ""
        day: list[tuple[str, dict]] = []
        for r in conn.execute(
            "SELECT inverter_id, ts, payload FROM readings_raw ORDER BY inverter_id, ts"
        ).fetchall():
            if r["inverter_id"] != inv or r["ts"] >= _from_second(end):
                if day:
                    yield inv, start, self._without_yesterday(conn, inv, start, day)
                inv, day = r["inverter_id"], []
                start, end = local_day_window(local_day_of(r["ts"], tz_name), tz_name)
            day.append((r["ts"], json.loads(r["payload"])))
        if day:
            yield inv, start, self._without_yesterday(conn, inv, start, day)

    def _rows_of_day(self, conn, inverter_id: str, start: str, end: str) -> list[tuple[str, dict]]:
        """The raw rows of the local day from `start` to `end`, as above."""
        cur = conn.execute(
            "SELECT ts, payload FROM readings_raw "
            "WHERE inverter_id = ? AND ts >= ? AND ts < ? ORDER BY ts",
            (inverter_id, _from_second(start), _from_second(end)),
        )
        day = [(r["ts"], json.loads(r["payload"])) for r in cur.fetchall()]
        return self._without_yesterday(conn, inverter_id, start, day)

    @staticmethod
    def _without_yesterday(
        conn, inverter_id: str, start: str, day: list[tuple[str, dict]]
    ) -> list[tuple[str, dict]]:
        """`rollup.drop_totals_of_yesterday` of the local day that begins at `start`."""
        from . import rollup as _r

        a_day_ago = _hours_from(start, -24)
        # A stored hour serves when the raw rows before `start` are pruned.
        totals: dict[str, float] = {}
        for r in conn.execute(
            "SELECT energy FROM readings_hourly "
            "WHERE inverter_id = ? AND hour_start >= ? AND hour_start < ? ORDER BY hour_start",
            (inverter_id, a_day_ago, start),
        ):
            totals |= json.loads(r["energy"])
        last = conn.execute(
            "SELECT payload FROM readings_raw "
            "WHERE inverter_id = ? AND ts >= ? AND ts < ? ORDER BY ts DESC LIMIT 100",
            (inverter_id, _from_second(a_day_ago), _from_second(start)),
        ).fetchall()
        totals |= _r.last_totals([json.loads(r["payload"]) for r in reversed(last)])
        until = _from_second(_hours_from(start, _r.RESET_WINDOW_HOURS))
        _r.drop_totals_of_yesterday(day, totals, until)
        return day

    def _stored_of_cut_day(
        self, conn, inverter_id: str, start: str, day: list[tuple[str, dict]]
    ) -> dict[str, dict]:
        """The stored energy, by hour, of the local day that begins at `start`,
        when the prune has taken its first raw rows. What is left may look like
        another day: a counter that started again at night has lost its first low
        readings. So a day keeps the counters that whole hours gave it."""
        if not day:
            return {}
        first = self._hour_of(start)
        # A cut hour is stored again with the readings that are left, so its count
        # alone shows the cut only once. The hour before the day has none left.
        cut = conn.execute(
            "SELECT 1 FROM (SELECT hour_start, sample_count, "
            "(SELECT COUNT(*) FROM readings_raw r WHERE r.inverter_id = h.inverter_id "
            "AND r.ts >= substr(h.hour_start, 1, 14) "
            "AND r.ts < substr(h.hour_start, 1, 14) || '~') AS n "
            "FROM readings_hourly h WHERE inverter_id = ? AND hour_start <= ? AND hour_start >= "
            "COALESCE((SELECT MAX(hour_start) FROM readings_hourly "
            "WHERE inverter_id = ? AND hour_start < ? AND hour_start >= ?), ?)) "
            "WHERE n = 0 OR (hour_start >= ? AND sample_count > n) LIMIT 1",
            (
                inverter_id,
                self._hour_of(day[0][0]),
                inverter_id,
                first,
                _hours_from(start, -24),
                first,
                first,
            ),
        ).fetchone()
        if cut is None:
            return {}
        rows = conn.execute(
            "SELECT hour_start, energy FROM readings_hourly "
            "WHERE inverter_id = ? AND hour_start >= ? AND hour_start <= ?",
            (inverter_id, first, self._hour_of(day[-1][0])),
        )
        return {r["hour_start"]: json.loads(r["energy"]) for r in rows}

    @staticmethod
    def _told_counters(conn, inverter_id: str, before: str) -> set[str]:
        """The daily counters that the inverter told in an hour before `before`.
        An hour never has a computed one."""
        from . import rollup as _r

        return {
            counter
            for counter in _r.INTEGRALS
            if conn.execute(
                "SELECT 1 FROM readings_hourly WHERE inverter_id = ? AND hour_start < ? "
                "AND instr(energy, ?) LIMIT 1",
                (inverter_id, before, f'"{counter}"'),
            ).fetchone()
        }

    @staticmethod
    def _keep_energy_of_whole_hour(conn, inverter_id: str, hour: str, agg: dict) -> None:
        """The prune cuts an hour of raw rows in two, and the next roll-up folds
        what is left of it. The computed energy stays that of the whole hour."""
        from . import rollup as _r

        computed = [i for i in _r.INTEGRALS.values() if i.name in agg["energy"]]
        if not computed:
            return
        stored = conn.execute(
            "SELECT avgs, energy FROM readings_hourly "
            "WHERE inverter_id = ? AND hour_start = ? AND sample_count > ?",
            (inverter_id, hour, agg["sample_count"]),
        ).fetchone()
        if stored is None:
            return
        whole = {"avgs": json.loads(stored["avgs"]), "energy": json.loads(stored["energy"])}
        for integral in computed:
            if (kwh := _r.hour_kwh(whole, integral)) is not None:
                agg["energy"][integral.name] = kwh

    def _merge_running_day(
        self, conn, inverter_id: str, buckets: dict[str, list[dict]], start: str, now_iso: str
    ) -> dict:
        """The local day that begins at `start`, from the raw rows of its hours."""
        from . import rollup as _r

        hours = {hour: _r.aggregate_hour(rows) for hour, rows in sorted(buckets.items())}
        running = self._hour_of(now_iso)
        return _r.merge_day(
            list(hours.values()),
            told=self._told_counters(conn, inverter_id, start),
            whole=[agg for hour, agg in hours.items() if hour < running],
        )

    def _next_day(self, day: str) -> str:
        from datetime import timedelta

        return (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")

    def _rebuild_daily_local_sync(self, tz_name: str | None, now_iso: str) -> dict[str, int]:
        """Re-key ``readings_daily`` to household-local days, once per timezone.

        Existing installs sealed daily rows with a UTC date key. Now that the
        rollup keys by local date, the table would otherwise hold a mix of the
        two schemes and the Month/Year bars would show ~3h of energy
        misattributed across midnight for every pre-existing day.

        This re-derives every day it still can from ``readings_hourly``
        (retained ~2 years) under the local key. Days whose hourly rows have
        already been pruned CANNOT be re-derived and are left untouched: a
        slightly misattributed old bar is better than a missing one.

        The current local day is skipped -- sealing it here would freeze a
        partial day that ``_rollup_sync`` (which only seals completed days)
        would then never revisit.

        KNOWN SEAM (deliberate, measured): the last UTC-keyed row below the
        rebuilt span is kept, and its final ``offset`` hours also live inside
        the first rebuilt local day -- so those hours are counted twice, once
        in each row. That is one small spurious bar at the very bottom of
        history (the hourly-retention floor, ~2 years back on an old install)
        and an all-time total inflated by ``offset`` hours: 3 for UTC+3, 4-5
        for US zones. It is NOT removable here. Deleting that row would take
        its non-overlapping portion with it, and nothing on disk says which
        part is which -- daily rows carry no provenance, and the hourly rows
        that would settle it are exactly the ones pruning removed. An earlier
        attempt to clear it is what deleted complete, unrecoverable bars.
        A double-counted seam beats a hole. See
        ``test_rebuild_seam_double_counts_the_boundary_hours``.

        Idempotent via a ``meta`` marker holding the tz the table is keyed to,
        so it runs once per install and again only if the household changes
        its Home Assistant timezone.
        """
        from . import rollup as _r

        marker = tz_name or "UTC"
        if self._get_meta_sync("daily_tz_bucket") == marker:
            return {"rebuilt": 0}

        cur_day = self._day_of(now_iso, tz_name)
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT inverter_id, hour_start, sample_count, avgs, peaks, energy "
                "FROM readings_hourly"
            )
            dbuckets: dict[tuple[str, str], list[dict]] = {}
            # The first hour with each daily counter of each inverter.
            counted_from: dict[tuple[str, str], str] = {}
            earliest_hour: str | None = None
            for r in cur.fetchall():
                if earliest_hour is None or r["hour_start"] < earliest_hour:
                    earliest_hour = r["hour_start"]
                for counter in _r.INTEGRALS:
                    if f'"{counter}"' in r["energy"]:
                        key = (r["inverter_id"], counter)
                        first = counted_from.get(key, r["hour_start"])
                        counted_from[key] = min(first, r["hour_start"])
                day = self._day_of(r["hour_start"], tz_name)
                if day >= cur_day:
                    continue
                dbuckets.setdefault((r["inverter_id"], day), []).append(
                    {
                        "sample_count": r["sample_count"],
                        "avgs": json.loads(r["avgs"]),
                        "peaks": json.loads(r["peaks"]),
                        "energy": json.loads(r["energy"]),
                    }
                )

            # Clear only the span the hourly table can FULLY re-derive, so
            # rows that would otherwise linger under their OLD key (e.g. a UTC
            # day that no longer exists locally) go away, while anything the
            # rebuild cannot reproduce survives untouched.
            #
            # The floor is the first local day the hourly table covers from its
            # very first hour. readings_daily is never pruned but
            # readings_hourly is (~2 years), so on an old install the earliest
            # surviving hourly row sits mid-day: that day can only be rebuilt
            # as a partial sliver, and any complete daily row below it cannot
            # be rebuilt at all. Clearing down to it would replace a full bar
            # with a sliver, or delete one outright -- and since _rollup_sync
            # only ever seals COMPLETED days, neither ever comes back.
            rebuilt = 0
            if dbuckets and earliest_hour is not None:
                boundary_day = self._day_of(earliest_hour, tz_name)
                boundary_start, _ = local_day_window(boundary_day, tz_name)
                floor_day = (
                    boundary_day
                    if earliest_hour <= boundary_start
                    else self._next_day(boundary_day)
                )
                dbuckets = {key: rows for key, rows in dbuckets.items() if key[1] >= floor_day}
                if not dbuckets:
                    conn.commit()
                    self._set_meta_sync("daily_tz_bucket", marker)
                    return {"rebuilt": 0}
                conn.execute(
                    "DELETE FROM readings_daily WHERE day >= ? AND day < ?",
                    (floor_day, cur_day),
                )
                for (inv, day), hrows in dbuckets.items():
                    day_start, _ = local_day_window(day, tz_name)
                    told = {c for (i, c), at in counted_from.items() if i == inv and at < day_start}
                    agg = _r.merge_day(hrows, told=told)
                    conn.execute(
                        "INSERT OR REPLACE INTO readings_daily "
                        "(inverter_id, day, sample_count, avgs, peaks, energy) "
                        "VALUES (?,?,?,?,?,?)",
                        (
                            inv,
                            day,
                            agg["sample_count"],
                            json.dumps(agg["avgs"]),
                            json.dumps(agg["peaks"]),
                            json.dumps(agg["energy"]),
                        ),
                    )
                    rebuilt += 1
            conn.commit()
        finally:
            conn.close()

        self._set_meta_sync("daily_tz_bucket", marker)
        return {"rebuilt": rebuilt}

    def _prune_sync(
        self, now_iso: str, raw_retention_s: int, hourly_retention_s: int
    ) -> dict[str, int]:
        raw_floor = self._cap_boundary(now_iso, raw_retention_s)
        hourly_floor = self._cap_boundary(now_iso, hourly_retention_s)
        conn = _connect(self._db_path)
        try:
            c1 = conn.execute("DELETE FROM readings_raw WHERE ts < ?", (raw_floor,))
            c2 = conn.execute("DELETE FROM readings_hourly WHERE hour_start < ?", (hourly_floor,))
            conn.commit()
            return {"raw": c1.rowcount, "hourly": c2.rowcount}
        finally:
            conn.close()

    def _live_snapshot_sync(self) -> list[dict]:
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT r.inverter_id, r.ts, r.payload FROM readings_raw r "
                "JOIN (SELECT inverter_id, MAX(ts) mts FROM readings_raw GROUP BY inverter_id) m "
                "ON r.inverter_id = m.inverter_id AND r.ts = m.mts"
            )
            rows = cur.fetchall()
            result = []
            for r in rows:
                inverter_id = r["inverter_id"]
                # Fetch up to 6 recent timestamps to compute the observed cadence.
                ts_cur = conn.execute(
                    "SELECT ts FROM readings_raw WHERE inverter_id = ? ORDER BY ts DESC LIMIT 6",
                    (inverter_id,),
                )
                ts_list = [row["ts"] for row in ts_cur.fetchall()]
                interval_s = _median_gap_seconds(ts_list)
                result.append(
                    {
                        "inverterId": inverter_id,
                        "ts": r["ts"],
                        "payload": json.loads(r["payload"]),
                        "intervalS": interval_s,
                    }
                )
            return result
        finally:
            conn.close()

    def _today_summary_sync(self, day: str, tz_name: str | None = None) -> list[dict]:
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT inverter_id, sample_count, peaks, energy FROM readings_daily WHERE day = ?",
                (day,),
            )
            rows = [
                {
                    "inverterId": r["inverter_id"],
                    "sample_count": r["sample_count"],
                    "peaks": json.loads(r["peaks"]),
                    "energy": json.loads(r["energy"]),
                }
                for r in cur.fetchall()
            ]
            if rows:
                return rows
            # Fallback: aggregate today's raw (daily row not rolled up yet).
            day_start, next_day_start = local_day_window(day, tz_name)
            inverters = conn.execute(
                "SELECT DISTINCT inverter_id FROM readings_raw WHERE ts >= ? AND ts < ?",
                (_from_second(day_start), _from_second(next_day_start)),
            ).fetchall()
            buckets: dict[str, dict[str, list[dict]]] = {}
            for (inv,) in inverters:
                hours = buckets.setdefault(inv, {})
                for ts, payload in self._rows_of_day(conn, inv, day_start, next_day_start):
                    hours.setdefault(self._hour_of(ts), []).append({"payload": payload})
            now_iso = datetime.now(UTC).isoformat()
            out = []
            for inv, hours in buckets.items():
                agg = self._merge_running_day(conn, inv, hours, day_start, now_iso)
                out.append(
                    {
                        "inverterId": inv,
                        "sample_count": agg["sample_count"],
                        "peaks": agg["peaks"],
                        "energy": agg["energy"],
                    }
                )
            return out
        finally:
            conn.close()

    def _hourly_range_sync(
        self, inverter_id: str, day: str, tz_name: str | None = None
    ) -> list[dict]:
        # *day* is a HOUSEHOLD-LOCAL calendar date; the window is the UTC span
        # of that local day (half-open, so it is 23/24/25h across DST).
        day_start, day_end = local_day_window(day, tz_name)
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT hour_start, sample_count, avgs, peaks, energy "
                "FROM readings_hourly "
                "WHERE inverter_id = ? AND hour_start >= ? AND hour_start < ? "
                "ORDER BY hour_start",
                (inverter_id, day_start, day_end),
            )
            return [
                {
                    "hour": r["hour_start"],
                    "sample_count": r["sample_count"],
                    "avgs": json.loads(r["avgs"]),
                    "peaks": json.loads(r["peaks"]),
                    "energy": json.loads(r["energy"]),
                }
                for r in cur.fetchall()
            ]
        finally:
            conn.close()

    def _hourly_range_live_sync(
        self, inverter_id: str, day: str, tz_name: str | None = None
    ) -> list[dict]:
        """Compute hourly buckets on demand from readings_raw for *day*.

        Unlike ``_hourly_range_sync`` (which reads the pre-sealed
        ``readings_hourly`` table populated only every ROLLUP_INTERVAL_S and
        only for COMPLETED hours), this groups the day's raw rows by hour and
        aggregates each with ``rollup.aggregate`` — INCLUDING the current
        in-progress hour.  A local HA box has ample compute for a day of raw
        (a few thousand rows), so a fresh household still gets a Day chart
        before the first rollup runs.

        Returns the SAME shape as ``_hourly_range_sync``:
        ``[{"hour", "sample_count", "avgs", "peaks", "energy"}]`` sorted by hour.
        """
        from . import rollup as _r

        # *day* is a HOUSEHOLD-LOCAL calendar date. The window is half-open on
        # the next LOCAL midnight: readings carry sub-second ts
        # (e.g. "...T23:59:59.743Z"), so an inclusive bound would drop the
        # day's last second.
        day_start, next_day_start = local_day_window(day, tz_name)
        conn = _connect(self._db_path)
        try:
            # Mirror _rollup_sync's bucket construction so the numbers match.
            buckets: dict[str, list[dict]] = {}
            rows = self._rows_of_day(conn, inverter_id, day_start, next_day_start)
            stored = self._stored_of_cut_day(conn, inverter_id, day_start, rows)
            for ts, payload in rows:
                buckets.setdefault(self._hour_of(ts), []).append({"payload": payload})
            result = []
            for hour in sorted(buckets):
                agg = _r.aggregate(buckets[hour])
                _r.keep_counters(agg["energy"], stored.get(hour, {}))
                result.append(
                    {
                        "hour": hour,
                        "sample_count": agg["sample_count"],
                        "avgs": agg["avgs"],
                        "peaks": agg["peaks"],
                        "energy": agg["energy"],
                    }
                )
            return result
        finally:
            conn.close()

    def _five_min_range_live_sync(
        self, inverter_id: str, day: str, tz_name: str | None = None
    ) -> list[dict]:
        """Compute 5-minute buckets on demand from readings_raw for *day*.

        Same as ``_hourly_range_live_sync`` but at 5-minute resolution, so the
        island Day charts get ~288 fine-grained points/day (matching the
        cloud's 5-minute buckets) instead of 24 coarse hourly ones — including
        the current in-progress 5-minute bucket. readings_raw is retained 14
        days, so this covers any Day view within that window; older days have
        only hourly aggregates and use the hourly path.

        Returns the SAME shape/keys as ``_hourly_range_live_sync``
        (``[{"hour", "sample_count", "avgs", "peaks", "energy"}]`` sorted), so
        the mobile bucket mapper is reused unchanged; the ``"hour"`` field
        carries the 5-minute bucket start (kept named ``"hour"`` for wire
        compatibility with the hourly path).
        """
        from . import rollup as _r

        # *day* is a HOUSEHOLD-LOCAL calendar date; half-open on the next local
        # midnight (readings carry sub-second ts).
        day_start, next_day_start = local_day_window(day, tz_name)
        conn = _connect(self._db_path)
        try:
            buckets: dict[str, list[dict]] = {}
            for ts, payload in self._rows_of_day(conn, inverter_id, day_start, next_day_start):
                buckets.setdefault(self._five_min_of(ts), []).append({"payload": payload})
            result = []
            for bucket in sorted(buckets):
                agg = _r.aggregate(buckets[bucket])
                result.append(
                    {
                        "hour": bucket,
                        "sample_count": agg["sample_count"],
                        "avgs": agg["avgs"],
                        "peaks": agg["peaks"],
                        "energy": agg["energy"],
                    }
                )
            return result
        finally:
            conn.close()

    def _string_power_rows_sync(self, inverter_id: str, since_iso: str) -> list[dict]:
        """The PV power keys of every raw reading at or after *since_iso*.

        For the island string check (svitgrid D-2155). A key the reading
        lacks stays absent: the rule counts PV channels by key presence.
        """
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT payload FROM readings_raw WHERE inverter_id = ? AND ts >= ? ORDER BY ts",
                (inverter_id, since_iso),
            )
            rows = []
            for r in cur.fetchall():
                payload = json.loads(r["payload"])
                if isinstance(payload, dict):
                    rows.append({k: payload[k] for k in _PV_POWER_KEYS if k in payload})
            return rows
        finally:
            conn.close()

    def _history_range_sync(self, inverter_id: str, start_day: str, end_day: str) -> list[dict]:
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT day, sample_count, avgs, peaks, energy FROM readings_daily "
                "WHERE inverter_id = ? AND day >= ? AND day <= ? ORDER BY day",
                (inverter_id, start_day, end_day),
            )
            return [
                {
                    "day": r["day"],
                    "sample_count": r["sample_count"],
                    "avgs": json.loads(r["avgs"]),
                    "peaks": json.loads(r["peaks"]),
                    "energy": json.loads(r["energy"]),
                }
                for r in cur.fetchall()
            ]
        finally:
            conn.close()

    def _history_range_live_sync(
        self,
        inverter_id: str,
        start_day: str,
        end_day: str,
        now_iso: str | None = None,
        tz_name: str | None = None,
    ) -> list[dict]:
        """Sealed ``readings_daily`` rows for days < today, plus today aggregated
        live from ``readings_raw`` (if today falls within [start_day, end_day]).

        Mirrors ``_rollup_sync``'s aggregation exactly: group today's raw rows
        by hour → ``rollup.aggregate`` per hour → ``rollup.merge_hourly`` → daily
        bucket ``{"day": today, "sample_count", "avgs", "peaks", "energy"}``.
        Result is sorted by day.  ``now_iso`` defaults to the real UTC clock;
        tests pass an explicit value to pin "today".
        """
        from datetime import datetime, timedelta

        if now_iso is None:
            now_iso = datetime.now(UTC).isoformat()
        today = self._day_of(now_iso, tz_name)

        # Yesterday = last completed day for the sealed query upper bound.
        today_dt: datetime | None = None
        try:
            today_dt = datetime.strptime(today, "%Y-%m-%d")
            yesterday = (today_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        except ValueError:
            yesterday = today

        conn = _connect(self._db_path)
        try:
            result: list[dict] = []

            # 1. Sealed prior days: start_day..min(end_day, yesterday)
            sealed_end = min(end_day, yesterday)
            if sealed_end >= start_day:
                cur = conn.execute(
                    "SELECT day, sample_count, avgs, peaks, energy "
                    "FROM readings_daily "
                    "WHERE inverter_id = ? AND day >= ? AND day <= ? ORDER BY day",
                    (inverter_id, start_day, sealed_end),
                )
                for r in cur.fetchall():
                    result.append(
                        {
                            "day": r["day"],
                            "sample_count": r["sample_count"],
                            "avgs": json.loads(r["avgs"]),
                            "peaks": json.loads(r["peaks"]),
                            "energy": json.loads(r["energy"]),
                        }
                    )

            # 2. Today's live bucket (only if today is within the requested range)
            if today_dt is not None and start_day <= today <= end_day:
                # Exclusive next-LOCAL-midnight bound: our readings carry
                # sub-second ts (e.g. "...T23:59:59.743Z"), so an inclusive
                # "<= T23:59:59Z" bound would drop the day's last second.
                day_start, next_day_start = local_day_window(today, tz_name)
                buckets: dict[str, list[dict]] = {}
                for ts, payload in self._rows_of_day(conn, inverter_id, day_start, next_day_start):
                    buckets.setdefault(self._hour_of(ts), []).append({"payload": payload})
                if buckets:
                    daily_agg = self._merge_running_day(
                        conn, inverter_id, buckets, day_start, now_iso
                    )
                    result.append({"day": today, **daily_agg})

            result.sort(key=lambda r: r["day"])
            return result
        finally:
            conn.close()

    def _month_bounds(self, month: str) -> tuple[str, str]:
        """Return (start_day, end_day) inclusive, both 'YYYY-MM-DD', for a 'YYYY-MM' month.

        Raises ValueError for a malformed *month* (bad shape, non-numeric, or
        month out of 1..12); the endpoint maps that to HTTP 400.
        """
        import calendar

        try:
            year, mon = int(month[:4]), int(month[5:7])
        except (ValueError, TypeError) as err:
            raise ValueError(f"malformed month: {month!r}") from err
        if not 1 <= mon <= 12:
            raise ValueError(f"month out of range: {month!r}")
        start_day = f"{year:04d}-{mon:02d}-01"
        last_day = calendar.monthrange(year, mon)[1]
        end_day = f"{year:04d}-{mon:02d}-{last_day:02d}"
        return start_day, end_day

    def _month_hourly_range_live_sync(
        self,
        inverter_id: str,
        month: str,
        now_iso: str | None = None,
        tz_name: str | None = None,
    ) -> list[dict]:
        """Sealed ``readings_hourly`` rows for the month's hours before today,
        plus today's hourly buckets computed live from ``readings_raw`` (if
        today falls within the requested month).

        Mirrors ``_history_range_live_sync``'s sealed-prior + live-today
        union pattern, but spans a whole month of HOURS rather than a range
        of DAYS: sealed rows already covering earlier hours of today (the
        rollup seals completed hours regardless of day boundary) are
        excluded and fully superseded by the live recompute for today, so
        today is never double-counted.

        Returns rows shaped like ``readings_hourly``:
        ``[{"hour_start", "sample_count", "avgs", "peaks", "energy"}]``,
        sorted by ``hour_start``. ``now_iso`` defaults to the real UTC
        clock; tests pass an explicit value to pin "today".
        """
        from datetime import datetime

        if now_iso is None:
            now_iso = datetime.now(UTC).isoformat()
        today = self._day_of(now_iso, tz_name)

        start_day, end_day = self._month_bounds(month)
        # The month spans from the first local midnight of start_day to the
        # local midnight after end_day -- so a UTC+3 household's month does not
        # lose its first three local hours to the previous month.
        month_start, _ = local_day_window(start_day, tz_name)
        _, month_end_exclusive = local_day_window(end_day, tz_name)
        today_start, _ = local_day_window(today, tz_name)

        result: list[dict] = []

        # 1. Sealed hours strictly before today, within the month range.
        sealed_upper = min(month_end_exclusive, today_start)
        if sealed_upper > month_start:
            conn = _connect(self._db_path)
            try:
                cur = conn.execute(
                    "SELECT hour_start, sample_count, avgs, peaks, energy "
                    "FROM readings_hourly "
                    "WHERE inverter_id = ? AND hour_start >= ? AND hour_start < ? "
                    "ORDER BY hour_start",
                    (inverter_id, month_start, sealed_upper),
                )
                for r in cur.fetchall():
                    result.append(
                        {
                            "hour_start": r["hour_start"],
                            "sample_count": r["sample_count"],
                            "avgs": json.loads(r["avgs"]),
                            "peaks": json.loads(r["peaks"]),
                            "energy": json.loads(r["energy"]),
                        }
                    )
            finally:
                conn.close()

        # 2. Today's hourly buckets, computed live -- only if today is
        # within the requested month.
        if start_day <= today <= end_day:
            for row in self._hourly_range_live_sync(inverter_id, today, tz_name):
                result.append(
                    {
                        "hour_start": row["hour"],
                        "sample_count": row["sample_count"],
                        "avgs": row["avgs"],
                        "peaks": row["peaks"],
                        "energy": row["energy"],
                    }
                )

        result.sort(key=lambda r: r["hour_start"])
        return result

    def _sync_status_sync(self) -> dict:
        conn = _connect(self._db_path)
        try:
            counts = {
                r["sync_state"]: r["c"]
                for r in conn.execute(
                    "SELECT sync_state, COUNT(*) c FROM readings_raw GROUP BY sync_state"
                )
            }
            row = conn.execute(
                "SELECT MAX(ts) m FROM readings_raw WHERE sync_state='sent'"
            ).fetchone()
            return {
                "counts": counts,
                "last_sent_ts": row["m"] if row else None,
                "cloud_ingest_enabled": self.cloud_ingest_enabled,
            }
        finally:
            conn.close()

    def _set_meta_sync(self, key: str, value: str) -> None:
        conn = _connect(self._db_path)
        try:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
            conn.commit()
        finally:
            conn.close()

    def _get_meta_sync(self, key: str) -> str | None:
        conn = _connect(self._db_path)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None
        finally:
            conn.close()

    # The hourly island status report (island_report.py, svitgrid D-1719): the
    # inverter's raw rows since *since_iso*, oldest first, plus the last row
    # before it, which is the baseline its daily energy counter rose from.
    def _island_report_rows_sync(
        self, inverter_id: str, since_iso: str
    ) -> tuple[dict | None, list[tuple[str, dict]]]:
        conn = _connect(self._db_path)
        try:
            before = conn.execute(
                "SELECT payload FROM readings_raw WHERE inverter_id = ? AND ts < ? "
                "ORDER BY ts DESC LIMIT 1",
                (inverter_id, since_iso),
            ).fetchone()
            rows = conn.execute(
                "SELECT ts, payload FROM readings_raw WHERE inverter_id = ? AND ts >= ? "
                "ORDER BY ts",
                (inverter_id, since_iso),
            ).fetchall()
            return (
                json.loads(before["payload"]) if before else None,
                [(r["ts"], json.loads(r["payload"])) for r in rows],
            )
        finally:
            conn.close()

    # The cloud's last `{nextReportAfterSec, stop}` and when it was asked, kept
    # across restarts so a restart neither reports early nor forgets a stop.
    def _set_island_report_state_sync(self, state: dict) -> None:
        self._set_meta_sync("island_report", json.dumps(state))

    def _get_island_report_state_sync(self) -> dict | None:
        value = self._get_meta_sync("island_report")
        if not value:
            return None
        try:
            state = json.loads(value)
        except ValueError:
            return None
        return state if isinstance(state, dict) else None

    # The household's last outage schedule and when it was fetched (svitgrid
    # D-2153), so a restart neither fetches early nor starts without it.
    def _set_outage_schedule_state_sync(self, state: dict) -> None:
        self._set_meta_sync("outage_schedule", json.dumps(state))

    def _get_outage_schedule_state_sync(self) -> dict | None:
        value = self._get_meta_sync("outage_schedule")
        if not value:
            return None
        try:
            state = json.loads(value)
        except ValueError:
            return None
        return state if isinstance(state, dict) else None

    async def set_outage_schedule_state(self, state: dict) -> None:
        await self._hass.async_add_executor_job(self._set_outage_schedule_state_sync, state)

    async def get_outage_schedule_state(self) -> dict | None:
        return await self._hass.async_add_executor_job(self._get_outage_schedule_state_sync)

    # What the cloud's list of this device's inverters said (cloud_inverters).
    def _get_cloud_inverters_sync(self) -> dict | None:
        value = self._get_meta_sync(self._lifecycle_key("cloud_inverters"))
        try:
            state = json.loads(value) if value else None
        except ValueError:
            return None
        return state if isinstance(state, dict) else None

    async def get_cloud_inverters(self) -> dict | None:
        return await self._hass.async_add_executor_job(self._get_cloud_inverters_sync)

    async def set_cloud_inverters(self, state: dict) -> None:
        key = self._lifecycle_key("cloud_inverters")
        await self._hass.async_add_executor_job(self._set_meta_sync, key, json.dumps(state))

    async def island_report_rows(
        self, inverter_id: str, since_iso: str
    ) -> tuple[dict | None, list[tuple[str, dict]]]:
        return await self._hass.async_add_executor_job(
            self._island_report_rows_sync, inverter_id, since_iso
        )

    async def set_island_report_state(self, state: dict) -> None:
        await self._hass.async_add_executor_job(self._set_island_report_state_sync, state)

    async def get_island_report_state(self) -> dict | None:
        return await self._hass.async_add_executor_job(self._get_island_report_state_sync)

    # The last successful settings read per inverter (settings_sync), so the
    # island settings view can answer straight after a restart instead of
    # 404ing until the first read of the new run lands.
    def _set_settings_snapshot_sync(self, snapshot: dict) -> None:
        self._set_meta_sync(f"settings_snapshot:{snapshot['inverter_id']}", json.dumps(snapshot))

    def _get_settings_snapshot_sync(self, inverter_id: str) -> dict | None:
        value = self._get_meta_sync(f"settings_snapshot:{inverter_id}")
        return json.loads(value) if value else None

    # What a removed station leaves that the next household paired here must
    # not see (svitgrid D-2328). The readings and the history-upload state
    # stay: they are scoped by inverter and device, and the way back for the
    # removed station may still need them.
    _HOUSEHOLD_META_KEYS = ("island_report", "outage_schedule")

    def _clear_station_meta_sync(self, inverter_ids: set[str] | None) -> int:
        """Delete the settings snapshots of ``inverter_ids``; with None, every
        snapshot and the household's island report and outage schedule."""
        conn = _connect(self._db_path)
        try:
            if inverter_ids is None:
                cur = conn.execute(
                    "DELETE FROM meta WHERE key LIKE 'settings_snapshot:%' OR key IN (?, ?)",
                    self._HOUSEHOLD_META_KEYS,
                )
            else:
                cur = conn.executemany(
                    "DELETE FROM meta WHERE key = ?",
                    [(f"settings_snapshot:{inv}",) for inv in sorted(inverter_ids)],
                )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    async def clear_station_meta(self, inverter_ids: set[str] | None = None) -> int:
        return await self._hass.async_add_executor_job(self._clear_station_meta_sync, inverter_ids)

    async def set_settings_snapshot(self, snapshot: dict) -> None:
        await self._hass.async_add_executor_job(self._set_settings_snapshot_sync, snapshot)

    async def get_settings_snapshot(self, inverter_id: str) -> dict | None:
        return await self._hass.async_add_executor_job(
            self._get_settings_snapshot_sync, inverter_id
        )

    # What an adopted edge box last told the integration about itself (its
    # ingest `telemetry`) and when it last got a 2xx, per box, for the app's
    # edge status.
    def _set_edge_box_state_sync(self, device_id: str, state: dict) -> None:
        self._set_meta_sync(f"edge_box:{device_id}", json.dumps(state))

    def _get_edge_box_state_sync(self, device_id: str) -> dict | None:
        value = self._get_meta_sync(f"edge_box:{device_id}")
        return json.loads(value) if value else None

    async def set_edge_box_state(self, device_id: str, state: dict) -> None:
        await self._hass.async_add_executor_job(self._set_edge_box_state_sync, device_id, state)

    async def get_edge_box_state(self, device_id: str) -> dict | None:
        return await self._hass.async_add_executor_job(self._get_edge_box_state_sync, device_id)

    # An adopted edge box's grid events (`/api/v3/executors/grid-event`),
    # which the next reading of the inverter derives `gridPresent` from. The
    # box retries a post it got no 2xx for, so the same `confirmedAt` twice
    # is one event.
    def _add_grid_event_sync(self, event: dict) -> bool:
        """Store `event`; False when it was already stored."""
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO grid_events "
                "(inverter_id, confirmed_at, state, signals_json) VALUES (?, ?, ?, ?)",
                (
                    event["inverterId"],
                    event["confirmedAt"],
                    event["state"],
                    json.dumps(event.get("signals"), separators=(",", ":")),
                ),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def _latest_grid_event_sync(self, inverter_id: str) -> dict | None:
        conn = _connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT inverter_id, confirmed_at, state, signals_json FROM grid_events "
                "WHERE inverter_id = ? ORDER BY confirmed_at DESC LIMIT 1",
                (inverter_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "inverterId": row["inverter_id"],
            "state": row["state"],
            "confirmedAt": row["confirmed_at"],
            "signals": json.loads(row["signals_json"]) if row["signals_json"] else None,
        }

    async def add_grid_event(self, event: dict) -> bool:
        return await self._hass.async_add_executor_job(self._add_grid_event_sync, event)

    async def latest_grid_event(self, inverter_id: str) -> dict | None:
        return await self._hass.async_add_executor_job(self._latest_grid_event_sync, inverter_id)

    _LIFECYCLE_KEYS = ("lifecycle_state", "lifecycle_reason", "lifecycle_since")

    def _lifecycle_key(self, key: str) -> str:
        """Meta key for this store's device. Scoping by device id is what makes
        the terminal `deprovisioned` state recoverable: re-pairing always mints
        a NEW edge device id server-side, so a fresh pairing cannot read the
        previous device's latch."""
        return f"{key}:{self.device_id}" if self.device_id else key

    def _set_lifecycle_sync(self, state: str, reason: str | None, since: str | None) -> None:
        conn = _connect(self._db_path)
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                [
                    (self._lifecycle_key("lifecycle_state"), state),
                    (self._lifecycle_key("lifecycle_reason"), reason or ""),
                    (self._lifecycle_key("lifecycle_since"), since or ""),
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def _get_lifecycle_sync(self) -> dict:
        if self.device_id and not self._legacy_lifecycle_purged:
            self._purge_unowned_lifecycle_sync()
            self._legacy_lifecycle_purged = True
        # Deliberately does NOT fall back to the unscoped rows: those were
        # written before lifecycle rows named a device, so nothing shows they
        # describe the device that is paired now. Only the server can settle
        # that — it answers 410 or it does not — and one request is a cheap
        # price for an install that would otherwise never upload again.
        st = self._get_meta_sync(self._lifecycle_key("lifecycle_state")) or "active"
        rs = self._get_meta_sync(self._lifecycle_key("lifecycle_reason")) or None
        sn = self._get_meta_sync(self._lifecycle_key("lifecycle_since")) or None
        return {"state": st, "reason": rs or None, "since": sn or None}

    # A true island whose cloud key was revoked. Its lifecycle stays active: only
    # its Wi-Fi sticks are let go (svitgrid D-3743). Of this device, as above.
    async def note_key_revoked(self) -> None:
        key = self._lifecycle_key("cloud_key_revoked")
        await self._hass.async_add_executor_job(self._set_meta_sync, key, "1")

    async def key_revoked(self) -> bool:
        key = self._lifecycle_key("cloud_key_revoked")
        return bool(await self._hass.async_add_executor_job(self._get_meta_sync, key))

    def _purge_unowned_lifecycle_sync(self) -> None:
        """Drop the pre-0.21.7 unscoped lifecycle rows once this store knows its
        device. They can never be authoritative again, and a stale
        `lifecycle_state=deprovisioned` sitting in readings.db is exactly what
        misleads whoever debugs the next silent install. No-op without a device
        id — on the YAML path the unscoped rows ARE the live ones."""
        if not self.device_id:
            return
        conn = _connect(self._db_path)
        try:
            conn.executemany(
                "DELETE FROM meta WHERE key = ?",
                [(k,) for k in self._LIFECYCLE_KEYS],
            )
            conn.commit()
        finally:
            conn.close()

    def _history_may_need_rows_sync(self, conn: sqlite3.Connection, now: datetime) -> bool:
        for row in conn.execute("SELECT value FROM meta WHERE key LIKE 'history_upload:%'"):
            try:
                state = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if history_may_need_rows(state, now):
                return True
        return False

    def _prune_inverters_not_in_sync(self, keep_ids: set, now_iso: str | None = None) -> int:
        """Delete readings_raw rows for inverters not in keep_ids.

        Only prunes readings_raw (the outbound queue — the bug vector).
        readings_hourly / readings_daily are the local archive and are
        intentionally left untouched.

        While any history-upload state could still send stored rows (an
        island, or an upload inside its window), the unsent rows of those
        inverters are kept and marked `skipped` instead (svitgrid D-2341): Home
        Assistant paired to another household must not delete the previous
        station's island readings before the way back sends them. `skipped`
        keeps them out of the live sender's queue, and the raw retention drops
        them later. Rows already sent go either way.

        Returns the number of rows deleted.
        """
        keep = list(keep_ids)
        now = (
            datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
            if now_iso
            else datetime.now(tz=UTC)
        )
        where = "1=1"
        if keep:
            where = f"inverter_id NOT IN ({','.join('?' * len(keep))})"
        conn = _connect(self._db_path)
        try:
            if self._history_may_need_rows_sync(conn, now):
                conn.execute(
                    f"UPDATE readings_raw SET sync_state='skipped' "
                    f"WHERE {where} AND sync_state != 'sent'",
                    keep,
                )
                cur = conn.execute(
                    f"DELETE FROM readings_raw WHERE {where} AND sync_state = 'sent'", keep
                )
            else:
                cur = conn.execute(f"DELETE FROM readings_raw WHERE {where}", keep)
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    async def prune_inverters_not_in(self, keep_ids: set) -> int:
        return await self._hass.async_add_executor_job(self._prune_inverters_not_in_sync, keep_ids)

    async def set_lifecycle(self, state: str, reason: str | None, since: str | None) -> None:
        await self._hass.async_add_executor_job(self._set_lifecycle_sync, state, reason, since)

    async def get_lifecycle(self) -> dict:
        return await self._hass.async_add_executor_job(self._get_lifecycle_sync)

    # ── the way back from an island (svitgrid D-2103) ─────────────────
    #
    # While the cloud copy is off, readings stay here and nothing uploads them.
    # When it comes back on, `history_upload.py` sends what this store holds
    # through the cloud's history import, and the live sender sends only what
    # was read from the return on. The state lives in `meta` under
    # `history_upload:<device id>`:
    #
    #   {"status": "island"}                      the cloud copy is off
    #   {"status": "uploading", "returnAt", "until", "inverters": {...}}
    #   {"status": "done", ...}                   finished, or given up
    #
    # `boxInverters` (svitgrid D-2313) lists the inverters adopted edge boxes
    # read while the household was an island. Their rows are uploaded too, and
    # are kept from the prune until the upload ends, because the app forgets
    # the boxes on the way back, possibly before the entry reloads. A
    # local-only entry gets its state from a history grant instead
    # (`island_lan.SvitgridIslandHistoryGrantView`), which also stores
    # `householdId`, `grant` and `grantExpiresAt`.
    #
    # `until` is the start of the 5-minute bucket the return falls in: the
    # history upload carries every reading before it, and live ingest every
    # reading from it on, so no reading reaches the cloud both ways.

    def _history_key(self, device_id: str) -> str:
        return f"history_upload:{device_id}"

    def _history_state_sync(self, device_id: str) -> dict | None:
        value = self._get_meta_sync(self._history_key(device_id))
        if not value:
            return None
        try:
            state = json.loads(value)
        except ValueError:
            return None
        return state if isinstance(state, dict) else None

    def _set_history_state_sync(self, device_id: str, state: dict) -> None:
        self._set_meta_sync(self._history_key(device_id), json.dumps(state))

    def _note_cloud_copy_sync(
        self,
        device_id: str,
        cloud_copy_on: bool,
        inverter_ids: set[str],
        now_iso: str,
        box_inverter_ids: set[str] | frozenset[str] = frozenset(),
    ) -> dict | None:
        """Record, at each start, whether the cloud copy is on, and return the
        history-upload state.

        A start with the copy off marks the island. The first start with the
        copy on after an island is the return: it fixes the boundary and marks
        `inverter_ids`' unsent rows before it `skipped`, so the live sender,
        which starts after this, leaves them to the history upload. A cloud
        station never has an island state, so nothing changes for it.
        """
        state = self._history_state_sync(device_id)
        if not cloud_copy_on:
            if state is None or state.get("status") != "island":
                # Progress from an earlier return is kept: a second return
                # resumes the cursors with a new boundary.
                kept = (state or {}).get("inverters") if state else None
                new_state: dict = {"status": "island"}
                if isinstance(kept, dict) and state.get("status") == "uploading":
                    new_state["inverters"] = kept
                    new_state["boxInverters"] = history_box_inverters(state)
                boxes = sorted(set(new_state.get("boxInverters") or ()) | set(box_inverter_ids))
                if boxes:
                    new_state["boxInverters"] = boxes
                self._set_history_state_sync(device_id, new_state)
                return new_state
            # A box adopted during the island is noted at the next start.
            boxes = sorted(set(history_box_inverters(state)) | set(box_inverter_ids))
            if boxes != history_box_inverters(state):
                state = {**state, "boxInverters": boxes}
                self._set_history_state_sync(device_id, state)
            return state
        if state is None or state.get("status") != "island":
            return state
        boxes = sorted(set(history_box_inverters(state)) | set(box_inverter_ids))
        until = self._five_min_of(now_iso[:19] + "Z")
        # Progress kept from an earlier return keeps its cursors, but not the
        # marks that ended a phase: those were measured against the earlier
        # boundary, and the second island's readings lie past it.
        inverters = {
            inv: {k: v for k, v in progress.items() if k not in ("buckets", "hours", "days")}
            for inv, progress in (state.get("inverters") or {}).items()
            if isinstance(progress, dict)
        }
        new_state = {
            "status": "uploading",
            "returnAt": now_iso,
            "until": until,
            "inverters": inverters,
        }
        if boxes:
            new_state["boxInverters"] = boxes
        conn = _connect(self._db_path)
        try:
            conn.executemany(
                "UPDATE readings_raw SET sync_state='skipped' "
                "WHERE inverter_id = ? AND ts < ? AND sync_state IN ('pending','failed')",
                [(inv, _from_second(until)) for inv in sorted(set(inverter_ids) | set(boxes))],
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (self._history_key(device_id), json.dumps(new_state)),
            )
            conn.commit()
        finally:
            conn.close()
        return new_state

    # A removed entry's way back (svitgrid D-2341). The entry that went back
    # from the island may be removed before its upload ends, and Home
    # Assistant paired to another household. Nothing of the new pairing may
    # send the earlier station's rows, so the state keeps what its own upload
    # needs, `removedEntry`:
    #
    #   {"apiKey", "apiBase", "householdId", "inverterIds", "ownUntil"}
    #
    # `apiKey` is the removed entry's device key (empty for a grant, which
    # the state already holds), `inverterIds` its own inverters, and
    # `ownUntil` the removal: its live sender stopped there, so its own rows
    # from `until` to the removal that never went go up as history too. Once
    # the upload ends, the state and those rows go (`_drop_removed_history`).

    def _hand_over_history_sync(self, device_id: str, removed: dict) -> bool:
        """Keep `removed` in `device_id`'s upload in progress. False when it
        has none: an island state stays as it is, since the owner never asked
        for the way back, and a finished one has nothing left to send."""
        state = self._history_state_sync(device_id)
        if not state or state.get("status") != "uploading":
            return False
        self._set_history_state_sync(device_id, {**state, "removedEntry": dict(removed)})
        return True

    def _removed_history_states_sync(self) -> dict[str, dict]:
        """The uploads in progress whose entry was removed, by device id."""
        out: dict[str, dict] = {}
        conn = _connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT key, value FROM meta WHERE key LIKE 'history_upload:%'"
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            try:
                state = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if (
                isinstance(state, dict)
                and state.get("status") == "uploading"
                and isinstance(state.get("removedEntry"), dict)
            ):
                out[row["key"][len("history_upload:") :]] = state
        return out

    def _drop_removed_history_sync(self, device_id: str, bounds: dict[str, str]) -> int:
        """Delete a removed entry's finished upload: its state, and the raw rows
        of each inverter in `bounds` from before its bound. Rows from the bound
        on were never the removed station's to send. Returns the rows deleted.

        Compared without the "Z", which sorts after a fraction: "10.5Z" would be
        before "10Z". `_from_second` is not enough here: the bound of a removal
        has a fraction, and the row "10Z" would be after the bound "10.5"."""
        conn = _connect(self._db_path)
        try:
            deleted = 0
            for inv, bound in sorted(bounds.items()):
                cur = conn.execute(
                    "DELETE FROM readings_raw WHERE inverter_id = ? AND rtrim(ts, 'Z') < ?",
                    (inv, bound.rstrip("Z")),
                )
                deleted += cur.rowcount
            conn.execute("DELETE FROM meta WHERE key = ?", (self._history_key(device_id),))
            conn.commit()
            return deleted
        finally:
            conn.close()

    def _mark_skipped_sync(self, keys: list[tuple[str, str]]) -> None:
        conn = _connect(self._db_path)
        try:
            conn.executemany(
                "UPDATE readings_raw SET sync_state='skipped' WHERE inverter_id=? AND ts=?",
                keys,
            )
            conn.commit()
        finally:
            conn.close()

    def _raw_payloads_sync(self, inverter_id: str, from_iso: str, to_iso: str) -> list[dict]:
        """Payloads of `inverter_id` with `from_iso <= ts < to_iso`, oldest first.

        The caller filters by parsed time again: a stored `ts` with fractional
        seconds does not sort as a string against a whole-second bound.
        """
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT payload FROM readings_raw WHERE inverter_id = ? AND ts >= ? AND ts < ? "
                "ORDER BY ts ASC",
                (inverter_id, from_iso, to_iso),
            )
            return [json.loads(r["payload"]) for r in cur.fetchall()]
        finally:
            conn.close()

    def _first_raw_ts_sync(self, inverter_id: str, from_iso: str, to_iso: str) -> str | None:
        conn = _connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT MIN(ts) m FROM readings_raw WHERE inverter_id = ? AND ts >= ? AND ts < ?",
                (inverter_id, from_iso, to_iso),
            ).fetchone()
            return row["m"] if row else None
        finally:
            conn.close()

    def _hourly_rows_sync(self, inverter_id: str, from_iso: str, to_iso: str) -> list[dict]:
        """`readings_hourly` rows with `from_iso <= hour_start < to_iso`, oldest first."""
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT hour_start, sample_count, avgs, peaks, energy FROM readings_hourly "
                "WHERE inverter_id = ? AND hour_start >= ? AND hour_start < ? "
                "ORDER BY hour_start ASC",
                (inverter_id, from_iso, to_iso),
            )
            return [
                {
                    "hour_start": r["hour_start"],
                    "sample_count": r["sample_count"],
                    "avgs": json.loads(r["avgs"]),
                    "peaks": json.loads(r["peaks"]),
                    "energy": json.loads(r["energy"]),
                }
                for r in cur.fetchall()
            ]
        finally:
            conn.close()

    def _first_hour_sync(self, inverter_id: str, from_iso: str, to_iso: str) -> str | None:
        conn = _connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT MIN(hour_start) m FROM readings_hourly "
                "WHERE inverter_id = ? AND hour_start >= ? AND hour_start < ?",
                (inverter_id, from_iso, to_iso),
            ).fetchone()
            return row["m"] if row else None
        finally:
            conn.close()

    def _daily_rows_sync(
        self, inverter_id: str, after_day: str | None, before_day: str, limit: int
    ) -> list[dict]:
        """`readings_daily` rows with `after_day < day < before_day`, oldest first."""
        conn = _connect(self._db_path)
        try:
            cur = conn.execute(
                "SELECT day, sample_count, avgs, peaks, energy FROM readings_daily "
                "WHERE inverter_id = ? AND day > ? AND day < ? ORDER BY day ASC LIMIT ?",
                (inverter_id, after_day or "", before_day, limit),
            )
            return [
                {
                    "day": r["day"],
                    "sample_count": r["sample_count"],
                    "avgs": json.loads(r["avgs"]),
                    "peaks": json.loads(r["peaks"]),
                    "energy": json.loads(r["energy"]),
                }
                for r in cur.fetchall()
            ]
        finally:
            conn.close()

    async def _run(self, fn, *args):
        """Run a sync core method off the event loop; inline without hass (tests)."""
        if self._hass is None:
            return fn(*args)
        return await self._hass.async_add_executor_job(fn, *args)

    async def note_cloud_copy(
        self,
        device_id: str,
        cloud_copy_on: bool,
        inverter_ids: set[str],
        now_iso: str,
        box_inverter_ids: set[str] | frozenset[str] = frozenset(),
    ) -> dict | None:
        return await self._run(
            self._note_cloud_copy_sync,
            device_id,
            cloud_copy_on,
            inverter_ids,
            now_iso,
            box_inverter_ids,
        )

    async def history_state(self, device_id: str) -> dict | None:
        return await self._run(self._history_state_sync, device_id)

    async def set_history_state(self, device_id: str, state: dict) -> None:
        await self._run(self._set_history_state_sync, device_id, state)

    async def hand_over_history(self, device_id: str, removed: dict) -> bool:
        return await self._run(self._hand_over_history_sync, device_id, removed)

    async def removed_history_states(self) -> dict[str, dict]:
        return await self._run(self._removed_history_states_sync)

    async def drop_removed_history(self, device_id: str, bounds: dict[str, str]) -> int:
        return await self._run(self._drop_removed_history_sync, device_id, bounds)

    async def mark_skipped(self, keys: list[tuple[str, str]]) -> None:
        await self._run(self._mark_skipped_sync, keys)

    async def raw_payloads(self, inverter_id: str, from_iso: str, to_iso: str) -> list[dict]:
        return await self._run(self._raw_payloads_sync, inverter_id, from_iso, to_iso)

    async def first_raw_ts(self, inverter_id: str, from_iso: str, to_iso: str) -> str | None:
        return await self._run(self._first_raw_ts_sync, inverter_id, from_iso, to_iso)

    async def hourly_rows(self, inverter_id: str, from_iso: str, to_iso: str) -> list[dict]:
        return await self._run(self._hourly_rows_sync, inverter_id, from_iso, to_iso)

    async def first_hour(self, inverter_id: str, from_iso: str, to_iso: str) -> str | None:
        return await self._run(self._first_hour_sync, inverter_id, from_iso, to_iso)

    async def daily_rows(
        self, inverter_id: str, after_day: str | None, before_day: str, limit: int
    ) -> list[dict]:
        return await self._run(self._daily_rows_sync, inverter_id, after_day, before_day, limit)

    def _connect_for_test(self) -> sqlite3.Connection:
        return _connect(self._db_path)

    # ── async wrappers ────────────────────────────────────────────────
    async def rebuild_daily_local(self, tz_name: str | None, now_iso: str) -> dict[str, int]:
        return await self._hass.async_add_executor_job(
            self._rebuild_daily_local_sync, tz_name, now_iso
        )

    async def rollup(self, now_iso: str, tz_name: str | None = None) -> dict[str, int]:
        return await self._hass.async_add_executor_job(self._rollup_sync, now_iso, tz_name)

    async def prune(
        self, now_iso: str, raw_retention_s: int, hourly_retention_s: int
    ) -> dict[str, int]:
        return await self._hass.async_add_executor_job(
            self._prune_sync, now_iso, raw_retention_s, hourly_retention_s
        )

    async def get_sendable(self, now_iso: str, cap_s: int, limit: int) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._get_sendable_sync, now_iso, cap_s, limit
        )

    async def mark_sent(self, keys: list[tuple[str, str]]) -> None:
        await self._hass.async_add_executor_job(self._mark_sent_sync, keys)

    async def mark_failed(self, keys: list[tuple[str, str]], now_iso: str) -> None:
        await self._hass.async_add_executor_job(self._mark_failed_sync, keys, now_iso)

    async def skip_aged(self, now_iso: str, cap_s: int) -> int:
        return await self._hass.async_add_executor_job(self._skip_aged_sync, now_iso, cap_s)

    async def append(
        self, reading: dict[str, Any], *, measured_fields: set[str] | None = None
    ) -> None:
        await self._hass.async_add_executor_job(self._append_sync, reading)
        # Wake the sender immediately so the fresh reading is pushed within ~ms.
        self._signal_data_available()
        if measured_fields is not None:
            telemetry = {
                key: reading[key]
                for key in measured_fields | {"inverterId", "timestamp"}
                if key in reading
            }
            inverter_id = reading["inverterId"]
            previous = self.latest_telemetry.get(inverter_id)
            if previous is None or telemetry["timestamp"] > previous["timestamp"]:
                self.latest_telemetry[inverter_id] = telemetry
                for listener in self._telemetry_listeners.copy():
                    try:
                        listener(telemetry)
                    except Exception:
                        _LOGGER.exception("An inverter telemetry listener failed")
        for listener in list(self._reading_listeners):
            try:
                await listener(reading)
            except Exception:  # noqa: BLE001
                # The reading is stored; a listener must never fail its caller.
                _LOGGER.exception("A reading listener failed")

    async def recent(self, inverter_id: str, limit: int) -> list[dict[str, Any]]:
        return await self._hass.async_add_executor_job(self._recent_sync, inverter_id, limit)

    async def count_by_state(self) -> dict[str, int]:
        return await self._hass.async_add_executor_job(self._count_by_state_sync)

    async def live_snapshot(self) -> list[dict]:
        return await self._hass.async_add_executor_job(self._live_snapshot_sync)

    async def today_summary(self, day: str, tz_name: str | None = None) -> list[dict]:
        return await self._hass.async_add_executor_job(self._today_summary_sync, day, tz_name)

    async def string_power_rows(self, inverter_id: str, since_iso: str) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._string_power_rows_sync, inverter_id, since_iso
        )

    async def history_range(self, inverter_id: str, start_day: str, end_day: str) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._history_range_sync, inverter_id, start_day, end_day
        )

    async def history_range_live(
        self, inverter_id: str, start_day: str, end_day: str, tz_name: str | None = None
    ) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._history_range_live_sync, inverter_id, start_day, end_day, None, tz_name
        )

    async def hourly_range(
        self, inverter_id: str, day: str, tz_name: str | None = None
    ) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._hourly_range_sync, inverter_id, day, tz_name
        )

    async def hourly_range_live(
        self, inverter_id: str, day: str, tz_name: str | None = None
    ) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._hourly_range_live_sync, inverter_id, day, tz_name
        )

    async def five_min_range_live(
        self, inverter_id: str, day: str, tz_name: str | None = None
    ) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._five_min_range_live_sync, inverter_id, day, tz_name
        )

    async def month_hourly_range_live(
        self, inverter_id: str, month: str, tz_name: str | None = None
    ) -> list[dict]:
        return await self._hass.async_add_executor_job(
            self._month_hourly_range_live_sync, inverter_id, month, None, tz_name
        )

    async def sync_status(self) -> dict:
        return await self._hass.async_add_executor_job(self._sync_status_sync)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "inverter_id": row["inverter_id"],
        "ts": row["ts"],
        "payload": json.loads(row["payload"]),
        "sync_state": row["sync_state"],
        "attempts": row["attempts"],
    }
