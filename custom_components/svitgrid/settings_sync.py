"""Settings-sync gate: FNV hash, upload decision logic, and the settings reads.

Which models have settings, and which registers hold them, lives in
``settings_read_plan``. The reads here (``read_config_registers``,
``read_holding_blocks``, ``read_settings_snapshot``) are the impure/async
part: they reach the device through ``harvest.transport``, or for an SMG II
inverter through the EyBond collector's session.

Cloud-enabled entries upload Deye, SRNE and identified native EyBond reads.
Every supported kind is cached for the island settings view.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from datetime import UTC, datetime

from .api_client import SettingsSyncRejected
from .const import DOMAIN
from .harvest import transport
from .harvest.device_lock import logger_lock
from .settings_read_plan import (
    ANENJI_MODELS,
    SettingsReadPlan,
    battery_mode_register_for_model,
    build_snapshot_body,
    config_range_for_model,
    onboarding_body,
    settings_read_plan_for,
    settings_snapshot_kind_for,
)
from .settings_reports import SettingsReports
from .stick_number import stick_number

_LOGGER = logging.getLogger(__name__)

# Until an inverter's settings are read once, a failed read is retried after
# these delays instead of the full interval. The app lands the owner on the
# settings page right after pairing; four retries fit inside 65 s. After the
# last one the loop keeps its regular interval, so a logger that cannot serve
# the config block is not polled every 30 s for ever.
_FIRST_READ_RETRY_S = (5, 10, 20, 30)


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cloud_ingest_enabled(entry) -> bool:
    """The entry's cloud-ingest flag, read the same way setup reads it."""
    options = getattr(entry, "options", None) or {}
    return bool(entry.data.get("cloud_ingest_enabled", options.get("cloud_ingest_enabled", True)))


# ``hass.data[DOMAIN]`` key: inverter id -> the settings an adopted edge box
# posted to ``/api/v1/edge-devices/sync-settings`` (edge island). The box
# posts only when its settings change, so each one is also persisted to a
# reading store, and ``find_edge_settings_snapshot`` reads it back after a
# restart.
EDGE_SETTINGS_SNAPSHOTS = "edge_settings_snapshots"


def find_settings_snapshot(hass, inverter_id: str) -> dict | None:
    """The last successful settings read of ``inverter_id`` across config
    entries, else the last settings an edge box posted for it."""
    data = getattr(hass, "data", {}).get(DOMAIN) or {}
    for state in data.values():
        if not isinstance(state, dict):
            continue
        snapshot = (state.get("settings_snapshots") or {}).get(inverter_id)
        if snapshot is not None:
            return snapshot
    cached = (data.get(EDGE_SETTINGS_SNAPSHOTS) or {}).get(inverter_id)
    # The asynchronous lookup checks SmartESS against the adopted box.
    return None if cached and cached.get("kind") == "smg" else cached


def _entry_stores(hass) -> list:
    """Every config entry's reading store, in entry order."""
    return [
        state["store"]
        for state in (getattr(hass, "data", {}).get(DOMAIN) or {}).values()
        if isinstance(state, dict) and state.get("store") is not None
    ]


async def store_edge_settings_snapshot(hass, snapshot: dict) -> None:
    """Cache what an edge box posted for the settings view, and persist it to
    the first entry's reading store."""
    data = hass.data.setdefault(DOMAIN, {})
    data.setdefault(EDGE_SETTINGS_SNAPSHOTS, {})[snapshot["inverter_id"]] = snapshot
    stores = _entry_stores(hass)
    if not stores:
        return
    try:
        await stores[0].set_settings_snapshot(snapshot)
    except Exception:  # noqa: BLE001 — the in-memory cache still serves
        _LOGGER.exception(
            "settings_sync: could not persist the edge settings of %s", snapshot["inverter_id"]
        )


SMG_IDENTITY_CONFLICT = "smg_identity_conflict"


def _smg_target(box, inverter_id: str) -> tuple | None:
    if box is None or inverter_id not in box.inverter_ids:
        return None
    inv = box.inverters.get(inverter_id) or {}
    if inv.get("modelId") not in ANENJI_MODELS:
        return None
    return (
        box.device_id,
        box.added_at,
        inv["modelId"],
        inv.get("protocolId"),
        inv.get("transport"),
    )


def edge_executor_settings(hass, box, inverter_id: str):
    """Bind the executor to this adoption, even if a reload is pending."""
    target = _smg_target(box, inverter_id)

    async def read(key: str) -> dict | None:
        snapshot = await edge_control_settings(hass, key)
        if target is not None:
            # Recheck after the asynchronous snapshot read. The same ID
            # can move to another box or to a different protocol.
            keystore = hass.data.get(DOMAIN, {}).get("keystore")
            state = await keystore.load() if keystore is not None else None
            current = state.edge_boxes.get(target[0]) if state is not None else None
            if key != inverter_id or _smg_target(current, key) != target:
                return {"kind": SMG_IDENTITY_CONFLICT}
        return snapshot

    return read


async def edge_control_settings(hass, inverter_id: str) -> dict | None:
    """Keep a contradictory map distinct from an older box with no settings."""
    snapshot, error = await find_edge_settings_snapshot(hass, inverter_id)
    if snapshot is None and error != "not_read_yet":
        return {"kind": SMG_IDENTITY_CONFLICT}
    return snapshot


def _smg_snapshot_matches(box, model_id, snapshot, report) -> bool:
    """Check register 184 and distinguish current reads from legacy rows."""
    if report is not None and report.get("addedAt") != box.added_at:
        report = None
    if snapshot is None:
        return report is None or report.get("number") == 11
    body = snapshot.get("body")
    if (
        snapshot.get("kind") != "smg"
        or snapshot.get("model_id") != model_id
        or not isinstance(body, dict)
    ):
        return False
    number = body.get("protocolNumber")
    if type(number) is not int or (report is not None and report.get("number") != number):
        return False
    if "edge_device_id" in snapshot or "edge_added_at" in snapshot:
        return (
            snapshot.get("edge_device_id") == box.device_id
            and snapshot.get("edge_added_at") == box.added_at
        )
    # Before snapshots carried the box ID, native and Edge reads shared
    # one storage key. Require a matching report and a read after adoption.
    added = _parse_read_at(box.added_at)
    read = _parse_read_at(snapshot.get("read_at"))
    return report is not None and added is not None and read is not None and added < read


