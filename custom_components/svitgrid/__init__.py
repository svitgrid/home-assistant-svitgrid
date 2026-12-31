"""Svitgrid custom component — B1 MVP.

Wires everything together:
  - Reads `svitgrid:` block from configuration.yaml
  - Validates entity_map has all 5 required fields
  - Bootstraps if first-run; loads saved state otherwise
  - Starts readings publisher + command poller as long-running tasks
  - Unregisters cleanly on hass stop
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
from datetime import UTC, datetime
from types import SimpleNamespace

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from . import pi30_leaving, stick_issues, stick_port
from .activity import ActivityTracker
from .api_client import SvitgridApiClient, async_integration_version
from .battery_maintenance import battery_maintenance_store
from .battery_sign import preset_is_discharge_positive
from .bms_packs import BmsPackStore
from .bms_temperature import household_bms_states
from .bootstrap import run_first_time
from .cloud_endpoint_handler import probe_endpoint_auth
from .cloud_inverters import async_note_answer
from .command_ledger import CommandLedger, LedgerFile
from .command_poller import run_loop as run_command_loop
from .const import (
    COMMAND_POLL_INTERVAL_S,
    CONF_LOCAL_ONLY,
    DEFAULT_API_BASE,
    DOMAIN,
    HOURLY_RETENTION_S,
    LEGACY_ISLAND_DEVICE_ID,
    LOCAL_PAIRING_GRANT,
    RAW_RETENTION_S,
    READINGS_DB_FILE,
    READINGS_DB_SUBDIR,
    READINGS_INTERVAL_S,
    REQUIRED_FIELDS,
    ROLLUP_INTERVAL_S,
)
from .direct_commands import DirectCommands
from .edge_command_queue import EdgeCommandQueue
from .edge_entities import EdgeEntitiesCoordinator
from .entry_reload import consume_listener_reload_skip
from .executors import create_executor
from .executors.edge_box import EdgeBoxExecutor
from .executors.locked import LockedExecutor
from .executors.pi30_rule_executor import Pi30RuleExecutor
from .executors.smg_settings_executor import EybondSmgSettingsExecutor
from .executors.yaml_dispatcher import YamlDispatcher
from .eybond_at.pi30_settings import STICK_ONLY_MODELS
from .eybond_at.read_now import StickReadNow
from .eybond_at.setup import is_eybond_harvest, start_eybond_hub
from .eybond_at.spi import SPI_MODEL
from .file_log import async_ensure_file_log
from .harvest.brand_commands import edge_inverter
from .harvest.charge_cap_guard import ChargeCapGuard, run_charge_cap_guard_loop
from .harvest.engine import run_direct_harvest_loop
from .harvest.event_scheduler_loop import run_event_scheduler_loop
from .harvest.read_now import ReadNowTrigger
from .harvest.spec_health import build_spec
from .harvest.spec_source import RegisterSpecStore, resolve_register_spec
from .harvest.write_executor import WriteExecutor
from .history_upload import HistoryUploader, run_history_upload
from .http_views import ensure_hello_view, register_views
from .inverter_entry import harvest_config_from_api
from .island_event_store import IslandEventStore
from .island_lan import _cloud_copy_of, is_true_island
from .island_report import run_island_report_loop
from .island_send import IslandSendRelay
from .key_policy import key_store_report
from .keystore import (
    ENTRY_ISLAND_DEVICE_IDS,
    ENTRY_TRUSTED_KEY_IDS,
    PAIRING_ISLAND_DEVICE_ID_PREFIX,
    SvitgridKeystore,
    pairing_island_device_id,
)
from .lifecycle import DEPROVISIONED, LifecycleState
from .local_pairing import PAIRING_PHONE_KEY
from .matter.setup import async_start_matter_host
from .mqtt_control import MqttControlState
from .mqtt_wake import run_loop as run_mqtt_wake_loop
from .ocpp.setup import async_start_ocpp_host, lan_ip_source
from .operations_journal import SOURCE_INVERTER, OperationsJournal, now_iso, record_safely
from .outage_schedule import OutageSchedule, run_outage_schedule_loop
from .panel import register_panel, remove_panel
from .pi30_holds import pi30_hold_store
from .preset_refresh import refresh_entry_inverters
from .reading_sender import Cadence, run_sender_loop
from .reading_store import ReadingStore, history_box_inverters, history_keeps_inverters
from .readings_publisher import run_loop as run_readings_loop
from .settings_reports import SettingsReports
from .settings_sync import (
    edge_control_settings,
    edge_executor_settings,
    find_settings_snapshot,
    note_pi30_read_back,
)
from .settings_sync import settings_sync_loop as run_settings_sync_loop
from .signed_requests import save_memory_at_stop
from .telegram.liveness_source import (
    entry_for_inverter,
    island_liveness,
    island_string_inputs,
    island_summary_totals,
)
from .telegram.runtime import TelegramRuntime, household_key
from .telegram.views import async_ensure_telegram_views, telegram_state, unlink_device
from .tuya.setup import async_start_tuya_host
from .zigbee_devices import ZigbeeDeviceStore
from .zigbee_lan import rule_socket_switcher

_LOGGER = logging.getLogger(__name__)


def _telegram_now() -> datetime:
    """The clock island Telegram alerts are judged against. Tests pin it."""
    return datetime.now(UTC)


def _telegram_entry_for(hass: HomeAssistant, store_entry: ConfigEntry, inverter_id: str):
    """The config entry an inverter's household belongs to (`entry_for_inverter`)."""
    return entry_for_inverter(hass, store_entry, inverter_id)


async def _feed_telegram(hass: HomeAssistant, store_entry: ConfigEntry, reading: dict) -> None:
    """Hand one stored reading to the Telegram runtime, for a full island only.

    With the cloud copy on, the cloud sends the household's alerts (spec
    decision 8), so the reading never reaches the detector.
    """
    runtime = (hass.data.get(DOMAIN) or {}).get("telegram")
    inverter_id = reading.get("inverterId")
    if not isinstance(runtime, TelegramRuntime) or not isinstance(inverter_id, str):
        return
    entry = _telegram_entry_for(hass, store_entry, inverter_id)
    if _cloud_copy_of(entry):
        return
    await runtime.on_reading(household_key(entry), inverter_id, reading)


async def _rule_notice(hass: HomeAssistant, entry: ConfigEntry, event: dict, phase: str) -> None:
    """Hand a rule's start or stop to the Telegram runtime, for a full island only."""
    runtime = (hass.data.get(DOMAIN) or {}).get("telegram")
    if not isinstance(runtime, TelegramRuntime):
        return
    inverter_id = event.get("inverterId")
    owner = _telegram_entry_for(hass, entry, inverter_id) if isinstance(inverter_id, str) else entry
    if _cloud_copy_of(owner):
        return
    await runtime.on_rule_notice(household_key(owner), event, phase)


async def _start_telegram(hass: HomeAssistant, entry: ConfigEntry, store) -> None:
    """Start the install's one Telegram runtime and feed it this entry's readings.

    The first entry set up starts the runtime; the last one unloaded stops it
    (`_stop_telegram_if_last`). Never raises: alerts must not block setup.
    """
    try:
        domain = hass.data.setdefault(DOMAIN, {})
        if not isinstance(domain.get("telegram"), TelegramRuntime):
            runtime = TelegramRuntime(
                hass,
                await telegram_state(hass),
                lambda: aiohttp_client.async_get_clientsession(hass),
                lambda: _telegram_now(),
                liveness_source=lambda: island_liveness(hass),
                summary_totals=lambda household_id, from_day, to_day: island_summary_totals(
                    hass, household_id, from_day, to_day
                ),
                strings_source=lambda since_ms: island_string_inputs(hass, since_ms),
            )
            await runtime.start()
            # Only a started runtime is kept, so a failed start is retried
            # at the next setup.
            domain["telegram"] = runtime
        if store is not None:
            entry.async_on_unload(
                store.add_reading_listener(lambda reading: _feed_telegram(hass, entry, reading))
            )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not start island Telegram alerts")


async def _stop_telegram_if_last(hass: HomeAssistant) -> None:
    """Stop the Telegram runtime once no config entry is set up."""
    domain = hass.data.get(DOMAIN) or {}
    if any(e.entry_id in domain for e in hass.config_entries.async_entries(DOMAIN)):
        return
    runtime = domain.pop("telegram", None)
    if not isinstance(runtime, TelegramRuntime):
        return
    try:
        await runtime.stop()
        state = domain.get("telegram_state")
        if state is not None:
            # Write the detector state now, not after the save delay, so a
            # restart right after the unload finds an ongoing outage and does
            # not tell it twice.
            await state.flush()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not stop island Telegram alerts")


async def _edge_settings(hass: HomeAssistant, inverter_id: str) -> dict | None:
    """The settings an adopted edge box posted for ``inverter_id``, or None."""
    return await edge_control_settings(hass, inverter_id)


async def _bms_states(hass: HomeAssistant, entry_id: str) -> dict | None:
    """Every adopted edge box's latest BMS report, then the packs the phones
    posted over the LAN (svitgrid#1329), or None with neither store.

    The stores are created after the scheduler starts, so they are looked up
    on each call rather than captured."""
    packs = (hass.data.get(DOMAIN, {}).get(entry_id) or {}).get("bms_packs")
    phones = hass.data.get(DOMAIN, {}).get("bms_report_store")
    return household_bms_states(
        await packs.async_states() if packs is not None else None,
        await phones.async_phone_states() if phones is not None else None,
    )


async def _zigbee_condition_docs(hass: HomeAssistant, entry_id: str, device_ids: list[str]):
    """The adopted boxes' Zigbee devices a rule names, as the cloud's
    documents (svitgrid D-2161), or none without the store. Looked up on each
    call: the store is created after the scheduler starts."""
    devices = (hass.data.get(DOMAIN, {}).get(entry_id) or {}).get("zigbee_devices")
    return await devices.async_condition_docs(device_ids) if devices is not None else {}