async def find_edge_settings_snapshot(hass, inverter_id: str) -> tuple[dict | None, str | None]:
    """The settings an adopted edge box posted for ``inverter_id``, read back
    from the reading stores when none is cached.

    ``(snapshot, None)`` once found; ``(None, error)`` for an inverter a box
    lists with no settings to serve (``nothing_to_configure`` or
    ``not_read_yet``, as ``missing_snapshot_error``); ``(None, None)`` when no
    adopted box lists it. A persisted read of another model than the box's
    is not served: its registers describe another address map.
    """
    data = getattr(hass, "data", {}).get(DOMAIN) or {}
    keystore = data.get("keystore")
    if keystore is None:
        return None, None
    state = await keystore.load()
    boxes = list(getattr(state, "edge_boxes", {}).values()) if state is not None else []
    box = next(
        (b for b in boxes if inverter_id in b.inverter_ids or inverter_id in b.inverters), None
    )
    if box is None:
        return None, None
    model_id = (box.inverters.get(inverter_id) or {}).get("modelId")
    if model_id is not None and settings_snapshot_kind_for(model_id) is None:
        return None, "nothing_to_configure"
    # The box updates the cache before persistence. Check both sources
    # against the same adoption and register 184 before serving either.
    stores = _entry_stores(hass)
    snapshot = (data.get(EDGE_SETTINGS_SNAPSHOTS) or {}).get(inverter_id)
    smg = model_id is not None and settings_snapshot_kind_for(model_id) == "smg"
    if smg and inverter_id not in box.inverter_ids:
        return None, SMG_IDENTITY_CONFLICT
    if snapshot is None or (not smg and model_id not in (None, snapshot.get("model_id"))):
        for store in stores:
            try:
                snapshot = await store.get_settings_snapshot(inverter_id)
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "settings_sync: could not load the edge settings of %s", inverter_id
                )
                continue
            if snapshot is not None and model_id in (None, snapshot.get("model_id")):
                break
    if smg:
        report = None
        if stores:
            try:
                state = await stores[0].get_edge_box_state(box.device_id) or {}
            except Exception:  # noqa: BLE001
                _LOGGER.exception("settings_sync: could not verify the protocol of %s", inverter_id)
                return None, SMG_IDENTITY_CONFLICT
            report = state.get("collectorProtocols", {}).get(inverter_id)
        if not _smg_snapshot_matches(box, model_id, snapshot, report):
            return None, SMG_IDENTITY_CONFLICT
    if snapshot is None or model_id not in (None, snapshot.get("model_id")):
        return None, "not_read_yet"
    data.setdefault(EDGE_SETTINGS_SNAPSHOTS, {})[inverter_id] = snapshot
    return snapshot, None


def find_known_inverter(hass, inverter_id: str) -> dict | None:
    """The inverter ``inverter_id`` as some config entry lists it, or None."""
    for state in (getattr(hass, "data", {}).get(DOMAIN) or {}).values():
        if not isinstance(state, dict):
            continue
        for inv in (state.get("entry_data") or {}).get("inverters") or []:
            if inv.get("inverter_id") == inverter_id:
                return inv
    return None


def known_inverter_model_id(inv: dict) -> str | None:
    """The model id of an entry's inverter: its harvest config's, else its own."""
    return (inv.get("harvest_config") or {}).get("model_id") or inv.get("model_id")


def missing_snapshot_error(hass, inverter_id: str) -> str:
    """Why the settings view has no snapshot for ``inverter_id``.

    ``unknown_inverter`` when no entry lists it; ``nothing_to_configure``
    when its model has no snapshot kind (the app's generic screen, and
    SolaX), so the app never waits for a read that cannot come; else
    ``not_read_yet``, which includes a PI30 inverter this add-on cannot read.
    """
    inv = find_known_inverter(hass, inverter_id)
    if inv is None:
        return "unknown_inverter"
    if settings_snapshot_kind_for(known_inverter_model_id(inv)) is None:
        return "nothing_to_configure"
    return "not_read_yet"


def settings_snapshot_response(snapshot: dict) -> dict:
    """The settings view's 200 body for a cached snapshot.

    A Deye snapshot (no ``kind``, as every row stored before other brands
    were read) answers ``{"inverterId", "modelId", "startRegister",
    "registers", "readAt"}``, plus ``batteryModeRegister`` when the snapshot
    holds the mode word. Any other kind answers
    ``{"inverterId", "modelId", "readAt"}`` plus its brand body, the keys the
    harvester would POST to the cloud's ``sync-settings`` route.
    """
    if snapshot.get("kind", "deye") == "deye":
        response = {
            "inverterId": snapshot["inverter_id"],
            "modelId": snapshot["model_id"],
            "startRegister": snapshot["start_register"],
            "registers": list(snapshot["registers"]),
        }
        # D-2126: the battery-mode word (111 / 213) read beside the batch, so
        # the app shows a voltage-mode Deye's levels in V. Absent, it shows %.
        if snapshot.get("battery_mode_register") is not None:
            response["batteryModeRegister"] = snapshot["battery_mode_register"]
        response["readAt"] = snapshot["read_at"]
        return response
    return {
        "inverterId": snapshot["inverter_id"],
        "modelId": snapshot["model_id"],
        **snapshot["body"],
        "readAt": snapshot["read_at"],
    }


def _parse_read_at(value) -> datetime | None:
    """An ISO 8601 instant with a zone, or None. A naive time is refused:
    nothing says which clock it was read on."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


async def _seed_onboarding_body(
    state: dict, inverter_id: str, model_id: str, kind: str, settings: dict, read_at
) -> str | None:
    """``seed_onboarding_settings`` for a kind with a brand body."""
    body, refusal = onboarding_body(kind, settings)
    if refusal is not None:
        return refusal
    parsed = _parse_read_at(read_at)
    if parsed is None:
        return "bad_read_at"
    snapshots = state.setdefault("settings_snapshots", {})
    if inverter_id in snapshots:
        return "already_read"
    snapshot = {
        "inverter_id": inverter_id,
        "model_id": model_id,
        "kind": kind,
        "body": body,
        "read_at": parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    await _store_onboarding_snapshot(state, inverter_id, snapshot)
    return None


async def _store_onboarding_snapshot(state: dict, inverter_id: str, snapshot: dict) -> None:
    state.setdefault("settings_snapshots", {})[inverter_id] = snapshot
    store = state.get("store")
    if store is not None:
        try:
            await store.set_settings_snapshot(snapshot)
        except Exception:  # noqa: BLE001 — the in-memory cache still serves
            _LOGGER.exception(
                "settings_sync: could not persist the onboarding read of %s", inverter_id
            )
    _LOGGER.info("settings_sync: seeded the onboarding read of inverter %s", inverter_id)


async def seed_onboarding_settings(
    hass,
    inverter_id: str,
    *,
    model_id,
    start_register,
    registers,
    read_at,
    settings: dict | None = None,
) -> str | None:
    """Seed the settings the app read while onboarding identified the inverter.

    An island station with cloud sync off cannot receive them through the API,
    so the app hands them to the add-on, and the settings view serves them
    until the settings loop's own first read replaces them.

    Returns None once seeded, or why not: ``unknown_inverter`` (no entry
    harvests it natively), ``model_mismatch``, ``bad_range`` (not the model's
    config block), ``bad_registers``, ``bad_read_at``, ``already_read``, or
    ``bad_body`` (not the brand body this inverter's model reads).

    A Deye-family model takes ``start_register`` and ``registers``. Every
    other kind takes its brand body from ``settings``, the app's whole
    snapshot, checked by ``settings_read_plan.onboarding_body``.
    The loop reads after setup, so a read it already made is fresher than the
    phone's and is never replaced.
    """
    state = None
    harvested_model = None
    harvest_config = None
    for candidate in (getattr(hass, "data", {}).get(DOMAIN) or {}).values():
        if not isinstance(candidate, dict):
            continue
        for inv in (candidate.get("entry_data") or {}).get("inverters") or []:
            if inv.get("inverter_id") != inverter_id:
                continue
            eligible = _eligible_for_settings_sync(inv)
            if eligible is not None:
                state = candidate
                harvested_model, harvest_config = eligible
                break
        if state is not None:
            break
    if state is None:
        return "unknown_inverter"
    if model_id != harvested_model:
        return "model_mismatch"

    plan = settings_read_plan_for(harvested_model, harvest_config, _is_eybond(harvest_config))
    if plan is not None and plan.kind != "deye":
        return await _seed_onboarding_body(
            state, inverter_id, harvested_model, plan.kind, settings or {}, read_at
        )

    # A partial or mis-aligned block maps to zeroed settings; the server
    # refuses one for the same reason.
    expected = config_range_for_model(harvested_model)
    if (
        expected is None
        or not isinstance(registers, list)
        or start_register != expected[0]
        or len(registers) != expected[1]
    ):
        return "bad_range"
    if not all(type(v) is int and 0 <= v <= 0xFFFF for v in registers):
        return "bad_registers"
    parsed = _parse_read_at(read_at)
    if parsed is None:
        return "bad_read_at"

    snapshots = state.setdefault("settings_snapshots", {})
    if inverter_id in snapshots:
        return "already_read"
    snapshot = {
        "inverter_id": inverter_id,
        "model_id": harvested_model,
        "start_register": expected[0],
        "registers": list(registers),
        "read_at": parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    await _store_onboarding_snapshot(state, inverter_id, snapshot)
    return None


# How long a settings-sync-rejected (4xx) inverter is skipped before the
# next POST attempt. A 403 (unbound/evicted device api-key) or other
# validation rejection is permanent — the request would be rejected forever
# — so retrying every 5-min tick just hammers the server. See item 4,
# 2026-07-25 final review ("permanent 403 loop for unbound devices").
SETTINGS_SYNC_BACKOFF_S = 6 * 60 * 60  # 6 hours


def registers_hash(regs: list[int]) -> int:
    """FNV-1a hash of register list (byte-folded).

    Identical to firmware `settings_registers_hash` and server algorithm.
    Each 16-bit register is folded into low byte then high byte.
    Uses 32-bit unsigned integer arithmetic throughout.
    """
    h = 2166136261
    for v in regs:
        # Low byte: XOR and multiply, then mask to 32-bit unsigned
        h = ((h ^ (v & 0xFF)) * 16777619) & 0xFFFFFFFF

        # High byte: XOR and multiply, then mask to 32-bit unsigned
        h = ((h ^ ((v >> 8) & 0xFF)) * 16777619) & 0xFFFFFFFF
    return h


def settings_upload_hash(registers: list[int], mode_word: int | None) -> int:
    """The upload gate's hash: the batch words, then the mode word when read.

    ``registers_hash`` stays the firmware/server algorithm over the batch; the
    mode register sits outside the batch, so a flip on the LCD with identical
    batch words has to reach the gate some other way.
    """
    if mode_word is None:
        return registers_hash(registers)
    return registers_hash([*registers, mode_word])


def should_upload(
    new_hash: int,
    cached_hash: int,
    last_uploaded_monotonic: int,
    now_monotonic: int,
    heartbeat_s: int = 1800,
) -> bool:
    """Determine if config registers should be uploaded to the server.

    Four clauses (OR):
    1. Bootstrap: last_uploaded_monotonic == 0 (never uploaded)
    2. Changed: new_hash != cached_hash (register state changed)
    3. Clock skew (fail-safe): now_monotonic < last_uploaded_monotonic (system clock went backward)
    4. Heartbeat: now_monotonic >= last_uploaded_monotonic + heartbeat_s (periodic refresh)
    """
    return (
        last_uploaded_monotonic == 0  # Bootstrap (never uploaded)
        or new_hash != cached_hash  # Changed
        or now_monotonic < last_uploaded_monotonic  # Clock skew (fail-safe)
        or now_monotonic >= last_uploaded_monotonic + heartbeat_s  # Heartbeat
    )


async def read_config_registers(
    hass,
    cfg: dict,
    model_id: str,
    chunk_size: int = 25,
    *,
    errors_out: list[str] | None = None,
    mode_out: dict[int, int] | None = None,
    read_chunks: list[list[int]] | None = None,
) -> list[int] | None:
    """Read a model's config-register block in small chunks and stitch them.

    Some new-gen Deye loggers cap single-frame batch reads; the config block
    (63 registers) is small enough for readings-style 1-12-register batches
    to work reliably, but a single 63-register frame can fail forever on
    those loggers. So this reads the block in ``chunk_size``-sized pieces
    and concatenates them in address order.

    Guard: ANY chunk failure or short read (fewer registers than requested)
    aborts the whole read and returns ``None`` — never a partial list. A
    partial config once wiped a customer's TOU configuration, so a clean
    failure here is strictly preferable to guessing with incomplete data.

    All chunk ranges are passed to the transport in a SINGLE call — one TCP
    connection, not one per chunk. ``transport._read_solarman`` /
    ``transport._read_modbus`` already accept a list of ``(unit_id, start,
    count, fc)`` ranges and read every one of them inside one connection
    (this is exactly what ``transport.read_raw``'s ``plan_ranges`` output
    relies on), so splitting the 63-register config block into
    ``chunk_size``-sized pieces only needs to change how many registers are
    requested per range — not how many connections are opened. The
    full-batch-or-none guard is unchanged: every address in the requested
    range must be present in the response, or the whole read is discarded.

    Dispatches directly to the low-level ``transport._read_solarman`` /
    ``transport._read_modbus`` helpers (the same ones ``transport.read_raw``
    uses) via ``hass.async_add_executor_job``, since we already have an
    explicit ``(start, count)`` range and don't need a full ``RegisterSpec``.

    Args:
        hass: Home Assistant instance, used to run the blocking transport
            call off the event loop.
        cfg: Transport config dict — same shape consumed elsewhere in
            harvest/ (``ip``, ``port``, ``logger_serial``, ``slave_id``,
            ``protocol``).
        model_id: Inverter model id, looked up in ``CONFIG_RANGES``.
        chunk_size: Max registers requested per transport call (default 25).
        errors_out: When given, the reason a read failed is appended to it,
            so the caller can log it at the level it chooses.

    The transport call holds the logger's lock (``harvest.device_lock``), so
    it never opens a connection while the harvest loop has one open.

    ``mode_out``, when given, receives ``{register: word}`` for the Deye battery
    mode register, read as an optional single register in the same transport
    call. A register that does not answer leaves ``mode_out`` empty and never
    fails the sweep.

    Returns:
        The full list of ``count`` registers in address order, or ``None``
        if the model is unsupported, any chunk read raised, or any chunk
        returned fewer registers than requested.

    Raises:
        ValueError: if ``chunk_size`` is not positive. A zero/negative
            chunk_size would never advance ``offset`` and silently hang the
            HA event loop forever — a caller bug, not a device-read failure,
            so it's raised rather than swallowed into ``None``.
    """
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")

    config_range = config_range_for_model(model_id)
    if config_range is None:
        _LOGGER.debug("read_config_registers: unsupported model %s", model_id)
        if errors_out is not None:
            errors_out.append(f"unsupported model {model_id}")
        return None
    start, count = config_range

    mode_reg = battery_mode_register_for_model(model_id)
    words = await read_holding_blocks(
        hass,
        cfg,
        (config_range,),
        optional=(mode_reg,) if mode_reg is not None else (),
        chunk_size=chunk_size,
        errors_out=errors_out,
        read_chunks=read_chunks,
    )
    if words is None:
        return None
    if mode_out is not None and mode_reg is not None and mode_reg in words:
        mode_out[mode_reg] = words[mode_reg]
    if read_chunks is not None:
        # The optional mode is outside the range. Its reply may arrive later.
        read_chunks[:] = [pair for pair in read_chunks if start <= pair[0] < start + count]
        if len(read_chunks) != (count + chunk_size - 1) // chunk_size:
            read_chunks.clear()
    return [words[addr] for addr in range(start, start + count)]


async def read_holding_blocks(
    hass,
    cfg: dict,
    blocks,
    *,
    optional=(),
    optional_blocks=(),
    trailing_optional_blocks=(),
    chunk_size: int = 25,
    pause_s: float = 0.0,
    errors_out: list[str] | None = None,
    read_chunks: list[list[int]] | None = None,
) -> dict[int, int] | None:
    """Read ``(start, count)`` holding-register blocks, all or nothing.

    The read ``read_config_registers`` describes, for any list of blocks:
    every block in ``chunk_size`` pieces, all in ONE transport call under the
    logger's lock, and ``None`` unless every address of every block answered.

    ``optional`` are single registers read in the same call whose absence
    does not fail the read (MUST's edition and pack words: the firmware
    posts its body without them). ``optional_blocks`` are whole blocks read
    first, in ``chunk_size`` pieces, whose absence does not fail the read
    either (an SRNE's identity, svitgrid D-2304). ``trailing_optional_blocks``
    are the same, read after every other block (an SRNE's per-slot words,
    which a unit may not answer).

    ``pause_s``, when set, is slept between two requests on the connection.

    Returns the words keyed by address, optional ones only when they
    answered.
    """
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")

    def fail(reason: str) -> None:
        if errors_out is not None:
            errors_out.append(reason)

    protocol = cfg.get("protocol", "solarman_v5")
    if protocol == "solarman_v5":
        read_fn = transport._read_solarman
    elif protocol == "modbus_tcp":
        read_fn = transport._read_modbus
    else:
        _LOGGER.debug("read_holding_blocks: unsupported protocol %s", protocol)
        fail(f"unsupported protocol {protocol}")
        return None

    unit_id = int(cfg.get("slave_id", 1))

    # Build every chunk's range up front and read them all in ONE transport
    # call (one TCP connection) — see read_config_registers' docstring.
    ranges: list[tuple[int, int, int, str]] = []
    for start, count in (*optional_blocks, *blocks, *trailing_optional_blocks):
        offset = 0
        while offset < count:
            chunk_count = min(chunk_size, count - offset)
            ranges.append((unit_id, start + offset, chunk_count, "FC03"))
            offset += chunk_count
    for address in optional:
        ranges.append((unit_id, address, 1, "FC03"))

    if pause_s:
        read_fn = functools.partial(read_fn, pause_s=pause_s)
    if read_chunks is not None:
        read_fn = functools.partial(read_fn, read_chunks=read_chunks)
    try:
        async with logger_lock(cfg):
            raw = await hass.async_add_executor_job(read_fn, cfg, ranges)
    except Exception as exc:  # noqa: BLE001 — any transport failure aborts the read
        _LOGGER.debug("read_holding_blocks: batched read of %s failed: %s", list(blocks), exc)
        fail(str(exc) or type(exc).__name__)
        return None

    slot = raw.get(unit_id, {}) if raw else {}
    words: dict[int, int] = {}
    for start, count in blocks:
        for addr in range(start, start + count):
            if addr not in slot:
                _LOGGER.debug(
                    "read_holding_blocks: short/incomplete batched read at addr=%s "
                    "count=%s (missing register %s) — aborting, no partial result",
                    start,
                    count,
                    addr,
                )
                fail(f"incomplete read, register {addr} missing")
                return None
            words[addr] = slot[addr]
    for address in optional:
        if address in slot:
            words[address] = slot[address]
    for start, count in (*optional_blocks, *trailing_optional_blocks):
        for address in range(start, start + count):
            if address in slot:
                words[address] = slot[address]
    return words


# The EyBond collector transport (`eybond_at.setup.EYBOND_PROTOCOL`), spelled
# out so this module does not import the collector stack.
_EYBOND_PROTOCOL = "eybond_at"


def _is_eybond(cfg: dict) -> bool:
    return cfg.get("protocol") == _EYBOND_PROTOCOL


def _eligible_for_settings_sync(inv: dict) -> tuple[str, dict] | None:
    """Return ``(model_id, harvest_config)`` if this inverter should be
    settings-synced, else ``None``.

    Eligible = a direct native ``harvest_config`` (solarman_v5, modbus_tcp,
    or an EyBond collector) whose ``model_id`` has a settings read plan
    (``settings_read_plan_for``). Relay/preset inverters (HA-entity
    ``entity_map``, no ``harvest_config`` at all) and MQTT-only inverters are
    never eligible — they carry no register address space to mirror, so they
    must never POST.
    """
    hc = inv.get("harvest_config")
    if not hc:
        return None
    protocol = hc.get("protocol", "solarman_v5")
    if protocol not in ("solarman_v5", "modbus_tcp", _EYBOND_PROTOCOL):
        return None
    model_id = hc.get("model_id")
    if not model_id or settings_read_plan_for(model_id, hc, _is_eybond(hc)) is None:
        return None
    return model_id, hc


async def read_settings_snapshot(
    hass,
    plan: SettingsReadPlan,
    inverter_id: str,
    model_id: str,
    cfg: dict,
    *,
    eybond_hub=None,
    errors_out: list[str] | None = None,
    refused_out: list[str] | None = None,
) -> dict | None:
    """Read one non-Deye inverter's settings into a snapshot, or None.

    The snapshot is stored as ``{"inverter_id", "model_id", "kind", "body",
    "read_at"}``, where ``body`` is the brand body in the contract's own
    camelCase keys (``settings_read_plan`` describes each one). A Deye
    snapshot keeps its older shape and is read by ``sync_inverter_once``.

    An SMG II inverter is read through the EyBond collector that reports its
    serial on ``eybond_hub``, an Anern through the executor that also writes to
    it, and every other kind over the harvest transport.

    ``refused_out`` gets the charge list that showed another inverter than the
    stored Anern.
    """

    def fail(reason: str) -> None:
        if errors_out is not None:
            errors_out.append(reason)

    if plan.kind == "pi30":
        read = getattr(_executor_of(hass, inverter_id), "read_snapshot", None)
        if read is None:
            fail("the EyBond hub is not running")
            return None
        try:
            body = await read()
        except Exception as exc:  # noqa: BLE001 — nothing partial is kept
            fail(str(exc) or type(exc).__name__)
            if refused_out is not None and (reply := getattr(exc, "charge_list", None)):
                refused_out.append(reply)
            return None
    elif plan.kind == "smg":
        if eybond_hub is None:
            fail("the EyBond hub is not running")
            return None
        from .executors.smg_settings_executor import EybondSmgSettingsExecutor

        executor = EybondSmgSettingsExecutor(
            hub=eybond_hub, inverter_serial=cfg.get("inverter_serial")
        )
        try:
            body = await executor.read_sync_body()
        except Exception as exc:  # noqa: BLE001 — any collector failure aborts the read
            fail(str(exc) or type(exc).__name__)
            return None
        if body is None:
            fail("no settings body for this protocol number, or a short block")
            return None
    else:
        words = await read_holding_blocks(
            hass,
            cfg,
            plan.blocks,
            optional=plan.extra.get("optional", ()),
            optional_blocks=plan.extra.get("optional_blocks", ()),
            trailing_optional_blocks=plan.extra.get("trailing_optional_blocks", ()),
            chunk_size=plan.extra.get("chunk_size", 25),
            pause_s=plan.extra.get("pause_s", 0.0),
            errors_out=errors_out,
        )
        if words is None:
            return None
        body = build_snapshot_body(plan, words)
        if body is None:
            fail(f"the {plan.kind} read cannot make a settings body")
            return None
    return {
        "inverter_id": inverter_id,
        "model_id": model_id,
        "kind": plan.kind,
        "body": body,
        "read_at": _utc_now_iso(),
    }


def _note_read_failure(
    inverter_id: str, model_id: str, cfg: dict, errors: list[str], failing: set[str] | None
) -> None:
    """Log a failed settings read: WARNING once per failure streak, then DEBUG."""
    reason = "; ".join(errors) or "unknown error"
    if failing is None or inverter_id not in failing:
        _LOGGER.warning(
            "settings_sync: could not read the settings of inverter %s (model %s) "
            "at %s:%s: %s. Retrying; repeat failures are logged at debug level",
            inverter_id,
            model_id,
            cfg.get("ip"),
            cfg.get("port"),
            reason,
        )
        if failing is not None:
            failing.add(inverter_id)
    else:
        _LOGGER.debug(
            "settings_sync: settings read of inverter %s failed again: %s",
            inverter_id,
            reason,
        )


def _note_read_success(inverter_id: str, failing: set[str] | None) -> None:
    """End a failure streak, if one was running."""
    if failing is not None and inverter_id in failing:
        failing.discard(inverter_id)
        _LOGGER.info("settings_sync: settings of inverter %s read again", inverter_id)


def _executor_of(hass, inverter_id: str):
    """What writes to the inverter: its reads take turns with the writes."""
    for state in (getattr(hass, "data", {}).get(DOMAIN) or {}).values():
        if isinstance(state, dict):
            executor = (state.get("executors_by_inverter") or {}).get(inverter_id)
            if executor is not None:
                return executor
    return None


def note_pi30_read_back(
    snapshots: dict[str, dict], inverter_id: str, command: str, reply: str
) -> None:
    """Put what a write read back into the settings that the app is served."""
    snapshot = snapshots.get(inverter_id)
    if snapshot is not None and snapshot.get("kind") == "pi30":
        body = snapshot["body"] | {command.lower(): reply}
        snapshots[inverter_id] = snapshot | {"body": body, "read_at": _utc_now_iso()}


def _still_bound(
    entry, api_key, inverter_id, model_id, route_id, key: str = "inverter_serial"
) -> bool:
    """A collector sweep can span a cloud opt-out or an inverter replacement."""
    if not _cloud_ingest_enabled(entry) or entry.data.get("api_key") != api_key:
        return False
    matching = [
        inv for inv in entry.data.get("inverters") or [] if inv.get("inverter_id") == inverter_id
    ]
    if len(matching) != 1:
        return False
    inv = matching[0]
    cfg = inv.get("harvest_config") or {}
    return (
        _is_eybond(cfg)
        and cfg.get("model_id") == model_id
        and inv.get("model_id", model_id) == model_id
        and cfg.get(key) == route_id
    )


async def sync_inverter_once(
    hass,
    api_client,
    api_key: str,
    inverter_id: str,
    model_id: str,
    cfg: dict,
    cache: dict[str, tuple[int, int]],
    *,
    heartbeat_s: int = 1800,
    now_monotonic_fn=time.monotonic,
    backoff_until: dict[str, float] | None = None,
    cloud_ingest_enabled: bool = True,
    snapshots: dict[str, dict] | None = None,
    failing: set[str] | None = None,
    eybond_hub=None,
    entry=None,
    reports: SettingsReports | None = None,
) -> bool:
    """One settings-sync cycle for a single already-eligible inverter.

    Read -> cache -> hash -> ``should_upload`` -> POST.

    Deye, SRNE, Anern and native EyBond snapshots can upload with cloud ingest
    enabled. An SMG II upload needs a live session matching the inverter
    serial and protocol. All other kinds stay local.

    ``snapshots`` maps ``inverter_id`` to the last successful read (for a
    Deye: ``inverter_id``, ``model_id``, ``start_register``, ``registers``,
    ``read_at``; for any other kind see ``read_settings_snapshot``) and is
    replaced on EVERY successful read, whether or not a
    POST follows — the island settings view serves it.

    With ``cloud_ingest_enabled`` False the cycle stops after the cache: no
    POST, and the 4xx backoff (which only guards POSTs) does not skip the
    read. Island mode keeps settings on the LAN.

    ``failing`` holds the inverters whose last read failed. A read failure is
    a WARNING for the first failure of a streak and DEBUG for the rest, so a
    fast retry does not repeat the warning; without the set, every failure
    warns.

    ``cache`` maps
    ``inverter_id -> (last_hash, last_uploaded_monotonic)`` and is updated
    ONLY when the POST returns True (2xx) — a failed POST, or a cycle where
    ``should_upload`` said no, leaves the cache untouched so the next cycle
    re-evaluates from the same last-known-good state (bootstrap/changed/
    heartbeat clauses all still apply next time).

    ``backoff_until`` maps ``inverter_id -> monotonic timestamp`` until which
    this inverter is skipped entirely (no register read, no POST) after a
    4xx ``SettingsSyncRejected`` — permanent rejections (e.g. an unbound
    device api-key) would otherwise retry every 5-min tick forever (the A2
    permanent-403-loop gap). A 5xx / transport error is unaffected and still
    retries next cycle as before.

    Returns True iff a POST was sent and accepted.
    """
    now = now_monotonic_fn()

    plan = settings_read_plan_for(model_id, cfg, _is_eybond(cfg))
    if plan is None:  # pragma: no cover — caller already filtered this
        return False
    if plan.kind != "deye":
        serial = cfg.get("inverter_serial")
        session = (
            eybond_hub.session_for(serial)
            if cloud_ingest_enabled and plan.kind == "smg" and eybond_hub and serial
            else None
        )
        read_errors: list[str] = []
        refused: list[str] = []
        snapshot = await read_settings_snapshot(
            hass,
            plan,
            inverter_id,
            model_id,
            cfg,
            eybond_hub=eybond_hub,
            errors_out=read_errors,
            refused_out=refused,
        )
        if snapshot is None:
            _note_read_failure(inverter_id, model_id, cfg, read_errors, failing)
            if (
                refused
                and cloud_ingest_enabled
                and api_key
                and (
                    entry is None
                    or _still_bound(
                        entry, api_key, inverter_id, model_id, cfg["collector_pn"], "collector_pn"
                    )
                )
            ):
                await _upload_refused_list(
                    api_client,
                    api_key,
                    inverter_id,
                    model_id,
                    refused[0],
                    cache,
                    now,
                    heartbeat_s,
                    backoff_until,
                )
            return False
        _note_read_success(inverter_id, failing)
        # For the cloud alone: it is neither stored nor served here.
        pn_told = snapshot["body"].pop("collectorPn", None)
        if snapshots is not None:
            snapshots[inverter_id] = snapshot
        if plan.kind == "srne":
            return await _upload_srne(
                api_client,
                api_key,
                inverter_id,
                model_id,
                snapshot["body"],
                cache,
                now,
                heartbeat_s,
                backoff_until,
                cloud_ingest_enabled=cloud_ingest_enabled,
            )
        if plan.kind == "pi30":
            if not cloud_ingest_enabled or not api_key:
                return False
            pn = cfg["collector_pn"]
            if entry is not None and not _still_bound(
                entry, api_key, inverter_id, model_id, pn, "collector_pn"
            ):
                return False
            return await _upload_body(
                api_client.sync_pi30_settings,
                api_key,
                inverter_id,
                model_id,
                snapshot["body"] | stick_number("collectorPn", pn_told),
                cache,
                now,
                heartbeat_s,
                backoff_until,
            )
        if (
            session is None
            or not api_key
            or not inverter_id
            or cfg.get("model_id") != model_id
            or cfg.get("inverter_serial") != serial
            or eybond_hub.session_for(serial) is not session
            or (
                entry is not None
                and (
                    _eybond_hub_of(hass, entry) is not eybond_hub
                    or not _still_bound(entry, api_key, inverter_id, model_id, serial)
                )
            )
            or (backoff_until is not None and now < backoff_until.get(inverter_id, 0))
        ):
            return False
        # read_sync_body adds register 171 only when the live serial and
        # protocol match the handshake. Never upload a saved LAN snapshot.
        body = snapshot["body"]
        device = body.get("deviceType")
        if type(device) is not int or not 0 < device < 65535:
            return False
        checked, error = onboarding_body("smg", body)
        if error:
            return False
        checked["deviceType"] = device
        if "firmware" in body:
            checked["firmware"] = body["firmware"]
        checked |= stick_number("collectorSerial", getattr(session, "serial", None))
        # The same words may describe another layout or optional block.
        digest = registers_hash(list(json.dumps([model_id, checked], sort_keys=True).encode()))
        return await _upload_if_due(
            api_client.sync_smg_settings,
            api_key,
            inverter_id,
            model_id,
            {"body": checked},
            digest,
            cache,
            now,
            heartbeat_s,
            backoff_until,
        )

    if cloud_ingest_enabled and backoff_until is not None:
        until = backoff_until.get(inverter_id)
        if until is not None and now < until:
            _LOGGER.debug(
                "settings_sync: inverter %s still in 4xx backoff (until=%.0f, now=%.0f), skipping",
                inverter_id,
                until,
                now,
            )
            return False

    errors: list[str] = []
    mode_words: dict[int, int] = {}
    read_chunks: list[list[int]] = []
    registers = await read_config_registers(
        hass,
        cfg,
        model_id,
        errors_out=errors,
        mode_out=mode_words,
        read_chunks=read_chunks if cloud_ingest_enabled else None,
    )
    if registers is None:
        _note_read_failure(inverter_id, model_id, cfg, errors, failing)
        return False
    _note_read_success(inverter_id, failing)

    config_range = config_range_for_model(model_id)
    if config_range is None:  # pragma: no cover — caller already filtered this
        return False
    start, _count = config_range

    mode_word = next(iter(mode_words.values()), None)

    if snapshots is not None:
        snapshot = {
            "inverter_id": inverter_id,
            "model_id": model_id,
            "start_register": start,
            "registers": list(registers),
            "read_at": _utc_now_iso(),
        }
        if mode_word is not None:
            snapshot["battery_mode_register"] = mode_word
        snapshots[inverter_id] = snapshot

    if not cloud_ingest_enabled:
        _LOGGER.debug(
            "settings_sync: cloud ingest is off; settings of inverter %s stay on the LAN",
            inverter_id,
        )
        return False

    new_hash = settings_upload_hash(registers, mode_word)
    data = {"start_register": start, "registers": registers}
    if mode_word is not None:
        data["battery_mode_register"] = mode_word
    if read_chunks:
        measured = datetime.fromtimestamp(read_chunks[-1][1] / 1000, UTC)
        data["read_at"] = measured.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        data["read_chunks"] = read_chunks
    ok = await _upload_if_due(
        api_client.sync_settings,
        api_key,
        inverter_id,
        model_id,
        data,
        new_hash,
        cache,
        now,
        heartbeat_s,
        backoff_until,
        force=reports is not None and reports.check_due(inverter_id, read_chunks),
    )
    if ok and reports is not None and read_chunks:
        reports.uploaded(inverter_id, read_chunks[0][1])
    return ok


async def _upload_srne(
    api_client,
    api_key,
    inverter_id,
    model_id,
    body,
    cache,
    now,
    heartbeat_s,
    backoff_until,
    *,
    cloud_ingest_enabled: bool,
) -> bool:
    """POST an SRNE body (svitgrid D-2304), the one an Edge board posts.

    The blocks go whole or not at all: ``read_settings_snapshot`` returns no
    snapshot unless every settings word answered.
    """
    if not cloud_ingest_enabled or not api_key or not inverter_id:
        return False
    return await _upload_body(
        api_client.sync_srne_settings,
        api_key,
        inverter_id,
        model_id,
        body,
        cache,
        now,
        heartbeat_s,
        backoff_until,
    )


async def _upload_refused_list(
    api_client, api_key, inverter_id, model_id, reply, cache, now, heartbeat_s, backoff_until
) -> None:
    """Tell the API the charge list that refused the inverter, so that no event
    and no other host opens the settings of an EVO-4200 on it (svitgrid D-3743).

    The body has no ``qpiri``, so an API without the rule stores nothing. The
    API keeps the list and answers 409, which must not hold back the next copy
    of the settings.
    """

    async def post(**kw) -> bool:
        try:
            return await api_client.sync_pi30_settings(**kw)
        except SettingsSyncRejected as exc:
            if exc.status != 409:
                raise
            return True

    body = {"protocol": "pi30", "qmuchgcr": reply}
    await _upload_body(
        post, api_key, inverter_id, model_id, body, cache, now, heartbeat_s, backoff_until
    )


async def _upload_body(
    post, api_key, inverter_id, model_id, body, cache, now, heartbeat_s, backoff_until
) -> bool:
    """POST a brand body when it changed or its heartbeat is due."""
    if backoff_until is not None and now < backoff_until.get(inverter_id, 0):
        return False
    digest = registers_hash(list(json.dumps([model_id, body], sort_keys=True).encode()))
    return await _upload_if_due(
        post,
        api_key,
        inverter_id,
        model_id,
        {"body": body},
        digest,
        cache,
        now,
        heartbeat_s,
        backoff_until,
    )


async def _upload_if_due(
    post,
    api_key,
    inverter_id,
    model_id,
    data,
    new_hash,
    cache,
    now,
    heartbeat_s,
    backoff_until,
    *,
    force=False,
) -> bool:
    cached_hash, last_uploaded = cache.get(inverter_id, (0, 0))
    if not force and not should_upload(new_hash, cached_hash, last_uploaded, now, heartbeat_s):
        return False
    try:
        ok = await post(api_key=api_key, inverter_id=inverter_id, model_id=model_id, **data)
    except SettingsSyncRejected as exc:
        if backoff_until is not None:
            backoff_until[inverter_id] = now + SETTINGS_SYNC_BACKOFF_S
        _LOGGER.warning(
            "settings_sync: inverter %s rejected (HTTP %s) — backing off for %ss",
            inverter_id,
            exc.status,
            SETTINGS_SYNC_BACKOFF_S,
        )
        return False

    if ok:
        cache[inverter_id] = (new_hash, now)
    else:
        _LOGGER.warning(
            "settings_sync: POST failed/rejected for inverter %s; cache left "
            "untouched, will retry next cycle",
            inverter_id,
        )
    return bool(ok)


async def settings_sync_tick(
    hass,
    api_client,
    api_key: str,
    inverters: list[dict],
    cache: dict[str, tuple[int, int]],
    *,
    heartbeat_s: int = 1800,
    now_monotonic_fn=time.monotonic,
    backoff_until: dict[str, float] | None = None,
    cloud_ingest_enabled: bool = True,
    snapshots: dict[str, dict] | None = None,
    failing: set[str] | None = None,
    eybond_hub=None,
    entry=None,
    reports: SettingsReports | None = None,
) -> None:
    """One pass over every inverter on an entry: sync each eligible one.

    Ineligible inverters (relay/preset — no ``harvest_config`` — or a
    ``harvest_config`` whose model has no settings read plan) are skipped
    with zero reads and zero POSTs; this is the enforcement point for
    "preset/MQTT-only inverters must never POST". A per-inverter exception is
    caught and logged so one bad inverter can't stall the rest of the tick.

    ``backoff_until`` (per-inverter 4xx backoff — see ``sync_inverter_once``)
    is threaded through unchanged so it persists across ticks within the same
    loop instance, same as ``cache``. ``eybond_hub`` reaches the SMG II
    inverters on an EyBond collector.
    """
    for inv in inverters:
        eligible = _eligible_for_settings_sync(inv)
        if eligible is None:
            continue
        model_id, cfg = eligible
        inverter_id = inv.get("inverter_id")
        if not inverter_id:
            continue
        try:
            await sync_inverter_once(
                hass,
                api_client,
                api_key,
                inverter_id,
                model_id,
                cfg,
                cache,
                heartbeat_s=heartbeat_s,
                now_monotonic_fn=now_monotonic_fn,
                backoff_until=backoff_until,
                cloud_ingest_enabled=cloud_ingest_enabled
                and (not _is_eybond(cfg) or inv.get("model_id", model_id) == model_id),
                snapshots=snapshots,
                failing=failing,
                eybond_hub=eybond_hub,
                entry=entry,
                reports=reports,
            )
        except Exception:  # noqa: BLE001 — one inverter's failure must not block others
            _LOGGER.exception("settings_sync: tick failed for inverter %s", inverter_id)


def _eybond_hub_of(hass, entry):
    """The entry's running EyBond hub, or None.

    Read every tick: setup starts the hub after this loop, and stores it in
    ``hass.data`` only once setup finishes. Until then an SMG II read fails
    and takes the fast first-read retry like any other failed read.
    """
    state = (getattr(hass, "data", {}).get(DOMAIN) or {}).get(entry.entry_id)
    return state.get("eybond_hub") if isinstance(state, dict) else None


async def _seed_snapshots(store, eligible: dict[str, str], snapshots: dict[str, dict]) -> None:
    """Load persisted reads for inverters with none in memory.

    A read persisted for a different model is skipped: after a model change
    its registers describe another address map.
    """
    for inverter_id, model_id in eligible.items():
        if inverter_id in snapshots:
            continue
        try:
            snapshot = await store.get_settings_snapshot(inverter_id)
        except Exception:  # noqa: BLE001 — a missing seed only delays the view
            _LOGGER.exception("settings_sync: could not load saved settings of %s", inverter_id)
            continue
        if snapshot is not None and snapshot.get("model_id") == model_id:
            snapshots[inverter_id] = snapshot


async def settings_sync_loop(
    hass,
    entry,
    *,
    lifecycle=None,
    interval_s: int = 300,
    heartbeat_s: int = 1800,
    api_client=None,
    sleep_fn=asyncio.sleep,
    now_monotonic_fn=time.monotonic,
    snapshots: dict[str, dict] | None = None,
    store=None,
    cloud_upload: bool = True,
    reports: SettingsReports | None = None,
) -> None:
    """Every ``interval_s`` (default 300s / 5 min), settings-sync every
    register-capable inverter on this config entry.

    First read: until every eligible inverter has been read once in this run,
    a tick that leaves one unread is followed by a short delay from
    ``_FIRST_READ_RETRY_S`` instead of ``interval_s``, and that retry reads
    only the inverters still unread. Once the delays run out, or every
    inverter has been read, the loop keeps ``interval_s``.

    Cloud ingest: the entry's ``cloud_ingest_enabled`` flag is re-read every
    tick. While it is off, reads are cached and never POSTed.

    ``cloud_upload=False`` is a true island: reads are cached and never
    POSTed whatever the flag says, and the loop never touches the entry's
    ``api_key`` or ``api_base``, which a local-only entry does not have.

    ``snapshots`` receives every successful read (see ``sync_inverter_once``);
    pass the dict the island settings view reads. With a ``store``, each new
    read is persisted, and on the first tick an inverter with no read yet is
    seeded from the store, so the view can answer straight after a restart.
    A seeded read does not count as a read of this run.

    ``reports`` names an inverter whose settings a command just changed. It
    gets one tick of its own during the sleep, under the same rules, and the
    sleep ends when it would have ended anyway. When that tick fails, nothing
    repeats it before the regular one.

    Lifecycle: exits when ``hass.is_stopping`` is True or (when provided)
    ``lifecycle.active`` becomes False — same contract as the other
    long-running loops (readings publisher, direct-harvest, command poller).

    ``api_client`` defaults to a fresh ``SvitgridApiClient`` sharing hass's
    shared aiohttp session (same construction pattern used elsewhere in
    ``__init__.py``); pass one explicitly in tests. Re-reads
    ``entry.data.get("inverters")`` every tick so a live options/entry update
    (add/remove/edit inverter, switch read source) takes effect on the next
    cycle without a reload. The per-inverter hash/heartbeat cache AND the
    per-inverter 4xx-backoff cache both live only for the lifetime of this
    loop instance — a reload/restart resets them, which just re-triggers
    each inverter's bootstrap clause (and, for a still-403ing device, one
    more rejected POST before backing off again) once more on the next tick
    — not a correctness issue.
    """
    if cloud_upload and api_client is None:
        from homeassistant.helpers import aiohttp_client

        from .api_client import SvitgridApiClient

        session = aiohttp_client.async_get_clientsession(hass)
        api_client = SvitgridApiClient(session, api_base=entry.data["api_base"])

    api_key = entry.data["api_key"] if cloud_upload else None
    cache: dict[str, tuple[int, int]] = {}
    backoff_until: dict[str, float] = {}
    if snapshots is None:
        snapshots = {}
    failing: set[str] = set()
    read_this_run: set[str] = set()
    first_retries = 0
    retrying = False
    seeded = store is None

    def active() -> bool:
        return not hass.is_stopping and (lifecycle is None or lifecycle.active)

    async def tick(due: list[dict]) -> None:
        before = dict(snapshots)
        await settings_sync_tick(
            hass,
            api_client,
            api_key,
            due,
            cache,
            heartbeat_s=heartbeat_s,
            now_monotonic_fn=now_monotonic_fn,
            backoff_until=backoff_until,
            cloud_ingest_enabled=cloud_upload and _cloud_ingest_enabled(entry),
            snapshots=snapshots,
            failing=failing,
            eybond_hub=_eybond_hub_of(hass, entry),
            entry=entry,
            reports=reports,
        )
        for inv_id, snapshot in snapshots.items():
            if before.get(inv_id) is snapshot:
                continue
            read_this_run.add(inv_id)
            if store is not None:
                try:
                    await store.set_settings_snapshot(snapshot)
                except Exception:  # noqa: BLE001 — the in-memory cache still serves
                    _LOGGER.exception("settings_sync: could not persist settings of %s", inv_id)

    async def sleep_and_report(seconds: float) -> None:
        if reports is None:
            await sleep_fn(seconds)
            return
        sleeping = asyncio.ensure_future(sleep_fn(seconds))
        asked = None
        try:
            while not sleeping.done():
                asked = asyncio.ensure_future(reports.next_due())
                await asyncio.wait({sleeping, asked}, return_when=asyncio.FIRST_COMPLETED)
                if asked.done() and active():
                    changed = asked.result()
                    inverters = entry.data.get("inverters") or []
                    await tick([inv for inv in inverters if inv.get("inverter_id") == changed])
        finally:
            for task in (sleeping, asked):
                if task is not None:
                    task.cancel()
        await sleeping

    _LOGGER.info("Settings-sync loop started for entry %s", entry.entry_id)
    while active():
        inverters = entry.data.get("inverters") or []
        eligible = {
            inv["inverter_id"]: model_and_cfg[0]
            for inv in inverters
            if inv.get("inverter_id")
            and (model_and_cfg := _eligible_for_settings_sync(inv)) is not None
        }
        # A removed inverter must not keep answering on the LAN.
        for stale_id in [i for i in snapshots if i not in eligible]:
            del snapshots[stale_id]
        if not seeded:
            seeded = True
            await _seed_snapshots(store, eligible, snapshots)

        due = inverters
        if retrying:
            due = [inv for inv in inverters if inv.get("inverter_id") not in read_this_run]
        await tick(due)

        unread = any(inv_id not in read_this_run for inv_id in eligible)
        retrying = unread and first_retries < len(_FIRST_READ_RETRY_S)
        if retrying:
            next_sleep_s = min(_FIRST_READ_RETRY_S[first_retries], interval_s)
            first_retries += 1
        else:
            next_sleep_s = interval_s
        await sleep_and_report(next_sleep_s)
    _LOGGER.info("Settings-sync loop stopped for entry %s", entry.entry_id)