async def _start_local_store(
    hass: HomeAssistant,
    api_client,
    api_key: str,
    activity=None,
    active_ids=None,
    cloud_ingest_enabled: bool = True,
    discharge_positive_ids=None,
    control: MqttControlState | None = None,
    device_id: str | None = None,
    history_inverter_ids: set[str] | None = None,
    box_inverter_ids: set[str] | None = None,
):
    """Create the per-entry local store, seed the shared lifecycle holder from
    persisted state, register the read views once, and (only when the device is
    still active) start the sender + rollup timer. Returns (store, cadence,
    sender_task, cancel_rollup, lifecycle).

    ``control`` (Task 3) is the shared ``MqttControlState`` — when the caller
    passes the SAME instance also given to the MQTT wake client
    (`run_mqtt_wake_loop`), the sender's MQTT-primary decision reflects the
    live `mqttPublishReadings`/cadence config the wake client learns from
    `devices/{deviceId}/config`. Left as None for callers (e.g. the YAML setup
    path) that don't wire a wake client — `drain_once` then always uses HTTP,
    same as before Task 3.

    active_ids: set of inverter_id strings currently in the active config.
    Orphaned readings_raw rows (for inverter ids NOT in active_ids) are pruned
    BEFORE the sender starts so they cannot block the new inverter's queue
    (head-of-line blocking after a re-pair that changes the inverter id).

    cloud_ingest_enabled: when False (pure island mode), the cloud sender
    (run_sender_loop) is NOT spawned. The local store, rollup timer, and all
    harvest/readings loops run regardless — only the cloud upload path is gated.

    When the persisted lifecycle is not active (paused/deprovisioned), the
    sender loop and rollup timer are NOT started; their slots are returned as
    None. Views/panel registration is always performed by the caller path.

    device_id: the entry's edge device id, which SCOPES the persisted lifecycle.
    readings.db is one file per HA install and `deprovisioned` is terminal, so
    without this a single 410 (household deleted → key revoked) muted the whole
    install forever — re-pairing mints a new device and a new key, the pairing
    finalizes, and the sender still never starts. Rows left by a version that
    did not record a device are discarded here, because nothing shows whom they
    describe; the server re-decides on the next request.

    history_inverter_ids: the inverters whose island history this device
    uploads on the way back (svitgrid D-2103). Each start records whether the
    cloud copy is on, BEFORE the sender starts: the first start with it on
    after an island hands the island's unsent rows to the history upload, so
    the live sender never sends them too.

    box_inverter_ids: the inverters adopted edge boxes read. The live sender
    never sends their rows (svitgrid D-2312): the box's island readings are its
    own device's, and the cloud refuses them on this add-on's key."""
    from datetime import UTC, datetime, timedelta

    from homeassistant.helpers.event import async_track_time_interval

    db_dir = hass.config.path(READINGS_DB_SUBDIR)
    # os.makedirs's 2nd positional arg is `mode`, not `exist_ok`; bind exist_ok
    # as a keyword via partial so a pre-existing dir doesn't raise.
    from functools import partial

    await hass.async_add_executor_job(partial(os.makedirs, db_dir, exist_ok=True))
    store = ReadingStore(hass, os.path.join(db_dir, READINGS_DB_FILE))
    # Let the store (and thus the /sync-status view + panel footer) know whether
    # this entry uploads to the cloud. In pure island mode the sender never runs,
    # so readings stay 'pending' by design — the panel must not flag that as an
    # error.
    store.cloud_ingest_enabled = cloud_ingest_enabled

    # The box inverters an island or its upload still needs (svitgrid D-2313):
    # the app forgets the boxes on the way back, maybe before this reload, and
    # their rows must outlive the forget until the history upload sent them.
    history_box_ids: set[str] = set()
    if device_id:
        try:
            history_box_ids = history_keeps_inverters(await store.history_state(device_id))
        except Exception:  # noqa: BLE001 - never let the way back block setup
            _LOGGER.exception("could not read the history upload state")
    if active_ids is not None:
        active_ids = set(active_ids) | history_box_ids

    # Prune orphaned rows BEFORE the sender starts (re-pair queue poison fix).
    if active_ids is not None:
        pruned = await store.prune_inverters_not_in(active_ids)
        if pruned:
            _LOGGER.info(
                "Pruned %d orphaned readings_raw row(s) for inverters not in active config %s",
                pruned,
                active_ids,
            )

    cadence = Cadence()

    # Register the read HTTP views once per hass. A second config entry would
    # otherwise crash on duplicate view registration. SP1 limitation: the panel
    # serves the FIRST entry's store.
    hass.data.setdefault(DOMAIN, {})
    if not hass.data[DOMAIN].get("_views_registered"):
        register_views(hass, store)
        hass.data[DOMAIN]["_views_registered"] = True

    # Seed the shared lifecycle holder from persisted state. The activity
    # tracker (if any) is mirrored into the status sensor on lifecycle changes.
    # Stamp the device FIRST: it is what get_lifecycle/set_lifecycle scope on.
    store.device_id = device_id
    persisted = await store.get_lifecycle()
    lifecycle = LifecycleState(
        state=persisted["state"],
        reason=persisted["reason"],
        since=persisted["since"],
        activity=activity,
    )

    if lifecycle.state == DEPROVISIONED:
        # Only the terminal deprovisioned state skips the sender and rollup
        # timer. Paused devices must still run loops so the command poller can
        # detect an operator re-enable.
        return store, cadence, None, None, lifecycle

    # The way back from an island (svitgrid D-2103). A local-only entry has no
    # cloud to go back to.
    if device_id and not str(device_id).startswith("local:"):
        try:
            await store.note_cloud_copy(
                device_id,
                bool(cloud_ingest_enabled),
                set(history_inverter_ids if history_inverter_ids is not None else active_ids or ()),
                datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                set(box_inverter_ids or ()),
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("could not record the cloud copy state for the history upload")

    # Gate the cloud sender on the per-entry flag. The harvest engine, local-store
    # writes, and rollup timer all run regardless — only cloud upload is skipped.
    # The command poller and the other cloud loops are gated by the caller
    # (`true_island` in async_setup_entry).
    sender_task = None
    if cloud_ingest_enabled:
        sender_task = hass.async_create_background_task(
            run_sender_loop(
                hass=hass,
                store=store,
                api_client=api_client,
                api_key=api_key,
                cadence=cadence,
                lifecycle=lifecycle,
                discharge_positive_ids=discharge_positive_ids,
                control=control,
                box_inverter_ids=set(box_inverter_ids or ()) | history_box_ids,
            ),
            name="svitgrid_reading_sender",
        )

    async def _rollup_tick(_now=None):
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        try:
            # One-time (per timezone) re-key of pre-existing UTC-bucketed daily
            # rows. Cheap no-op once the meta marker matches.
            await store.rebuild_daily_local(hass.config.time_zone, now_iso)
            # readings_daily is keyed by the HOUSEHOLD-LOCAL day, so the seal
            # boundary follows the user's wall clock, not UTC midnight.
            await store.rollup(now_iso, hass.config.time_zone)
            await store.prune(now_iso, RAW_RETENTION_S, HOURLY_RETENTION_S)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("rollup/prune failed")

    cancel_rollup = async_track_time_interval(
        hass, _rollup_tick, timedelta(seconds=ROLLUP_INTERVAL_S)
    )

    return store, cadence, sender_task, cancel_rollup, lifecycle


def _validate_entity_map(value: dict) -> dict:
    missing = REQUIRED_FIELDS - set(value.keys())
    if missing:
        raise vol.Invalid(f"entity_map missing required fields: {sorted(missing)}")
    return value


async def apply_cloud_endpoint_change(
    hass: HomeAssistant,
    entry: ConfigEntry,
    new_api_base: str,
) -> bool:
    """Pre-flight probe + apply a `set_cloud_endpoint` command's URL.

    Phase 1: probe the new endpoint with our api_key (GET /api/v3/me).
    If the probe returns non-200, log a distinctive ERROR and return False
    without mutating anything — prevents silent dead-in-water state when the
    new env doesn't have our api_key/trustedDevices synced.

    Phase 2 (probe OK): update ConfigEntry data in-place and schedule a
    reload on the event loop. Returns True.

    Why reload is scheduled, not awaited: the caller is the command-poller
    task spawned by `async_setup_entry`. Awaiting `async_reload` from inside
    it would deadlock — the reload's unload step blocks waiting for the poller
    task to finish, which is the very task awaiting the reload. Scheduling via
    `async_create_task` lets the current poll iteration return cleanly, then
    the reload runs and the new api_base takes effect.

    No-op (returns True) when the new URL equals the current one — a
    redundant migration command (e.g. a re-fired Cloud Function on a
    same-state flag flip) must not bounce a healthy integration.

    URL VALIDATION and the AUTH PROBE IS THE CALLER'S RESPONSIBILITY for
    command_poller Arm 1c (which calls probe_endpoint_auth before this helper).
    This helper also probes internally so it remains correct when called from
    other paths."""
    current = entry.data.get("api_base")
    if current == new_api_base:
        _LOGGER.info(
            "set_cloud_endpoint: already on %s, skipping reload",
            new_api_base,
        )
        return True

    # Pre-flight auth probe — mirrors firmware D5's ce_apply_url semantics.
    session = aiohttp_client.async_get_clientsession(hass)
    api_key = entry.data.get("api_key", "")
    probe_ok = await probe_endpoint_auth(session, api_key=api_key, new_api_base=new_api_base)
    if not probe_ok:
        _LOGGER.error(
            "set_cloud_endpoint probe failed — new endpoint %s did not accept "
            "our api_key (HTTP non-200). Migration aborted; integration stays "
            "on %s. Ensure the target environment has the api_key registered "
            "and households/{id}/trustedDevices synced before retrying.",
            new_api_base,
            current,
        )
        return False

    new_data = {**entry.data, "api_base": new_api_base}
    hass.config_entries.async_update_entry(entry, data=new_data)
    _LOGGER.info(
        "set_cloud_endpoint: api_base %s -> %s, reloading entry",
        current,
        new_api_base,
    )
    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update listener: reload the entry so a new entity_map takes effect.

    A cadence-only change (flagged by the cadence PUT handler) is applied to the
    in-memory holder directly and needs no reload — reloading would re-run setup
    unnecessarily. The flag is consumed (popped) so any later non-cadence update
    still reloads.

    `_skip_reload_once` is set by callers (harvest_config_apply) that perform
    their OWN explicit reload after async_update_entry — without it, this
    listener would ALSO reload, producing two concurrent setups (e.g. two
    direct-harvest loops fighting over a single-connection logger).

    `update_entry_skipping_listener_reload` does the same per entry, for the
    cloud-ingest and island commands (ivanursul/svitgrid#751). It is checked
    first so it never consumes another caller's flag."""
    if consume_listener_reload_skip(hass, entry):
        return
    data = hass.data.get(DOMAIN, {})
    cadence_only = data.pop("_cadence_only_update", False)
    skip_once = data.pop("_skip_reload_once", False)
    if cadence_only or skip_once:
        return
    await hass.config_entries.async_reload(entry.entry_id)


def _inverters_from_entry(entry: ConfigEntry) -> list[dict]:
    """Return the per-inverter config list. v2+ entries store `inverters`;
    options may override a single inverter's entity_map (legacy edit flow).
    Always returns a list of dicts with keys: inverter_id, entity_map,
    command_recipes, command_config, brand, model, phases, has_battery,
    pv_strings, preset_id."""
    invs = entry.data.get("inverters")
    if invs:
        result = [dict(i) for i in invs]
        # Legacy options.entity_map applied to the FIRST inverter only (the
        # pre-multi edit flow wrote a flat entity_map). New per-inverter edits
        # write entry.data directly (Task 9), so this is back-compat only.
        opt_map = entry.options.get("entity_map")
        if opt_map is not None and result:
            result[0]["entity_map"] = dict(opt_map)
        return result
    return []


def _snake_case_stored_harvest_configs(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Rewrite any camelCase `harvest_config` stored on the entry.

    Add-on 0.22.x stored the `harvestConfig` from `/finalize` and `add_inverter`
    verbatim, so those entries carry `modelId` where every reader expects
    `model_id`: the spec never loads and the inverter is polled by nothing
    (issue #5). Rewriting at setup lets those installs recover on the next
    restart without pairing again.

    This writes `entry.data`, not only the list setup builds, because settings
    sync and the `set_harvest_config` arm read `entry.data` directly. Call it
    before the update listener is registered, so the write does not reload.
    """
    stored = entry.data.get("inverters") or []
    rewritten = []
    changed = False
    for inv in stored:
        harvest_config = inv.get("harvest_config")
        if harvest_config:
            snake = harvest_config_from_api(harvest_config)
            if snake != harvest_config:
                inv = {**inv, "harvest_config": snake}
                changed = True
        rewritten.append(inv)
    if not changed:
        return
    hass.config_entries.async_update_entry(entry, data={**entry.data, "inverters": rewritten})
    _LOGGER.info(
        "Rewrote camelCase harvest_config keys to snake_case on entry %s",
        entry.entry_id,
    )


def _migrate_v1_to_v2(data: dict) -> dict:
    """Wrap legacy scalar fields into a single-element inverters list."""
    new = {
        k: data[k]
        for k in (
            "api_base",
            "api_key",
            "edge_device_id",
            "household_id",
            "signing_key_id",
            "private_key_pem",
            "public_key_hex",
            "trusted_keys",
        )
        if k in data
    }
    new["inverters"] = [
        {
            "inverter_id": data.get("hardware_id"),
            "entity_map": data.get("entity_map") or {},
            "command_recipes": data.get("commands") or [],
            "command_config": {"hub_name": "solarman", "slave_id": 1, "battery_voltage": 52.8},
            "brand": data.get("brand"),
            "model": data.get("model"),
            "phases": data.get("phases"),
            "has_battery": data.get("has_battery"),
            "pv_strings": data.get("pv_strings"),
            "preset_id": data.get("preset_id"),
        }
    ]
    return new


def _initial_cadence_seconds(entry_data: dict, local_only: bool = False) -> int:
    """Clamp the persisted harvest interval into the harvest clamp bounds.

    With no stored rate, a fully local island starts in Live: it reads every
    5 s (Live's checkSec), free, because nothing leaves the house. A cloud
    entry starts at the 5-minute default until the server sends its cadence.
    """
    from .const import CADENCE_DEFAULT_INTERVAL_S
    from .readings_publisher import _INTERVAL_CEILING_S, _INTERVAL_FLOOR_S

    default = _INTERVAL_FLOOR_S if local_only else CADENCE_DEFAULT_INTERVAL_S
    raw = entry_data.get("harvest_interval_seconds", default)
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    return max(_INTERVAL_FLOOR_S, min(_INTERVAL_CEILING_S, v))


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 (scalar single-inverter) entries to v2 (inverters list)."""
    if entry.version >= 2:
        return True
    new_data = _migrate_v1_to_v2(dict(entry.data))
    hass.config_entries.async_update_entry(entry, data=new_data, version=2)
    _LOGGER.info(
        "Migrated Svitgrid entry %s to v2 (%d inverter(s))",
        entry.entry_id,
        len(new_data["inverters"]),
    )
    return True


CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required("api_base"): cv.url,
                vol.Required("device_id"): cv.string,
                vol.Required("signing_key_id"): cv.string,
                vol.Required("entity_map"): vol.All(
                    {cv.string: cv.entity_id}, _validate_entity_map
                ),
                vol.Optional("readings_interval_seconds", default=READINGS_INTERVAL_S): vol.All(
                    vol.Coerce(int), vol.Range(min=5, max=300)
                ),
                vol.Optional(
                    "command_poll_interval_seconds", default=COMMAND_POLL_INTERVAL_S
                ): vol.All(vol.Coerce(int), vol.Range(min=2, max=60)),
                vol.Optional("executor"): vol.Schema(
                    {
                        vol.Optional("type", default="read_only"): vol.In(["read_only", "smg_ii"]),
                        vol.Optional("modbus_hub"): cv.string,
                        vol.Optional("modbus_slave", default=1): vol.All(
                            vol.Coerce(int), vol.Range(min=1, max=247)
                        ),
                        vol.Optional("battery_nominal_voltage", default=48.0): vol.All(
                            vol.Coerce(float), vol.Range(min=12.0, max=600.0)
                        ),
                    }
                ),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Svitgrid integration from YAML config."""
    # Registered BEFORE the YAML short-circuit below, and outside
    # async_setup_entry, because the caller this view exists for has not paired
    # yet: the Svitgrid app sweeps the LAN during onboarding and needs to know
    # the add-on is here, what version it is, and — while the owner is looking
    # at the pairing screen — the code, so they do not have to retype it.
    # register_views() runs per entry and would answer nobody until after the
    # pairing it is meant to help.
    # NOT sufficient on its own — see ensure_hello_view. A domain with no
    # config entry is never set up, so this never runs on the install the view
    # is for; the config flow registers it as well.
    ensure_hello_view(hass)
    await async_ensure_telegram_views(hass)
    # The integration's own hourly log, for upload_logs (one per install).
    await async_ensure_file_log(hass)
    save_memory_at_stop(hass)

    conf = config.get(DOMAIN)
    if not conf:
        return True  # no svitgrid: block — nothing to do

    api_base = conf["api_base"]
    device_id = conf["device_id"]
    signing_key_id = conf["signing_key_id"]
    entity_map = conf["entity_map"]
    # readings_interval_seconds is now governed by the shared Cadence holder
    # (sender-driven) rather than a static config value.
    command_interval = conf["command_poll_interval_seconds"]

    session = aiohttp_client.async_get_clientsession(hass)
    api_client = SvitgridApiClient(session, api_base=api_base)
    # manifest.json is read in the executor: a file read on the event loop makes
    # Home Assistant log a blocking-call warning with a stack trace (#1210).
    # The same call warms the cache push_readings_batch reads haVersion from.
    integration_version = await async_integration_version(hass)
    keystore = SvitgridKeystore(hass)

    state = await keystore.load()
    if state is None:
        try:
            state = await run_first_time(
                api_client=api_client,
                keystore=keystore,
                device_id=device_id,
                signing_key_id=signing_key_id,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Svitgrid bootstrap failed. Integration will not start. "
                "Check device_id and that the mobile app opened a bootstrap window."
            )
            return False

    # In-memory cache populated from the keystore (which is written by
    # bootstrap + updated live via add_trusted_key / revoke_trusted_key
    # commands handled in command_poller.process_command).
    trusted_public_keys_hex: dict[str, str] = dict(state.trusted_public_keys_hex)

    # Build executor from YAML config (or None for read_only / missing block)
    executor_config = conf.get("executor") or {}
    executor = create_executor(executor_config, hass)

    # Inverter ID — B1 uses device_id as a placeholder. B2's config flow
    # resolves the real inverter ID from the bootstrap response.
    inverter_id = device_id

    # YAML path has no ActivityTracker; pass None as the activity mirror.
    # active_ids contains the single inverter_id used by the YAML config.
    store, cadence, sender_task, cancel_rollup, lifecycle = await _start_local_store(
        hass, api_client, state.api_key, None, active_ids={inverter_id}, device_id=device_id
    )
    await register_panel(hass)

    readings_task = None
    poller_task = None

    if lifecycle.state != DEPROVISIONED:

        async def _never() -> bool:
            return False

        # No MQTT connection here, so no command comes that way. The poll's
        # commands still start at most once (svitgrid P-159).
        direct_commands = DirectCommands(
            ledger=_command_ledger(hass, device_id),
            api_client=api_client,
            api_key=state.api_key,
            allowed=_never,
        )
        readings_task = hass.async_create_background_task(
            run_readings_loop(
                hass=hass,
                store=store,
                cadence=cadence,
                inverter_id=inverter_id,
                entity_map=entity_map,
                lifecycle=lifecycle,
            ),
            name="svitgrid_readings_publisher",
        )

        poller_task = hass.async_create_background_task(
            run_command_loop(
                hass=hass,
                api_client=api_client,
                keystore=keystore,
                trusted_public_keys_hex=trusted_public_keys_hex,
                executor_version="0.2.0",
                integration_version=integration_version,
                executors_by_inverter=({inverter_id: executor} if executor else {}),
                interval_s=command_interval,
                lifecycle=lifecycle,
                store=store,
                direct=direct_commands,
            ),
            name="svitgrid_command_poller",
        )
    else:
        _LOGGER.warning(
            "Svitgrid device is %s (reason=%s); readings/command loops not started.",
            lifecycle.state,
            lifecycle.reason,
        )

    async def _on_stop(_event: Event) -> None:
        if cancel_rollup:
            cancel_rollup()
        for task in (readings_task, poller_task, sender_task):
            if task:
                task.cancel()
        await asyncio.gather(
            *[t for t in (readings_task, poller_task, sender_task) if t],
            return_exceptions=True,
        )

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].update(
        {
            "session": session,
            "api_client": api_client,
            "keystore": keystore,
            "executor": executor,
            "trusted_public_keys_hex": trusted_public_keys_hex,
            "readings_task": readings_task,
            "poller_task": poller_task,
            "store": store,
            "sender_task": sender_task,
            "cancel_rollup": cancel_rollup,
            "lifecycle": lifecycle,
        }
    )
    _LOGGER.info("Svitgrid integration started (device_id=%s)", device_id)
    return True


def _command_ledger(hass: HomeAssistant, entry_id: str) -> CommandLedger:
    """The list of started commands of one entry. It outlives a reload, so
    that an old setup and a new one never write its file at once."""
    ledgers = hass.data.setdefault(DOMAIN, {}).setdefault("command_ledgers", {})
    if entry_id not in ledgers:
        ledgers[entry_id] = CommandLedger(
            LedgerFile(_command_ledger_path(hass, entry_id)), hass.async_add_executor_job
        )
    return ledgers[entry_id]


def _command_ledger_path(hass: HomeAssistant, entry_id: str) -> str:
    return hass.config.path(READINGS_DB_SUBDIR, f"started_commands_{entry_id}.json")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the Svitgrid integration from a config entry.

    Iterates the per-inverter list from `_inverters_from_entry`, spawning one
    readings loop and (when recipes are present) one YamlDispatcher per inverter.
    A single command poller and MQTT wake loop are shared across all inverters.
    """
    _snake_case_stored_harvest_configs(hass, entry)
    data = entry.data
    session = aiohttp_client.async_get_clientsession(hass)
    # manifest.json is read in the executor: a file read on the event loop makes
    # Home Assistant log a blocking-call warning with a stack trace (#1210).
    # The same call warms the cache push_readings_batch reads haVersion from.
    integration_version = await async_integration_version(hass)
    # A local-only entry was paired over the LAN by a guest with no cloud
    # account: it has no api_key, api_base, edge_device_id or household_id.
    # It gets no keyed API client, so no loop below can call the cloud and
    # log a 401 every few seconds.
    local_only = bool(data.get(CONF_LOCAL_ONLY))
    # One client for the public, read-only endpoints (presets and register
    # specs), which need no API key. Every entry may read them, local-only and
    # true island included: they are how a map fixed in the cloud reaches an
    # install. The keyed cloud loops are gated on `true_island` further down.
    public_client = SvitgridApiClient(session, api_base=data.get("api_base") or DEFAULT_API_BASE)
    api_client = None if local_only else public_client
    api_key = data.get("api_key") or ""
    activity = ActivityTracker()
    # Surface a still-unapproved signing key on the Diagnostics sensor. Absent
    # (older entry, or an API that predates the field) means approved — see the
    # fail-OPEN note in config_flow. command_poller clears this by itself when
    # the `add_trusted_key` carrying our own key arrives on approval.
    activity.set_signing_key_approved(data.get("trusted_key_status", "approved") != "pending")
    inverters = _inverters_from_entry(entry)
    await stick_issues.async_update(hass, entry, inverters)
    # Seed the keystore blob from entry data.
    # Purpose 1 (keystore-population fix, SP2): if entry.data["island_key"] is
    #   set (island pairing), write it into the keystore blob.  At config-flow
    #   finalize time the keystore blob didn't exist yet (fresh install), so the
    #   async_set_island_key call there was a no-op.  This is the authoritative
    #   write that closes the gap: after async_setup_entry completes,
    #   keystore.async_get_island_key() reliably returns the generated key.
    # Purpose 2 (island auth, SP1): http_views.py reads
    #   hass.data[DOMAIN]["keystore"] to validate X-Island-Key.  Storing the
    #   keystore instance here makes that lookup work for config-entry paths
    #   (the YAML path stores it too, but the entry path historically did not).
    # ORDER: keystore.save() must run BEFORE any call to async_set_island_key so
    #   the blob exists.  save() accepts island_key=None (non-island), in which
    #   case it preserves whatever island_key was already stored in the blob.
    keystore = SvitgridKeystore(hass)
    _trusted_keys_raw = data.get("trusted_keys") or []
    _trusted_key_ids = [tk["keyId"] for tk in _trusted_keys_raw]
    _trusted_public_keys_hex = {
        tk["keyId"]: tk["publicKeyHex"] for tk in _trusted_keys_raw if "publicKeyHex" in tk
    }
    # entry.data["trusted_keys"] is a PAIRING-TIME SNAPSHOT and is never updated
    # afterwards; keys approved later arrive as `add_trusted_key` and land only
    # in the keystore. Writing the snapshot over a populated keystore therefore
    # threw those away on every reload — island toggle, cloud-ingest toggle,
    # add-on update, HA restart — and the household lost inverter control with
    # no error anywhere but the add-on log. The keystore wins whenever it holds
    # anything; the snapshot only seeds a keystore that has none (fresh install,
    # or a blob written before this field existed).
    #
    # A NEW pairing is the exception (svitgrid D-2336). Adding the integration
    # in the Home Assistant admin UI is the add-on's reset at the board: the
    # store takes that pairing's keys, plus the phones paired over the LAN,
    # and drops the keys of an earlier pairing. Nothing else adds a key
    # unsigned, so without this a store re-paired into another household
    # would keep its previous owner's keys and refuse the new owner's.
    _existing = await keystore.load()
    if _existing is not None and _existing.is_new_pairing(entry.entry_id):
        _trusted_public_keys_hex = {
            **_trusted_public_keys_hex,
            **_existing.lan_paired_trusted_keys(),
        }
        _trusted_key_ids = sorted(_trusted_public_keys_hex)
    elif _existing is not None and _existing.trusted_public_keys_hex:
        _trusted_public_keys_hex = dict(_existing.trusted_public_keys_hex)
        _trusted_key_ids = sorted(_trusted_public_keys_hex)
    _identity = {
        "api_key": api_key,
        "public_key_hex": data.get("public_key_hex") or "",
        "private_key_pem": data.get("private_key_pem") or "",
        "signing_key_id": data.get("signing_key_id") or "",
    }
    if local_only and _existing is not None and _existing.api_key:
        # One install, one owner: pair-local refuses while any entry exists,
        # so this should not happen. Should it, the cloud identity stays:
        # replacing its api_key and keypair would cut the cloud entry off.
        _LOGGER.warning(
            "Local-only entry %s found a cloud identity in the keystore; keeping it",
            entry.entry_id,
        )
        _identity = {
            "api_key": _existing.api_key,
            "public_key_hex": _existing.public_key_hex,
            "private_key_pem": _existing.private_key_pem,
            "signing_key_id": _existing.signing_key_id,
        }
    await keystore.save(
        **_identity,
        trusted_key_ids=_trusted_key_ids,
        trusted_public_keys_hex=_trusted_public_keys_hex,
    )
    # Records this pairing and sets trust-on-first-use from the store: open
    # only while it holds no key.
    await keystore.async_note_entry_pairing(
        entry.entry_id,
        [e.entry_id for e in hass.config_entries.async_entries(DOMAIN)],
    )
    # The pairing-time island key becomes a named roster entry, not the legacy
    # scalar the roster cannot identify (ivanursul/svitgrid#751). This also
    # migrates an install that paired before the fix, whose scalar holds this
    # same key. The key then leaves entry.data: setup runs on every reload, and
    # re-adopting it each time would undo a revoke at the next restart. Runs
    # before the update listener is registered, so the write does not reload.
    #
    # The key leaves, so the roster id holding it is recorded instead: it is
    # what async_remove_entry revokes (issue #6).
    _adopted_id = None
    _pairing_island_key = data.get("island_key")
    if _pairing_island_key:
        _created_at = getattr(entry, "created_at", None)
        _adopted_id = await keystore.async_adopt_pairing_island_key(
            _pairing_island_key,
            paired_at=(
                _created_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
                if isinstance(_created_at, datetime)
                else None
            ),
        )
        _new_data = {k: v for k, v in entry.data.items() if k != "island_key"}
        if _adopted_id is not None:
            _new_data[ENTRY_ISLAND_DEVICE_IDS] = sorted(
                {*(entry.data.get(ENTRY_ISLAND_DEVICE_IDS) or []), _adopted_id}
            )
        hass.config_entries.async_update_entry(entry, data=_new_data)
        data = entry.data
    # The phone of a cloud claim the owner approved: same once-only adoption.
    # It is the keystore's to hold, because the keystore wins over the entry's
    # trusted-keys snapshot.
    _phone_key = data.get(PAIRING_PHONE_KEY)
    if _phone_key:
        await keystore.async_trust_key(_phone_key["keyId"], _phone_key["publicKeyHex"])
        if _adopted_id is not None:
            await keystore.async_link_signing_key(_phone_key["keyId"], _adopted_id)
        _new_data = {k: v for k, v in entry.data.items() if k != PAIRING_PHONE_KEY}
        _new_data[ENTRY_TRUSTED_KEY_IDS] = sorted(
            {*(entry.data.get(ENTRY_TRUSTED_KEY_IDS) or []), _phone_key["keyId"]}
        )
        hass.config_entries.async_update_entry(entry, data=_new_data)
        data = entry.data
    # What a LAN pairing granted: same once-only adoption as the island key
    # above, for the same reason.
    if data.get(LOCAL_PAIRING_GRANT):
        await _adopt_local_pairing_grant(hass, entry, keystore)
        data = entry.data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["keystore"] = keystore
    # The key store rides each ingest batch as the board's `trustedKeyCount`
    # and `trustedKeyIdPrefixes` (svitgrid D-2339), so the app sees which
    # phones this Home Assistant trusts as it sees a board's.
    if api_client is not None:
        _ks_now = await keystore.load()
        api_client.key_store_report = key_store_report(
            dict(_ks_now.trusted_public_keys_hex) if _ks_now is not None else {}
        )

        def _report_key_store(keys: dict[str, str]) -> None:
            api_client.key_store_report = key_store_report(keys)

        entry.async_on_unload(keystore.subscribe_trust(_report_key_store))

    # True island: island mode on and the cloud copy off. The cloud then takes
    # no part in day-to-day operation (owner, 2026-10-15): no command poller,
    # no MQTT wake, no settings upload, no reading upload, no version report.
    # The app reaches this install over the LAN (island_lan.py).
    true_island = is_true_island(
        data,
        options=entry.options,
        has_island_key=bool(await keystore.async_get_island_keys()),
    )
    if (
        not true_island
        and not local_only
        and not data.get("cloud_ingest_enabled", entry.options.get("cloud_ingest_enabled", True))
    ):
        _LOGGER.warning(
            "Cloud copy is off for entry %s, but no phone holds an island key, so "
            "nothing could reach it over the LAN. The cloud command channel stays on",
            entry.entry_id,
        )

    if not inverters:
        _LOGGER.warning(
            "Config entry %s has no inverters configured; nothing to publish.",
            entry.entry_id,
        )

    readings_tasks: dict[str, asyncio.Task] = {}
    executors_by_inverter: dict[str, YamlDispatcher] = {}
    store = None
    event_store = None
    operations_journal = None
    sender_task = None
    cancel_rollup = None
    sticks: pi30_leaving.StickHub | None = None
    lifecycle = None
    # Task 3: shared MqttControlState, constructed in the `if inverters:` block
    # below and passed to BOTH the sender (_start_local_store -> drain_once)
    # and the MQTT wake client further down, so the wake client's
    # `devices/{deviceId}/config` updates are visible to the drain loop.
    # Hoisted (like lifecycle/store) so it is accessible outside that block.
    control: MqttControlState | None = None
    # Hoisted so it is accessible outside the `if inverters:` block (used when
    # spawning the island event scheduler in the `if loops_active:` block below).
    cloud_ingest_enabled = entry.data.get(
        "cloud_ingest_enabled",
        entry.options.get("cloud_ingest_enabled", True),
    )
    if local_only:
        # Nothing to upload to: there is no cloud account behind this entry.
        cloud_ingest_enabled = False

    # Edge boxes adopted over the LAN (edge island mode). An install that never
    # adopted one sets up exactly as before: no queue, no edge executors.
    _ks_state = await keystore.load()
    edge_boxes = list(_ks_state.edge_boxes.values()) if _ks_state is not None else []
    edge_inverter_ids = {i for box in edge_boxes for i in box.inverter_ids}
    # An edge move's station (svitgrid#1223) has no inverters of its own: its
    # boxes read them. It still needs the store, the lifecycle and the views,
    # or /edge/adopt is never registered and the box's readings have nowhere
    # to go.
    edge_station = bool(entry.data.get("edge_move")) or bool(edge_boxes)

    if inverters or edge_station:
        # The boxes' inverters are active too: a prune that did not know them
        # would delete their readings.
        active_ids = {inv["inverter_id"] for inv in inverters} | edge_inverter_ids
        # Inverters whose battery power we normalize to Svitgrid's charge-positive
        # convention at capture (HA Solarman) — the sender re-inverts these before
        # upload so the server's existing negation is unchanged. See battery_sign.py.
        discharge_positive_ids = {
            inv["inverter_id"]
            for inv in inverters
            if preset_is_discharge_positive(inv.get("preset_id"))
        }
        # Task 3: one MqttControlState per entry, shared by reference between
        # the sender (drain_once, via _start_local_store below) and the MQTT
        # wake client (further down, once loops_active) so a
        # `devices/{deviceId}/config` push is immediately visible to the
        # drain loop's MQTT-primary decision.
        control = MqttControlState()
        store, cadence, sender_task, cancel_rollup, lifecycle = await _start_local_store(
            hass,
            api_client,
            api_key,
            activity,
            active_ids=active_ids,
            cloud_ingest_enabled=cloud_ingest_enabled,
            discharge_positive_ids=discharge_positive_ids,
            control=control,
            # A local-only entry has no edge device. Its own id still scopes
            # the lifecycle rows, so a `deprovisioned` left by an earlier
            # cloud pairing on this install cannot stop it.
            device_id=entry.data.get("edge_device_id")
            or (f"local:{entry.entry_id}" if local_only else None),
            # A box's inverters are its own device's, not this add-on's: the
            # history import refuses this key for them.
            history_inverter_ids={inv["inverter_id"] for inv in inverters} - edge_inverter_ids,
            box_inverter_ids=edge_inverter_ids,
        )

        def _on_deprovision() -> None:
            # A deprovisioned device's island keys go with it (issue #6): the
            # household no longer owns this add-on, so the phones it paired must
            # stop authenticating LAN requests too.
            hass.async_create_task(
                _revoke_entry_island_keys(hass, entry), "svitgrid_revoke_island_keys"
            )
            if sticks is not None:
                hass.async_create_task(sticks.station_deleted(), "svitgrid_let_sticks_go")

        lifecycle.on_deprovision = _on_deprovision
        cadence.interval_s = _initial_cadence_seconds(dict(entry.data), local_only=local_only)
        hass.data.setdefault(DOMAIN, {})
        hass.data[DOMAIN]["cadence"] = cadence
        hass.data[DOMAIN]["cadence_entry_id"] = entry.entry_id
        await register_panel(hass)

        # Island event store — always constructed so Task 2's SvitgridEventsView
        # (which reads hass.data[DOMAIN]["event_store"]) is always populated.
        # Shares the same DB directory as the readings store; the directory was
        # already created by _start_local_store above.
        _db_dir = hass.config.path(READINGS_DB_SUBDIR)
        event_store = IslandEventStore(os.path.join(_db_dir, "island_events.db"), hass=hass)
        hass.data.setdefault(DOMAIN, {})
        hass.data[DOMAIN]["event_store"] = event_store
        # What Svitgrid told the station to do, for GET /api/svitgrid/operations
        # on an island (svitgrid D-2128). Only island paths write to it: LAN
        # commands, the island scheduler and the edge queue.
        operations_journal = OperationsJournal(os.path.join(_db_dir, "operations.db"), hass=hass)
        hass.data[DOMAIN]["operations_journal"] = operations_journal
        # The packs a phone reads and posts over the LAN on a true island
        # (island_lan.SvitgridIslandBmsReportView, svitgrid#1329). Beside the
        # boxes' reports in bms_packs.db, in a table of its own.
        hass.data[DOMAIN]["bms_report_store"] = BmsPackStore(
            os.path.join(_db_dir, "bms_packs.db"), hass=hass
        )

    # Only deprovisioned (terminal) skips all loops. Paused devices still start
    # loops so the command poller can detect an operator re-enable. The
    # panel/views/sensors are always set up so the user can see lifecycle status.
    loops_active = lifecycle is not None and lifecycle.state != DEPROVISIONED

    # Refresh entity_map from preset before starting the publisher so the
    # publisher always uses the most up-to-date field mappings. Skip when
    # deprovisioned (no loops will start anyway). Fail-open: never blocks setup.
    # The presets endpoint is public and needs no key, so a local-only entry
    # and a true island read it too; the bundled preset is what they paired on.
    if loops_active:

        async def _fetch_preset(pid):
            return await public_client.get_preset(pid)

        try:
            _inv_list = list(entry.data.get("inverters") or [])
            new_inverters, changed = await refresh_entry_inverters(
                _inv_list, _fetch_preset, _LOGGER.info
            )
            if changed:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "inverters": new_inverters}
                )
                # Re-read inverters from the now-updated entry so the publisher
                # uses the refreshed entity_map.
                inverters = _inverters_from_entry(entry)
        except Exception:  # never block setup — fail-open
            _LOGGER.exception("entity_map preset refresh failed")

    eybond_inverters: list[dict] = []
    # A true island neither polls nor uploads, so it hears of its removal from the
    # cloud in the answer to its report or to the fetch of the outage schedule.
    # The phone reads the Wi-Fi sticks from then on, so they are let go. The rest
    # of the island needs no cloud and goes on: the other inverters, the calendar,
    # the phones' keys and the history (svitgrid D-3743).
    has_stick = any(is_eybond_harvest(inv.get("harvest_config")) for inv in inverters)
    reports = loops_active and true_island and not local_only and bool(api_key)
    sticks_closed = reports and has_stick and await store.key_revoked()
    if sticks_closed:
        activity.set_lifecycle(DEPROVISIONED, "the cloud key was revoked")
        _LOGGER.warning(
            "The station or its Home Assistant integration was removed in the Svitgrid app. "
            "The inverters on a Wi-Fi stick are not read here any more. Pair again to read them"
        )

    async def _key_revoked() -> None:
        nonlocal sticks_closed
        # Raises when it cannot be saved: the loop that called tries again.
        await store.note_key_revoked()
        if sticks_closed:
            return  # both loops can hear of it
        sticks_closed = True

        async def _reload_without_sticks() -> None:
            await hass.config_entries.async_reload(entry.entry_id)
            await stick_port.async_pass_on(hass, entry)

        # A task of its own: the reload ends the loop that calls this.
        hass.async_create_task(_reload_without_sticks(), "svitgrid_let_sticks_go")

    on_revoked = _key_revoked if has_stick else None
    # "Read now" per inverter that is read here (button, panel, app poll_now).
    read_now_triggers: dict[str, ReadNowTrigger] = {}
    # Last successful settings read per inverter, filled by the settings-sync
    # loop and served over the LAN by SvitgridSettingsView.
    settings_snapshots: dict[str, dict] = {}
    settings_reports = SettingsReports()
    command_task = None
    mqtt_wake_task = None
    direct_commands: DirectCommands | None = None
    ocpp_host = None
    tuya_host = None
    matter_host = None
    scheduler_task = None
    settings_sync_task = None
    charge_cap_task = None
    # The model of each inverter the integration harvests itself, which the
    # island scheduler holds a battery charge current cap's target to.
    harvest_models: dict[str, str | None] = {}
    island_report_task = None
    outage_schedule_task = None
    history_upload_task = None

    if loops_active:
        spec_store = RegisterSpecStore(hass)
        # The battery charge current cap's held priors and revert deadlines,
        # for every direct-harvest inverter (harvest/charge_cap_guard.py).
        from functools import partial

        db_dir = hass.config.path(READINGS_DB_SUBDIR)
        await hass.async_add_executor_job(partial(os.makedirs, db_dir, exist_ok=True))
        charge_cap_guard = ChargeCapGuard(os.path.join(db_dir, "charge_cap_guard.db"), hass=hass)
        try:
            # An inverter removed from the entry has nothing left to write its
            # prior back to (the phone's prior store forgets one the same way).
            await charge_cap_guard.forget_except({inv["inverter_id"] for inv in inverters})
        except Exception:  # never block setup — fail-open
            _LOGGER.exception("battery charge current guard cleanup failed")
        for inv in inverters:
            inverter_id = inv["inverter_id"]
            harvest_config = inv.get("harvest_config")
            if inverter_id in edge_inverter_ids:
                # Its box reads it and runs its commands (EdgeBoxExecutor
                # below); a second reader would collide with the box.
                continue
            if is_eybond_harvest(harvest_config):
                if sticks_closed:
                    continue
                # EyBond/SmartESS collectors share ONE listener: they dial us,
                # and a listener per inverter would collide on port 8899. They
                # are collected here and started together after the loop.
                eybond_inverters.append(
                    {"inverter_id": inverter_id, "harvest_config": harvest_config}
                )
                read_now_triggers[inverter_id] = StickReadNow()
            elif harvest_config:
                # Direct-Modbus harvest path (SP-B): poll the inverter itself
                # via the register spec instead of reading HA entities. Load the
                # spec once at setup (SP-D revisits periodic refresh) into a tiny
                # mutable holder the loop re-reads each tick. The cloud comes
                # first and every answer is saved; without the cloud the saved
                # copy or the bundled one runs the loop. Fail-open: no spec from
                # any source leaves spec=None and the loop idles.
                spec_holder = SimpleNamespace(spec=None)
                try:
                    spec_dict = await resolve_register_spec(
                        hass,
                        harvest_config["model_id"],
                        # Public, read-only, no key: every entry may fetch.
                        fetch=public_client.get_register_spec,
                        store=spec_store,
                    )
                    # build_spec parses AND validates, and surfaces any problem
                    # at ERROR + on the diagnostics sensor. A spec this add-on
                    # cannot execute is refused here rather than installed to
                    # raise on every tick behind the loop's catch-all.
                    spec_holder.spec = build_spec(
                        spec_dict,
                        model_id=harvest_config["model_id"],
                        activity=activity,
                    )
                except Exception:  # never block setup — fail-open
                    _LOGGER.exception(
                        "harvest spec load/parse failed for inverter %s; loop "
                        "will idle until a spec is available",
                        inverter_id,
                    )
                readings_tasks[inverter_id] = hass.async_create_background_task(
                    run_direct_harvest_loop(
                        hass=hass,
                        store=store,
                        cadence=cadence,
                        inverter_id=inverter_id,
                        cfg=harvest_config,
                        spec_holder=spec_holder,
                        lifecycle=lifecycle,
                        activity=activity,
                        read_now=read_now_triggers.setdefault(inverter_id, ReadNowTrigger()),
                        has_battery=inv.get("has_battery"),
                    ),
                    name=f"svitgrid_harvest_{inverter_id}",
                )
                # Direct-harvest inverters get the native WriteExecutor, which
                # turns signed control commands into register writes. It REUSES
                # the same spec_holder built above for the read loop, so writes
                # share the live spec (and any later refresh). This replaces the
                # YamlDispatcher relay path — an inverter has exactly one executor.
                harvest_models[inverter_id] = harvest_config.get("model_id")
                if harvest_config.get("model_id") in STICK_ONLY_MODELS:
                    executors_by_inverter[inverter_id] = LockedExecutor()
                    continue
                executors_by_inverter[inverter_id] = WriteExecutor(
                    hass=hass,
                    spec_holder=spec_holder,
                    cfg=harvest_config,
                    guard=charge_cap_guard,
                    inverter_id=inverter_id,
                    on_setting_written=(
                        None
                        if true_island
                        else functools.partial(settings_reports.note_write, inverter_id)
                    ),
                )
            else:
                entity_map = dict(inv.get("entity_map") or {})
                if not entity_map:
                    _LOGGER.warning(
                        "Inverter %s has an empty entity_map — it will not publish readings.",
                        inverter_id,
                    )
                readings_tasks[inverter_id] = hass.async_create_background_task(
                    run_readings_loop(
                        hass=hass,
                        store=store,
                        cadence=cadence,
                        inverter_id=inverter_id,
                        entity_map=entity_map,
                        activity=activity,
                        lifecycle=lifecycle,
                        discharge_positive=preset_is_discharge_positive(inv.get("preset_id")),
                    ),
                    name=f"svitgrid_readings_{inverter_id}",
                )
                # Relay (HA-entity) inverters use the recipe-driven YamlDispatcher.
                recipes = inv.get("command_recipes") or []
                if recipes:
                    executors_by_inverter[inverter_id] = YamlDispatcher(
                        hass=hass,
                        commands=recipes,
                        config=dict(inv.get("command_config") or {}),
                    )

    if loops_active and local_only and store is not None:
        # A local-only entry has no device key, so the way back from an edge
        # island runs on the history grant the app handed it over the LAN
        # (`island_lan.SvitgridIslandHistoryGrantView`, svitgrid D-2313). It
        # sends only the boxes' inverters; nothing else of this entry is in
        # the cloud.
        grant_device_id = f"local:{entry.entry_id}"
        try:
            grant_state = await store.history_state(grant_device_id)
        except Exception:  # noqa: BLE001 - never let the way back block setup
            _LOGGER.exception("could not read the history upload state")
            grant_state = None
        if (
            grant_state
            and grant_state.get("status") == "uploading"
            and isinstance(grant_state.get("grant"), str)
            and isinstance(grant_state.get("householdId"), str)
        ):
            uploader = HistoryUploader(
                store=store,
                api_client=public_client,
                api_key="",
                household_id=grant_state["householdId"],
                device_id=grant_device_id,
                inverter_ids=[],
                tz_name=hass.config.time_zone,
                grant=grant_state["grant"],
            )
            history_upload_task = hass.async_create_background_task(
                run_history_upload(uploader, should_stop=lambda: hass.is_stopping),
                name="svitgrid_history_upload",
            )

    if store is not None:
        # An earlier entry's way back that its removal left unfinished
        # (svitgrid D-2341) runs on that entry's own key, beside this one.
        await _start_removed_history_uploads(hass, store)

    if loops_active and api_client is not None and api_key:
        # The Tuya Wi-Fi sockets the API names this integration the
        # controller of (svitgrid D-4127). It serves none until the poll
        # config lists them, then keeps them in its store. A true island
        # keeps serving the stored sockets for the app over the LAN
        # (tuya_lan.py) and makes no cloud call: no readings, no key.
        # A local-only entry has no account, so no socket names it.
        try:
            tuya_host = await async_start_tuya_host(
                hass, entry.entry_id, api_client, api_key, cloud=not true_island
            )
        except Exception:  # noqa: BLE001 - Tuya never blocks setup
            _LOGGER.exception("Tuya host did not start")
            tuya_host = None
        # The Matter Wi-Fi sockets paired through this Home Assistant's own
        # Matter integration, under the same rules.
        try:
            matter_host = await async_start_matter_host(
                hass, entry.entry_id, api_client, api_key, cloud=not true_island
            )
        except Exception:  # noqa: BLE001 - Matter never blocks setup
            _LOGGER.exception("Matter host did not start")
            matter_host = None

    if loops_active and not true_island:
        # The cloud loops. A true island starts none of them: a local-only
        # entry has no API key to poll with, and a cloud-paired island with the
        # cloud copy off keeps the cloud out of day-to-day operation by the
        # owner's rule. Signed commands and calendar writes reach it over the
        # LAN (POST /api/svitgrid/commands, /events), and so do the poller's
        # own jobs: cloud copy, leaving island mode and key revocation
        # (island_lan.py). Turning the cloud copy back on reloads the entry,
        # and the reload starts these loops again.
        #
        # That reload is also the way back: the history Home Assistant held on
        # the island goes up in its own task, beside the live sender, until it
        # is done (svitgrid D-2103). A cloud station never has one to send.
        history_device_id = data.get("edge_device_id")
        if (
            store is not None
            and cloud_ingest_enabled
            and not local_only
            and api_key
            and history_device_id
            and data.get("household_id")
        ):
            try:
                history = await store.history_state(history_device_id)
            except Exception:  # noqa: BLE001 - never let the way back block setup
                _LOGGER.exception("could not read the history upload state")
                history = None
            if history and history.get("status") == "uploading":
                uploader = HistoryUploader(
                    store=store,
                    api_client=api_client,
                    api_key=api_key,
                    household_id=data["household_id"],
                    device_id=history_device_id,
                    # The boxes' inverters come from the state (D-2313).
                    inverter_ids=sorted(
                        {inv["inverter_id"] for inv in inverters} - edge_inverter_ids
                    ),
                    tz_name=hass.config.time_zone,
                )
                history_upload_task = hass.async_create_background_task(
                    run_history_upload(uploader, should_stop=lambda: hass.is_stopping),
                    name="svitgrid_history_upload",
                )
        if api_client is not None and api_key:

            async def _direct_allowed() -> bool:
                """Whether a command may come over MQTT now (svitgrid P-159).
                Asked again for each one: a phone can pair for an island, or
                the device can be stopped, without a reload."""
                return (
                    bool(cloud_ingest_enabled)
                    and not hass.is_stopping
                    and lifecycle.active
                    and not await keystore.async_get_island_keys()
                )

            direct_commands = DirectCommands(
                ledger=_command_ledger(hass, entry.entry_id),
                api_client=api_client,
                api_key=api_key,
                allowed=_direct_allowed,
            )
        # The OCPP central system for chargers on the LAN (svitgrid D-3732).
        # A cloud entry only: a true island runs no OCPP (owner, 2026-12-17).
        if api_client is not None and api_key:
            try:
                ocpp_host = await async_start_ocpp_host(
                    hass, entry.entry_id, direct_commands.route, api_key, integration_version
                )
            except Exception:  # noqa: BLE001 - OCPP never blocks setup
                _LOGGER.exception("OCPP host did not start")
                ocpp_host = None
        wake_event = asyncio.Event()
        command_task = hass.async_create_background_task(
            run_command_loop(
                hass=hass,
                api_client=api_client,
                # Pass the keystore built + saved above (also stored in
                # hass.data[DOMAIN]["keystore"] for X-Island-Key validation).
                # enable_island seeds the island key via keystore.async_set_island_key;
                # with keystore=None it hit the fail-closed guard and rejected every
                # enable_island command (reason=keystore_unavailable), so the
                # "convert existing HA household to island" switch never applied.
                # entry_data still carries the trust material for the signed-command
                # path; the keystore.load() branch reads the same fields it was saved from.
                keystore=keystore,
                entry_data=dict(data),
                wake_event=wake_event,
                activity=activity,
                executors_by_inverter=executors_by_inverter,
                lifecycle=lifecycle,
                store=store,
                entry=entry,
                integration_version=integration_version,
                # The poll response carries the server's cadence and mode too.
                control=control,
                ocpp_host=ocpp_host,
                tuya_host=tuya_host,
                matter_host=matter_host,
                lan_ip=lan_ip_source(hass) if ocpp_host is not None else None,
                direct=direct_commands,
            ),
            name="svitgrid_command_poller",
        )

        mqtt_wake_task = hass.async_create_background_task(
            run_mqtt_wake_loop(
                hass=hass,
                api_client=api_client,
                api_key=api_key,
                wake_event=wake_event,
                # SAME MqttControlState instance the sender reads (Task 3) —
                # constructed above in the `if inverters:` block. control is
                # None when there were no inverters (loops_active can only be
                # True here if `inverters` was non-empty, so control is always
                # set by this point; the None annotation covers that hoisted
                # default for type-checking only).
                control=control,
                direct=direct_commands,
            ),
            name="svitgrid_mqtt_wake",
        )

    if loops_active:
        # Settings-sync loop — every 5 min reads the settings of every
        # direct-harvest inverter with a settings read plan (Deye family,
        # LuxPower SNA, MUST and Solis hybrids over solarman_v5/modbus_tcp;
        # SMG II through the EyBond hub, which it finds in hass.data). Only
        # Deye and identified native EyBond reads can upload on change or heartbeat.
        # Relay/preset-only entries are a no-op tick (settings_sync_tick's
        # eligibility filter skips them) — spawned unconditionally so a later
        # set_read_source switch to native picks it up without a reload. Every
        # read is cached for the island settings view, so it runs on a true
        # island too; there it never uploads (cloud_upload=False) and never
        # reads the entry's api_key, which a local-only entry does not have.
        settings_sync_task = hass.async_create_background_task(
            run_settings_sync_loop(
                hass=hass,
                entry=entry,
                lifecycle=lifecycle,
                snapshots=settings_snapshots,
                reports=settings_reports,
                store=store,
                cloud_upload=not true_island,
            ),
            name="svitgrid_settings_sync",
        )

        # Battery charge current revert: writes a held prior back once its
        # deadline passes. Cloud mode too: the deadline is there for the
        # cloud's restore that never arrives. Only a direct-harvest inverter
        # (WriteExecutor) can hold a cap, so without one there is no loop.
        if any(isinstance(e, WriteExecutor) for e in executors_by_inverter.values()):
            charge_cap_task = hass.async_create_background_task(
                run_charge_cap_guard_loop(
                    hass=hass,
                    guard=charge_cap_guard,
                    executor_for=executors_by_inverter.get,
                ),
                name="svitgrid_charge_cap_guard",
            )

        # Island event scheduler — spawned ONLY in pure island mode (cloud-sync off).
        # With cloud_ingest_enabled=True the cloud engine handles calendar events;
        # running both would double-fire commands.
        if not cloud_ingest_enabled and store is not None and event_store is not None:
            # The maintenance settings the app sent, and the runs recorded on
            # them (svitgrid D-2163).
            maintenance_store = await battery_maintenance_store(hass)
            scheduler_task = hass.async_create_background_task(
                run_event_scheduler_loop(
                    hass=hass,
                    store=store,
                    event_store=event_store,
                    # executor_for is the dict's bound .get method — captures
                    # executors_by_inverter by reference so any updates made
                    # during setup are visible to the running loop.
                    executor_for=executors_by_inverter.get,
                    tz=hass.config.time_zone,
                    # The brand of an inverter on an adopted edge box, which
                    # decides the commands its events may send it.
                    inverter_for=lambda inverter_id: edge_inverter(edge_boxes, inverter_id),
                    # The settings the box posted, which a PI30 or MUST
                    # threshold rule reads the owner's voltages from.
                    settings_for=lambda inverter_id: _edge_settings(hass, inverter_id),
                    # The adopted boxes' BMS reports, which a bms_temperature
                    # rule reads the household's battery temperature from.
                    bms_states_for=lambda: _bms_states(hass, entry.entry_id),
                    model_for=harvest_models.get,
                    journal=operations_journal,
                    # A rule's start and stop notices go out through the
                    # island Telegram bot (svitgrid D-2151).
                    on_notice=lambda event, phase: _rule_notice(hass, entry, event, phase),
                    # The boxes' Zigbee devices, which a Zigbee rule condition
                    # reads (svitgrid D-2161).
                    zigbee_docs_for=lambda ids: _zigbee_condition_docs(hass, entry.entry_id, ids),
                    # A rule's socket actions set the Zigbee sockets of the
                    # adopted boxes (svitgrid D-2158).
                    sockets=rule_socket_switcher(hass),
                    # A battery_maintenance_charge event runs the cloud's due
                    # check on them, and records each run's date here.
                    maintenance_for=maintenance_store.settings,
                    record_maintenance_run=maintenance_store.async_record_run,
                    # The last settings read of an inverter Home Assistant
                    # harvests itself: an SRNE schedule action reads the
                    # unit's identity and schedule from it (svitgrid D-4094).
                    native_settings_for=lambda inverter_id: find_settings_snapshot(
                        hass, inverter_id
                    ),
                ),
                name="svitgrid_event_scheduler",
            )
            _LOGGER.info("Island event scheduler started (pure island mode)")

        # The island's one call to the cloud (svitgrid D-1719): an hourly
        # status per inverter, so the landing map and the fleet dashboard
        # count a station whose readings never leave this install. Only a
        # cloud-paired true island reports: a local-only entry has no key,
        # and with the cloud copy on the readings already count it.
        if reports and not sticks_closed:
            island_inverters = [
                (inv["inverter_id"], "ha")
                for inv in inverters
                if inv["inverter_id"] not in edge_inverter_ids
            ] + [(i, "edge") for box in edge_boxes for i in box.inverter_ids]
            island_report_task = hass.async_create_background_task(
                run_island_report_loop(
                    store=store,
                    api_client=api_client,
                    api_key=api_key,
                    inverters=lambda: list(island_inverters),
                    on_revoked=on_revoked,
                ),
                name="svitgrid_island_report",
            )
            # Those that a board has are not read through their stick here.
            hub_ids = [inv["inverter_id"] for inv in eybond_inverters]
            # The outage schedule, the one public dataset an island may take
            # from the cloud (svitgrid D-2153), for the Telegram warning before
            # a scheduled outage. Same gate as the report: a guest has no key.
            schedule = OutageSchedule(store)
            hass.data.setdefault(DOMAIN, {}).setdefault("outage_schedules", {})[
                household_key(entry)
            ] = schedule
            outage_schedule_task = hass.async_create_background_task(
                run_outage_schedule_loop(
                    holder=schedule,
                    api_client=api_client,
                    api_key=api_key,
                    on_revoked=on_revoked,
                    on_answer=functools.partial(async_note_answer, hass, entry, store, hub_ids)
                    if hub_ids
                    else None,
                ),
                name="svitgrid_outage_schedule",
            )
    elif lifecycle is not None:
        _LOGGER.warning(
            "Svitgrid device is %s (reason=%s); readings/command/wake loops not "
            "started for entry %s.",
            lifecycle.state,
            lifecycle.reason,
            entry.entry_id,
        )

    # Also for a station that the cloud has closed: it reads nothing, and an event
    # of before may still hold a setting (svitgrid D-3743).
    eybond_hub = eybond_tasks = None
    async with pi30_leaving.stick_port(hass):
        held_only = await pi30_leaving.holds_to_keep(
            hass,
            entry,
            eybond_inverters,
            edge_inverter_ids,
            closed=not loops_active or sticks_closed,
        )
        if eybond_inverters or held_only:
            # One hub, N sessions, routed by the serial each collector reports.
            # Fail-open: a hub that cannot start leaves every other inverter
            # running rather than aborting setup.
            try:
                eybond_hub, eybond_tasks = await start_eybond_hub(
                    hass=hass,
                    inverters=eybond_inverters,
                    store=store,
                    cadence=cadence,
                    lifecycle=lifecycle,
                    # So a platform this add-on cannot decode says so on the
                    # diagnostics sensor, instead of looking like a healthy
                    # inverter that never reports.
                    activity=activity,
                    held_only=held_only,
                    read_now=read_now_triggers,
                )
            except Exception:  # never block setup -- fail-open
                _LOGGER.exception(
                    "EyBond hub failed to start for %d inverter(s)",
                    len(eybond_inverters) + len(held_only),
                )
    pi30_executors: list[Pi30RuleExecutor] = []
    if eybond_tasks is not None:
        sticks = pi30_leaving.StickHub(hass, entry, eybond_hub, reads=bool(eybond_inverters))
        try:
            readings_tasks.update(eybond_tasks)
            pi30_leaving.note_places(hass, entry, eybond_inverters)
            # SMG II settings screen (Anenji/EASUN over an EyBond collector,
            # Task 5). One executor per inverter, added to the SAME dict
            # already handed to run_command_loop by reference above -- the
            # running loop sees these entries on its next dispatch without a
            # reload. Each executor resolves its OWN live session from the
            # hub per command rather than holding one, because a session can
            # reconnect (or reconnect to a swapped unit) between commands;
            # see EybondSmgSettingsExecutor's docstring. An inverter that is
            # NOT on this transport never reaches this loop, so its
            # read_inverter_settings / set_inverter_setting commands still
            # hit the "no executor configured" rejection in command_poller,
            # not an executor that cannot serve them.
            #
            # nominal_pack_voltage: no config surface collects this for an
            # EyBond inverter today (unlike the legacy YAML `executor:
            # battery_nominal_voltage` block). Falls back to 24 V -- the only
            # MEASURED pack in smg_settings.py -- via an opt-in
            # `battery_nominal_voltage` harvest_config key so a future
            # config-flow step can set it without another code change. A
            # 48 V customer left on the default sees pack-independent
            # settings fine; the six DC setpoints read against the wrong
            # bounds table (still safe -- see the executor's own
            # unconfirmed-group guard for HOW a wrong bound is caught on
            # writes, but a raw MEASURED 24 V table on a 48 V unit is simply
            # wrong, not merely unconfirmed, so writes to those six would be
            # refused as out-of-range rather than flagged unconfirmed).
            for inv in eybond_inverters:
                model_id = inv["harvest_config"].get("model_id")
                if inv["harvest_config"].get("collector_pn") and model_id != SPI_MODEL:
                    # A PI30 inverter has none of the SMG registers. Its
                    # settings-sync reads go through this executor too.
                    executor = pi30_leaving.rule_executor(
                        hass,
                        eybond_hub,
                        inv["inverter_id"],
                        inv["harvest_config"],
                        on_read_back=functools.partial(
                            note_pi30_read_back, settings_snapshots, inv["inverter_id"]
                        ),
                        on_changed=functools.partial(settings_reports.ask, inv["inverter_id"]),
                        on_deadline=functools.partial(
                            _journal_deadline, operations_journal, inv["inverter_id"]
                        ),
                    )
                    pi30_executors.append(executor)
                    executors_by_inverter[inv["inverter_id"]] = executor
                    continue
                if model_id in STICK_ONLY_MODELS:
                    executors_by_inverter[inv["inverter_id"]] = LockedExecutor()
                    continue
                executors_by_inverter[inv["inverter_id"]] = EybondSmgSettingsExecutor(
                    hub=eybond_hub,
                    inverter_id=inv["inverter_id"],
                    inverter_serial=inv["harvest_config"].get("inverter_serial"),
                    nominal_pack_voltage=int(
                        inv["harvest_config"].get("battery_nominal_voltage", 24)
                    ),
                )
            for inv in eybond_inverters:
                inverter_id = inv["inverter_id"]
                read_now_triggers[inverter_id].writes = executors_by_inverter[inverter_id].writes
            kept = [
                pi30_leaving.rule_executor(
                    hass,
                    eybond_hub,
                    inv["inverter_id"],
                    inv["harvest_config"],
                    on_deadline=functools.partial(
                        _journal_deadline, operations_journal, inv["inverter_id"]
                    ),
                )
                for inv in held_only
            ]
            if api_client is not None and pi30_executors:
                api_client.hold_ends = functools.partial(
                    pi30_hold_store(hass).ends_report, [e.inverter_id for e in pi30_executors]
                )
            sticks.watch(pi30_executors, kept)
        except Exception:  # never block setup -- fail-open
            _LOGGER.exception("The commands of an EyBond inverter could not be set up")
        if sticks_closed or (lifecycle is not None and lifecycle.state == DEPROVISIONED):
            # From an earlier run, or the cloud answered while the hub started.
            await sticks.station_deleted()

    edge_queue = None
    zigbee_devices = None
    bms_packs = None
    edge_entities = None
    if edge_boxes:
        # The commands each box drains on its poll (edge_api). Added to the
        # SAME dict the scheduler holds by reference, so it sees them.
        edge_queue = EdgeCommandQueue(
            os.path.join(hass.config.path(READINGS_DB_SUBDIR), "edge_commands.db"),
            hass=hass,
            journal=operations_journal,
        )
        # The Zigbee devices the boxes report (edge_api).
        zigbee_devices = ZigbeeDeviceStore(
            os.path.join(hass.config.path(READINGS_DB_SUBDIR), "zigbee_devices.db"), hass=hass
        )
        # The battery packs the boxes report (edge_api).
        bms_packs = BmsPackStore(
            os.path.join(hass.config.path(READINGS_DB_SUBDIR), "bms_packs.db"), hass=hass
        )
        # Their entities in Home Assistant (sensor, binary_sensor).
        edge_entities = EdgeEntitiesCoordinator(hass, zigbee_devices, bms_packs)
        await edge_entities.async_refresh()
        for box in edge_boxes:
            for inverter_id in box.inverter_ids:
                executors_by_inverter[inverter_id] = EdgeBoxExecutor(
                    edge_queue,
                    box.device_id,
                    inverter_id,
                    store=store,
                    inverter=edge_inverter([box], inverter_id),
                    settings_for=edge_executor_settings(hass, box, inverter_id),
                )
        _LOGGER.info(
            "Edge queue started for %d adopted edge box(es) with %d inverter(s)",
            len(edge_boxes),
            len(edge_inverter_ids),
        )

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "api_client": api_client,
        "readings_tasks": readings_tasks,
        # None once it serves nobody: a pairing form then starts its own.
        "eybond_hub": eybond_hub if sticks is not None and sticks.serves else None,
        "sticks": sticks,
        "command_task": command_task,
        "mqtt_wake_task": mqtt_wake_task,
        "direct_commands": direct_commands,
        "ocpp_host": ocpp_host,
        "tuya_host": tuya_host,
        "matter_host": matter_host,
        "scheduler_task": scheduler_task,
        "settings_sync_task": settings_sync_task,
        "charge_cap_task": charge_cap_task,
        "pi30_deadline_task": sticks.task if sticks is not None else None,
        "pi30_executors": pi30_executors,
        "island_report_task": island_report_task,
        "outage_schedule_task": outage_schedule_task,
        "history_upload_task": history_upload_task,
        "executors_by_inverter": executors_by_inverter,
        "activity": activity,
        "entry_data": dict(data),
        "store": store,
        "sender_task": sender_task,
        "cancel_rollup": cancel_rollup,
        "lifecycle": lifecycle,
        "mqtt_control": control,
        "read_now": read_now_triggers,
        "true_island": true_island,
        **({"sticks_closed": True} if sticks_closed else {}),
        "settings_snapshots": settings_snapshots,
        "telemetry_inverter_ids": {
            inv["inverter_id"]
            for inv in inverters
            if inv.get("harvest_config") and inv["inverter_id"] not in edge_inverter_ids
        },
        "telemetry_cadence": cadence if store is not None else None,
        "edge_queue": edge_queue,
        "island_relay": IslandSendRelay(),
        "zigbee_devices": zigbee_devices,
        "bms_packs": bms_packs,
        "edge_entities": edge_entities,
        "edge_boxes": [box.device_id for box in edge_boxes],
    }
    await _start_telegram(hass, entry, store)
    await hass.config_entries.async_forward_entry_setups(
        entry, ["sensor", "binary_sensor", "button"]
    )
    _LOGGER.info(
        "Svitgrid started from config entry %s with %d inverter(s)",
        entry.entry_id,
        len(inverters),
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Cancel background tasks when the user removes the integration."""
    await hass.config_entries.async_unload_platforms(entry, ["sensor", "binary_sensor", "button"])
    if entry.disabled_by:
        _remove_panel_if_last(hass, entry)
    state = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    await _stop_telegram_if_last(hass)
    if state is None:
        return True
    await pi30_leaving.before_unload(hass, entry, state)
    for task in (state.get("readings_tasks") or {}).values():
        if task and not task.done():
            task.cancel()
    # Close the EyBond hub so the TCP port and UDP announcer are released.
    # Without this a reload leaves port 8899 bound and the next setup fails.
    sticks = state.get("sticks")
    if sticks is not None:
        with contextlib.suppress(Exception):
            await sticks.stop()
    for key in (
        "command_task",
        "mqtt_wake_task",
        "sender_task",
        "scheduler_task",
        "settings_sync_task",
        "charge_cap_task",
        "island_report_task",
        "outage_schedule_task",
        "history_upload_task",
    ):
        task = state.get(key)
        if task and not task.done():
            task.cancel()
    direct_commands = state.get("direct_commands")
    if direct_commands is not None:
        await direct_commands.stop()
    ocpp_host = state.get("ocpp_host")
    if ocpp_host is not None:
        with contextlib.suppress(Exception):
            await ocpp_host.stop()
    tuya_host = state.get("tuya_host")
    if tuya_host is not None:
        with contextlib.suppress(Exception):
            await tuya_host.stop()
    matter_host = state.get("matter_host")
    if matter_host is not None:
        with contextlib.suppress(Exception):
            await matter_host.stop()
    schedules = hass.data.get(DOMAIN, {}).get("outage_schedules")
    if isinstance(schedules, dict):
        schedules.pop(household_key(entry), None)
    cancel_rollup = state.get("cancel_rollup")
    if cancel_rollup:
        cancel_rollup()
    # Release the IslandEventStore (and its SQLite handle) on final unload.
    # A subsequent async_setup_entry re-creates it, so the reload path is safe.
    hass.data.get(DOMAIN, {}).pop("event_store", None)
    hass.data.get(DOMAIN, {}).pop("bms_report_store", None)
    hass.data.get(DOMAIN, {}).pop("operations_journal", None)
    return True


async def _journal_deadline(
    journal: OperationsJournal | None, inverter_id: str, command: str, parts: dict
) -> None:
    """What an Anern's deadline did without a command. The cloud gets it with
    the readings (`Pi30HoldStore.ends_report`)."""
    await record_safely(
        journal,
        source=SOURCE_INVERTER,
        object_id=inverter_id,
        command=command,
        status="executed" if parts["ok"] else "failed",
        result={"rulePhase": "deadline", **parts},
        executed_at=now_iso(),
    )


async def _adopt_local_pairing_grant(
    hass: HomeAssistant, entry: ConfigEntry, keystore: SvitgridKeystore
) -> None:
    """Move what `POST /api/svitgrid/pair-local` granted into the keystore.

    The grant names the app's island key under its device id, with its label,
    and the signing key it proved it holds. The island key joins the roster
    beside any other device's, and the signing key joins the trusted keys
    beside any trusted earlier: a second pairing on one install must not
    revoke the first.

    The grant then leaves `entry.data`, and the device id is recorded so
    removing the entry revokes it (issue #6). Setup runs on every reload, so a
    grant left behind would re-add a key the owner revoked.
    """
    grant = dict(entry.data.get(LOCAL_PAIRING_GRANT) or {})
    device_id = grant.get("deviceId")
    island_key = grant.get("islandKey")
    if device_id and island_key:
        await keystore.async_add_island_key(
            device_id,
            island_key,
            label=grant.get("deviceLabel"),
            paired_at=grant.get("pairedAt"),
        )
    key_id = grant.get("signingKeyId")
    public_key_hex = grant.get("publicKeyHex")
    if key_id and public_key_hex:
        # The owner approved this pairing, so it trusts a key revoked earlier.
        await keystore.async_trust_key(key_id, public_key_hex)
    if key_id and device_id and island_key:
        # So revoking the signing key over the LAN takes this phone's island
        # key with it (island_lan.SvitgridKeysRevokeView).
        await keystore.async_link_signing_key(key_id, device_id)
    new_data = {k: v for k, v in entry.data.items() if k != LOCAL_PAIRING_GRANT}
    if key_id and public_key_hex:
        # Recorded so removing the entry untrusts it again.
        new_data[ENTRY_TRUSTED_KEY_IDS] = sorted(
            {*(entry.data.get(ENTRY_TRUSTED_KEY_IDS) or []), key_id}
        )
    if device_id and island_key:
        new_data[ENTRY_ISLAND_DEVICE_IDS] = sorted(
            {*(entry.data.get(ENTRY_ISLAND_DEVICE_IDS) or []), device_id}
        )
    # Runs before the update listener is registered, so this write does not
    # reload the entry.
    hass.config_entries.async_update_entry(entry, data=new_data)
    _LOGGER.info("Adopted the LAN pairing grant of entry %s (device %s)", entry.entry_id, device_id)


async def _revoke_entry_island_keys(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Revoke the island keys `entry` adopted at pairing (issue #6).

    The keystore belongs to the Home Assistant install, not to an entry, so
    without this every key an entry adopted keeps authenticating LAN requests
    after the entry is gone.

    Setup records the adopted roster ids in `entry.data`. An entry that never
    finished setup still holds its key, which names its id. An entry adopted
    before ids were recorded names neither: when no other Svitgrid entry
    remains, the pairing-time ids (`paired-...`) can only be its own, so those
    go; beside another entry nothing does, because the owner cannot be told
    apart. Never raises: removing an entry must not fail on its keys.
    """
    try:
        # The shared instance, when setup left one: it is what LAN auth reads,
        # and a separate Store instance can serve it stale data after this write.
        keystore = hass.data.get(DOMAIN, {}).get("keystore") or SvitgridKeystore(hass)
        key = entry.data.get("island_key")
        device_ids = set(entry.data.get(ENTRY_ISLAND_DEVICE_IDS) or [])
        if key:
            device_ids.add(pairing_island_device_id(key))
        if not device_ids and not key:
            others = [
                e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id
            ]
            if others:
                return
            state = await keystore.load()
            if state is None:
                return
            device_ids = {
                did for did in state.island_keys if did.startswith(PAIRING_ISLAND_DEVICE_ID_PREFIX)
            }
        if not device_ids and not key:
            return
        before = await keystore.load()
        had_scalar = bool(before and before.island_key)
        removed = await keystore.async_revoke_island_keys(sorted(device_ids), key=key)
        # A phone that lost its island key can no longer stop its alerts, so
        # its Telegram chat goes with it. The legacy scalar maps to its own id.
        after = await keystore.load()
        gone = list(removed)
        if had_scalar and after is not None and not after.island_key:
            gone.append(LEGACY_ISLAND_DEVICE_ID)
        for did in gone:
            await unlink_device(hass, did)
        if removed:
            _LOGGER.info(
                "Revoked %d island key(s) adopted by config entry %s", len(removed), entry.entry_id
            )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not revoke the island keys of config entry %s", entry.entry_id)


async def _untrust_entry_signing_keys(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Untrust the signing keys a LAN pairing trusted for this entry.

    The trusted keys belong to the install, not the entry, so a key left
    behind could still sign commands for whatever is paired here next. Two
    sets go: the ids this entry recorded, and the keys linked to its phones'
    roster rows (a phone approved view-only whose key was already trusted is
    linked but not recorded). While another Svitgrid entry remains, its last
    trusted key stays. Never raises.
    """
    key_ids = set(entry.data.get(ENTRY_TRUSTED_KEY_IDS) or [])
    device_ids = set(entry.data.get(ENTRY_ISLAND_DEVICE_IDS) or [])
    try:
        keystore = hass.data.get(DOMAIN, {}).get("keystore") or SvitgridKeystore(hass)
        state = await keystore.load()
        if state is None:
            return
        key_ids |= {k for k, did in state.key_devices.items() if did in device_ids}
        if not key_ids:
            return
        others = [
            e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id
        ]
        removed = await keystore.async_untrust_entry_keys(key_ids, keep_last=bool(others))
        if removed:
            _LOGGER.info("Untrusted the signing key(s) of config entry %s", entry.entry_id)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not untrust the signing keys of config entry %s", entry.entry_id)


async def _clear_telegram_if_last(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clear the island Telegram state once the last Svitgrid entry is deleted.

    The station changes hands (spec, "When the station changes hands"): the
    bot token, chats, link codes, queue and detector state all go, so the
    next owner starts with no bot. Never raises.
    """
    try:
        if any(e.entry_id != entry.entry_id for e in hass.config_entries.async_entries(DOMAIN)):
            return
        await (await telegram_state(hass)).clear()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not clear the island Telegram state")


async def _clear_entry_island_state(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clear the island state of the station `entry` set up (svitgrid D-2328).

    `island_events.db` and the `meta` table of `readings.db` belong to the
    Home Assistant install, not to an entry, so the next household paired
    here was handed the removed station's rules (`GET /api/svitgrid/events`)
    and its settings snapshots. When no other Svitgrid entry remains, every
    rule, settings snapshot, island report and outage schedule goes. Beside
    another entry, only the rules and snapshots of inverters no other entry
    carries go.

    The readings and the history-upload state stay. They are keyed by
    inverter and by device (or `local:<entry id>`), so a new pairing never
    reads them, and they are the owner's history. Never raises.
    """
    try:
        others = [
            e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id
        ]
        inverter_ids: set[str] | None = None
        if others:
            kept = {i.get("inverter_id") for e in others for i in _inverters_from_entry(e)}
            inverter_ids = {
                i["inverter_id"] for i in _inverters_from_entry(entry) if i.get("inverter_id")
            } - kept
            if not inverter_ids:
                return
        db_dir = hass.config.path(READINGS_DB_SUBDIR)
        events_path = os.path.join(db_dir, "island_events.db")
        readings_path = os.path.join(db_dir, READINGS_DB_FILE)
        exists = await hass.async_add_executor_job(
            lambda: (os.path.exists(events_path), os.path.exists(readings_path))
        )
        cleared = 0
        if exists[0]:
            cleared += await IslandEventStore(events_path, hass=hass).async_clear_events(
                inverter_ids
            )
        if exists[1]:
            await ReadingStore(hass, readings_path).clear_station_meta(inverter_ids)
        _LOGGER.info(
            "Cleared the island state of config entry %s (%d rule(s))", entry.entry_id, cleared
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not clear the island state of config entry %s", entry.entry_id)


_REMOVED_HISTORY_TASKS = f"{DOMAIN}_removed_history_tasks"


def _entry_device_ids(entry: ConfigEntry) -> set[str]:
    """The history-upload state keys an entry owns."""
    ids = {f"local:{entry.entry_id}"}
    if entry.data.get("edge_device_id"):
        ids.add(entry.data["edge_device_id"])
    return ids


async def _start_removed_history_uploads(
    hass: HomeAssistant, store: ReadingStore, *, removing: str | None = None
) -> None:
    """Run each upload in progress whose entry was removed (svitgrid D-2341),
    on the key or grant its state keeps, until it ends.

    The tasks belong to Home Assistant, not to an entry: unloading the entry
    paired after the removal does not stop them, and setting one up again
    does not start a second. `removing` is the entry being removed, which is
    still listed. Never raises.
    """
    try:
        states = await store.removed_history_states()
        current: set[str] = set()
        for e in hass.config_entries.async_entries(DOMAIN):
            if e.entry_id != removing:
                current |= _entry_device_ids(e)
        tasks: dict = hass.data.setdefault(_REMOVED_HISTORY_TASKS, {})
        session = aiohttp_client.async_get_clientsession(hass)
        for device_id, state in sorted(states.items()):
            running = tasks.get(device_id)
            if device_id in current or (running is not None and not running.done()):
                continue
            removed = state["removedEntry"]
            grant = state.get("grant") if isinstance(state.get("grant"), str) else None
            api_key = removed.get("apiKey") if isinstance(removed.get("apiKey"), str) else ""
            household_id = removed.get("householdId")
            if not isinstance(household_id, str) or not (api_key or grant):
                _LOGGER.warning(
                    "the island history of removed device %s has no key to upload with", device_id
                )
                continue
            uploader = HistoryUploader(
                store=store,
                api_client=SvitgridApiClient(
                    session, api_base=removed.get("apiBase") or DEFAULT_API_BASE
                ),
                api_key=api_key,
                household_id=household_id,
                device_id=device_id,
                inverter_ids=sorted(
                    i for i in removed.get("inverterIds") or () if isinstance(i, str) and i
                ),
                tz_name=hass.config.time_zone,
                grant=grant,
            )
            _LOGGER.info("resuming the island history upload of removed device %s", device_id)
            tasks[device_id] = hass.async_create_background_task(
                run_history_upload(uploader, should_stop=lambda: hass.is_stopping),
                name=f"svitgrid_removed_history_upload_{device_id}",
            )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("could not resume the island history upload of a removed entry")


async def _hand_over_history_upload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Keep the way back of the station `entry` set up going after its
    removal (svitgrid D-2341).

    Its rows outlive the removal (the prune keeps them), but the upload ran
    only for the entry's own device, so with Home Assistant paired to another
    household they never went. The state now keeps what the upload needs, as
    the add-on already kept it: the device key the entry was paired with (a
    copy of `entry.data["api_key"]`), or the history grant the state already
    holds, with the household and the entry's own inverters. Only that
    household's inverters are sent, on that household's key, so nothing of
    it reaches the household paired next. Never raises.
    """
    try:
        readings_path = os.path.join(hass.config.path(READINGS_DB_SUBDIR), READINGS_DB_FILE)
        if not await hass.async_add_executor_job(os.path.exists, readings_path):
            return
        store = ReadingStore(hass, readings_path)
        data = entry.data
        # Not cut to the second: a row of this second is this entry's too.
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        api_base = data.get("api_base") or DEFAULT_API_BASE
        handed = False
        device_id = data.get("edge_device_id")
        if device_id and not data.get(CONF_LOCAL_ONLY):
            state = await store.history_state(device_id)
            api_key, household_id = data.get("api_key"), data.get("household_id")
            if state and state.get("status") == "uploading" and api_key and household_id:
                ks_state = await SvitgridKeystore(hass).load()
                box_ids = {
                    i
                    for box in (ks_state.edge_boxes.values() if ks_state else ())
                    for i in box.inverter_ids
                } | set(history_box_inverters(state))
                own = {
                    i["inverter_id"] for i in _inverters_from_entry(entry) if i.get("inverter_id")
                } - box_ids
                handed |= await store.hand_over_history(
                    device_id,
                    {
                        "apiKey": api_key,
                        "apiBase": api_base,
                        "householdId": household_id,
                        "inverterIds": sorted(own),
                        "ownUntil": now_iso,
                    },
                )
        local_id = f"local:{entry.entry_id}"
        state = await store.history_state(local_id)
        if (
            state
            and isinstance(state.get("grant"), str)
            and isinstance(state.get("householdId"), str)
        ):
            handed |= await store.hand_over_history(
                local_id,
                {
                    "apiKey": "",
                    "apiBase": api_base,
                    "householdId": state["householdId"],
                    "inverterIds": [],
                },
            )
        if handed:
            _LOGGER.info(
                "config entry %s removed before its island history went up; it goes on",
                entry.entry_id,
            )
            await _start_removed_history_uploads(hass, store, removing=entry.entry_id)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not hand over the island history upload of %s", entry.entry_id)


def _remove_panel_if_last(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Keep the shared panel while another Svitgrid configuration uses it."""
    if hass.data.get(DOMAIN, {}).get("store") is not None:  # legacy YAML
        return
    if any(
        other.entry_id != entry.entry_id and not other.disabled_by
        for other in hass.config_entries.async_entries(DOMAIN)
    ):
        return
    remove_panel(hass)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The entry is being deleted: revoke the island keys it adopted, and for
    a LAN pairing, untrust the app's signing key. Deleting the last entry
    also clears the island Telegram state, and the station's island rules
    and household state go with it (svitgrid D-2328). An island history
    upload it left unfinished goes on, on its own key (svitgrid D-2341)."""
    stick_issues.async_clear(hass, entry)
    _remove_panel_if_last(hass, entry)
    await pi30_leaving.after_removal(hass, entry)
    hass.async_create_task(stick_port.async_pass_on(hass, entry), "svitgrid_pass_port_on")
    await _hand_over_history_upload(hass, entry)
    await _revoke_entry_island_keys(hass, entry)
    await _untrust_entry_signing_keys(hass, entry)
    await _clear_telegram_if_last(hass, entry)
    await _clear_entry_island_state(hass, entry)
    hass.data.get(DOMAIN, {}).get("command_ledgers", {}).pop(entry.entry_id, None)
    await hass.async_add_executor_job(LedgerFile(_command_ledger_path(hass, entry.entry_id)).remove)
