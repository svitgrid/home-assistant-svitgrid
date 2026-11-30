"""Readings publisher loop: builds a payload from current HA entity states
and CAPTURES it into the local SQLite store (capture-then-drain). A separate
sender (reading_sender.py) drains the store to the cloud and owns the adaptive
cadence via a shared `Cadence` holder. The publisher reads its produce
interval from `cadence.interval_s` (clamped) — it no longer talks to the cloud.
Matches the edge connector + mobile harvester: 60s during active sessions,
300s during idle.

We read state on-demand rather than maintaining a state_changed
subscription — simpler and sufficient at these cadences."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

from .battery_sign import BATTERY_CURRENT_FLIPPED, capture_battery_sign
from .const import CORE_PAYLOAD_FIELDS, READING_SOURCE

if TYPE_CHECKING:
    from .reading_sender import Cadence
    from .reading_store import ReadingStore

# Sane bounds for the server-driven cadence. Floor prevents a misbehaving
# server from spinning us in a 1ms tight loop; ceiling prevents the same
# server from silently parking us for hours on end.
_INTERVAL_FLOOR_S = 5
_INTERVAL_CEILING_S = 30 * 60
# Default when the response is missing ingestIntervalMs (old server, network
# error). 60s = active-session cadence; safer than the legacy 10s and never
# slower than idle.
_DEFAULT_INTERVAL_S = 60

# Aggregation kicks in when the server-requested interval is at least this
# long. Below this, single-snapshot pushes (T10a behavior) — the round-trip
# cost outweighs the data-quality benefit at fast cadences.
_AGGREGATION_THRESHOLD_S = 120
# Inside the aggregation branch, samples are collected this often.
_SAMPLE_TICK_S = 60

# While still waiting for the very FIRST reading, an incomplete snapshot (source
# sensors not yet populated — common for the first few seconds after an HA
# restart) is retried on this short interval instead of the full idle cadence,
# so the first reading lands as soon as the sensors come online.
_FIRST_READING_RETRY_S = _INTERVAL_FLOOR_S

# Fields that are identity / metadata rather than numeric measurements.
# Aggregator takes the LAST sample's value for these instead of averaging.
_NON_NUMERIC_FIELDS = frozenset({"inverterId", "timestamp", "source", BATTERY_CURRENT_FLIPPED})

_LOGGER = logging.getLogger(__name__)

# States that mean "no usable value" and the field should be omitted entirely.
_UNAVAILABLE_STATES = {"unavailable", "unknown", "none", None}

# The entity_map / UI use pv1Power..pv4Power (MAPPABLE_FIELDS labels), but the
# Svitgrid API ingest schema's canonical per-string keys are pvPower1..pvPower4
# (same names the mobile harvester + edge firmware send). Translate on the way
# out so the server stores the per-string breakdown instead of stripping it.
_PV_STRING_API_NAMES = {
    "pv1Power": "pvPower1",
    "pv2Power": "pvPower2",
    "pv3Power": "pvPower3",
    "pv4Power": "pvPower4",
    "pv5Power": "pvPower5",
    "pv6Power": "pvPower6",
    # Per-string voltage/current, same internal-vs-API naming split as the
    # powers above. The API also carries a `pv1Voltage -> pvVoltage1` alias
    # (svitgrid #114), but renaming here means the add-on does not depend on a
    # server-side rescue staying in place for a field it can name correctly
    # itself — and it keeps `unresolved_fields` honest, since that consults
    # this very map to decide whether a mapped field resolved.
    "pv1Voltage": "pvVoltage1",
    "pv2Voltage": "pvVoltage2",
    "pv3Voltage": "pvVoltage3",
    "pv4Voltage": "pvVoltage4",
    "pv1Current": "pvCurrent1",
    "pv2Current": "pvCurrent2",
    "pv3Current": "pvCurrent3",
    "pv4Current": "pvCurrent4",
}


def assemble_payload(*, inverter_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Assemble the canonical reading payload from already-collected field values.

    Extracted so both the HA-entity path (build_reading_payload) and the
    direct-harvest engine (Task 9) share exactly the same assembly logic:
    timestamp, inverterId, source, pvPower aggregation, and pvPowerN rename.
    """
    payload: dict[str, Any] = {
        "inverterId": inverter_id,
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "source": READING_SOURCE,
    }
    for field, value in fields.items():
        payload[field] = value
    # Aggregate pvPower from the per-MPPT values the server requires.
    # (Server schema requires `pvPower` as a top-level scalar.)
    pv_total = 0.0
    has_any_pv = False
    for pv_field in ("pv1Power", "pv2Power", "pv3Power", "pv4Power", "pv5Power", "pv6Power"):
        if pv_field in payload:
            pv_total += payload[pv_field]
            has_any_pv = True
    if has_any_pv:
        payload["pvPower"] = pv_total
    else:
        # Some specs (Huawei SUN2000 x4, swatten_sih_th_10k — issue #127)
        # read a single combined `totalPvPower` register instead of
        # per-MPPT power fields, so has_any_pv above is never True for
        # them. Without this fallback pvPower stays unset and
        # gate_payload() defaults it to 0.0 — 0 W solar forever, silently.
        # The per-string sum above is still preferred when it's available
        # (finer-grained, matches the mobile-harvester/edge paths); this
        # only fires when no per-string field was produced at all.
        #
        # totalPvPower present with value None means the decoder attempted
        # the read but had no data this tick (decoder.py distinguishes
        # "not read" from "read but missing" — see its
        # _STANDARD_ZERO_FIELDS comment). `.get()` returns None for both
        # "absent" and "present-but-None", and in both cases we must NOT
        # synthesize a pvPower value here.
        total_pv = payload.get("totalPvPower")
        if total_pv is not None:
            payload["pvPower"] = total_pv
    # Emit the per-string fields under the server's canonical names
    # (pvPower1..pvPower4), matching the mobile harvester
    # (apps/mobile/.../upload_payload.dart) and edge firmware
    # (devices/.../cloud_uploader.c). The entity_map / UI keep the
    # pv1Power..pv4Power keys (MAPPABLE_FIELDS labels), but the API ingest
    # schema only recognizes pvPowerN — sending pvN silently strips the
    # per-string breakdown (total survives, strings show 0 in the app).
    for internal, api_name in _PV_STRING_API_NAMES.items():
        if internal in payload:
            payload[api_name] = payload.pop(internal)
    return payload


def build_reading_payload(
    *,
    hass: HomeAssistant,
    inverter_id: str,
    entity_map: dict[str, str],
    discharge_positive: bool = False,
) -> dict[str, Any]:
    """Build a single reading payload. Fields whose mapped entity is
    missing / unavailable / non-numeric are omitted (not sent as null or 0).

    ``discharge_positive`` marks an inverter whose source sensor reports battery
    power as discharge-positive (HA Solarman). When set, `batteryPower` and
    `batteryCurrent` are negated so the stored payload — and the panel that reads it — uses
    Svitgrid's charge-positive convention. The sender re-inverts before upload
    (see battery_sign.py).
    """
    fields: dict[str, Any] = {}
    for field, entity_id in entity_map.items():
        state = hass.states.get(entity_id)
        if state is None:
            continue
        raw = state.state
        if raw in _UNAVAILABLE_STATES or not isinstance(raw, str):
            continue
        try:
            fields[field] = float(raw)
        except (TypeError, ValueError):
            continue
    payload = assemble_payload(inverter_id=inverter_id, fields=fields)
    if discharge_positive:
        payload = capture_battery_sign(payload)
    return payload


def unresolved_fields(payload: dict[str, Any], entity_map: dict[str, str]) -> list[str]:
    """Fields the user explicitly mapped that produced no value this tick.

    A mapped entity that is missing / unavailable / non-numeric is omitted
    from the payload rather than sent as null. That is the right wire
    behaviour, but on its own it is invisible: the reading still sends, the
    app shows a flat 0 (PV especially, which `gate_payload` defaults), and
    nothing anywhere names the culprit. Returning the list lets the
    Diagnostics sensor say which sensor to go look at.

    Accounts for the pv1Power->pvPower1 rename `assemble_payload` applies on
    the way out, so a resolved string isn't reported just because its key
    changed.
    """
    return sorted(
        field
        for field in entity_map
        if field not in payload and _PV_STRING_API_NAMES.get(field, field) not in payload
    )


def gate_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Finalize a built payload and report whether it's safe to POST.

    1. Default `pvPower` to 0.0 when no PV-string value produced one, so
       battery-only / no-solar systems satisfy the API's required `pvPower`
       instead of being rejected forever.
    2. Return the sorted list of CORE_PAYLOAD_FIELDS still missing. An empty
       list means the payload is complete enough to send.

    Mutates and returns `payload` (caller passes a fresh dict per tick)."""
    if "pvPower" not in payload:
        payload["pvPower"] = 0.0
    missing = sorted(f for f in CORE_PAYLOAD_FIELDS if f not in payload)
    return payload, missing


def _aggregate_samples(samples: list[dict[str, Any]], period_s: int) -> dict[str, Any]:
    """Combine N reading payloads into one aggregated payload.

    Numeric fields are averaged across the samples that contain them
    (missing values don't dilute the mean — each field is averaged over
    its own count). Identity fields (inverterId, timestamp, source) are
    taken from the LAST sample. sampleCount + periodSec are added so
    the server can interpret this as an aggregate window."""
    if not samples:
        # Defensive — caller should never pass empty. Return minimal stub.
        return {"sampleCount": 0, "periodSec": period_s}

    # Collect per-field sums + counts.
    field_sums: dict[str, float] = {}
    field_counts: dict[str, int] = {}
    for sample in samples:
        for key, value in sample.items():
            if key in _NON_NUMERIC_FIELDS:
                continue
            if isinstance(value, (int, float)):
                field_sums[key] = field_sums.get(key, 0.0) + float(value)
                field_counts[key] = field_counts.get(key, 0) + 1

    agg: dict[str, Any] = {}
    # Identity fields from the most recent sample.
    last = samples[-1]
    for key in _NON_NUMERIC_FIELDS:
        if key in last:
            agg[key] = last[key]

    # Numeric fields averaged.
    for key, total in field_sums.items():
        agg[key] = total / field_counts[key]

    agg["sampleCount"] = len(samples)
    agg["periodSec"] = period_s
    return agg


def _clamp_interval(seconds: float) -> float:
    """Clamp a produce interval to [floor, ceiling]. The cadence value comes
    from the shared `Cadence` holder (updated by the sender); clamping here
    keeps a misbehaving cadence value from freezing or tight-looping us."""
    if seconds < _INTERVAL_FLOOR_S:
        return float(_INTERVAL_FLOOR_S)
    if seconds > _INTERVAL_CEILING_S:
        return float(_INTERVAL_CEILING_S)
    return float(seconds)


_SUMMARY_FIELDS = ("pvPower", "loadPower", "batterySoc", "gridPower", "batteryPower")


def _warn_unresolved(
    unresolved: list[str],
    entity_map: dict[str, str],
    previously_warned: frozenset[str] | None,
) -> frozenset[str]:
    """Log one WARNING whenever the mapped-but-unresolved SET changes.

    Returns the new set so the caller can carry it to the next iteration.
    Silent while the set is unchanged — a permanently-dead sensor must not
    write a line at the produce cadence — and silent when nothing is
    unresolved, except for the one line that reports recovery.
    """
    current = frozenset(unresolved)
    if current == previously_warned:
        return current
    if current:
        _LOGGER.warning(
            "Reading sent, but %d mapped sensor(s) produced no value: %s. "
            "These fields are missing from the data Svitgrid stores — check "
            "the entity id and that the sensor is available in HA.",
            len(unresolved),
            ", ".join(f"{f} -> {entity_map[f]}" for f in unresolved),
        )
    elif previously_warned:
        _LOGGER.warning("All mapped sensors are producing values again.")
    return current


def _summary_of(payload: dict[str, Any]) -> dict[str, Any]:
    """Pick the 5 headline fields for the ActivityTracker recent-events buffer.
    Avoids storing the whole payload (mostly numeric noise on the device page)."""
    return {k: payload[k] for k in _SUMMARY_FIELDS if k in payload}


async def run_loop(
    *,
    hass: HomeAssistant,
    store: ReadingStore,
    cadence: Cadence,
    inverter_id: str,
    entity_map: dict[str, str],
    activity: Any = None,  # ActivityTracker; None acceptable for older callers
    lifecycle: Any = None,  # LifecycleState; None = no lifecycle gating
    discharge_positive: bool = False,  # HA-Solarman battery sign normalization
) -> None:
    """Long-running coroutine — capture-then-drain producer.

    Each produced reading is appended to the local `store`; the separate
    sender drains it to the cloud. The produce interval comes from the shared
    `cadence.interval_s` (clamped), which the sender updates from the server's
    ingestIntervalMs.

    Two cadence modes, decided by the (clamped) cadence value:

    - Fast (<120s): capture a single snapshot, then sleep the full interval.
      Matches active sessions / pending commands.
    - Idle (>=120s): sample every 60s for the duration, then capture ONE
      aggregated payload with sampleCount + periodSec. Better data (true
      period averages, not single-moment snapshots).

    **First reading is always immediate.** On cold start the cadence holder
    defaults to the idle 5-min interval, which would otherwise park the first
    reading behind a full aggregation window (~5 min) — the "waiting for data
    from Home Assistant" screen would sit there the whole time. So the FIRST
    iteration always takes the single-snapshot path regardless of cadence,
    mirroring the edge connector's boot reading: land data ASAP, let the sender
    learn the real cadence, then settle into aggregation on later iterations.

    Exits when `hass.is_stopping` becomes True."""
    _LOGGER.info(
        "Readings publisher started (capture-then-drain; floor=%ss, ceiling=%ss, aggregation>=%ss)",
        _INTERVAL_FLOOR_S,
        _INTERVAL_CEILING_S,
        _AGGREGATION_THRESHOLD_S,
    )
    # Force the very first stored reading to be an immediate snapshot (see
    # docstring). Cleared only once a reading is actually appended, so a
    # cold start with not-yet-available sensors keeps retrying for that first
    # instant reading rather than dropping into the aggregation window.
    first_pass = True
    next_sleep_s = _clamp_interval(float(cadence.interval_s))
    # Last-warned set of mapped-but-unresolved fields. Warning on CHANGE (not
    # per reading) keeps a permanently-dead sensor from filling the log at the
    # produce cadence while still landing one greppable line the moment a
    # mapped sensor starts — or stops — yielding values.
    warned_unresolved: frozenset[str] | None = None

    while not hass.is_stopping and (lifecycle is None or lifecycle.active):
        try:
            # Adopt the freshest server-driven cadence at the top of every
            # iteration. The sender drains eagerly (it wakes the moment a
            # reading lands) and updates the shared cadence ~1s later, so a
            # value it just learned takes effect on the very next iteration
            # instead of a stale one chosen before the server responded.
            next_sleep_s = _clamp_interval(float(cadence.interval_s))
            if not first_pass and next_sleep_s >= _AGGREGATION_THRESHOLD_S:
                # T10b: idle path — collect N samples then push aggregated.
                samples: list[dict[str, Any]] = []
                elapsed = 0
                while elapsed < next_sleep_s and not hass.is_stopping:
                    samples.append(
                        build_reading_payload(
                            hass=hass,
                            inverter_id=inverter_id,
                            entity_map=entity_map,
                            discharge_positive=discharge_positive,
                        )
                    )
                    await asyncio.sleep(_SAMPLE_TICK_S)
                    elapsed += _SAMPLE_TICK_S
                if samples:
                    aggregated = _aggregate_samples(samples, period_s=elapsed)
                    aggregated, missing = gate_payload(aggregated)
                    if missing:
                        _LOGGER.warning(
                            "Skipping aggregated ingest — incomplete reading; "
                            "missing %s. Check these sensors in HA.",
                            missing,
                        )
                        if activity is not None:
                            activity.record_ingest_skipped(
                                missing_fields=missing,
                                entities={f: entity_map.get(f) for f in missing},
                            )
                        continue
                    await store.append(aggregated)
                    next_sleep_s = _clamp_interval(float(cadence.interval_s))
                    unresolved = unresolved_fields(aggregated, entity_map)
                    warned_unresolved = _warn_unresolved(unresolved, entity_map, warned_unresolved)
                    if activity is not None:
                        activity.record_ingest_success(
                            sample_count=len(samples),
                            period_sec=elapsed,
                            summary=_summary_of(aggregated),
                            unresolved={f: entity_map[f] for f in unresolved},
                        )
            else:
                # Active path — single snapshot, gate, then sleep.
                payload = build_reading_payload(
                    hass=hass,
                    inverter_id=inverter_id,
                    entity_map=entity_map,
                    discharge_positive=discharge_positive,
                )
                payload, missing = gate_payload(payload)
                if missing:
                    _LOGGER.warning(
                        "Skipping ingest — incomplete reading; missing %s. "
                        "Check these sensors exist and are available in HA.",
                        missing,
                    )
                    if activity is not None:
                        activity.record_ingest_skipped(
                            missing_fields=missing,
                            entities={f: entity_map.get(f) for f in missing},
                        )
                    # Still chasing the first reading? Retry fast so it lands the
                    # moment the sensors come online, instead of parking a full
                    # idle cadence (the first snapshot after an HA restart often
                    # sees not-yet-populated sensors).
                    await asyncio.sleep(_FIRST_READING_RETRY_S if first_pass else next_sleep_s)
                    continue
                await store.append(payload)
                # First instant reading is on the board; later iterations may
                # now use the idle aggregation window.
                was_first = first_pass
                first_pass = False
                unresolved = unresolved_fields(payload, entity_map)
                warned_unresolved = _warn_unresolved(unresolved, entity_map, warned_unresolved)
                if activity is not None:
                    activity.record_ingest_success(
                        sample_count=1,
                        period_sec=int(next_sleep_s),
                        summary=_summary_of(payload),
                        unresolved={f: entity_map[f] for f in unresolved},
                    )
                # Right after the FIRST reading the sender hasn't yet echoed the
                # server cadence (it drains eagerly but ~1s later). Sleep briefly
                # and re-loop so we adopt the real cadence within seconds instead
                # of parking on the cold-start default; if the cloud is offline
                # and never echoes, this costs just one extra quick reading
                # before the next iteration falls back to the normal cadence.
                await asyncio.sleep(_FIRST_READING_RETRY_S if was_first else next_sleep_s)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception("Readings publish failed; will retry next tick")
            if activity is not None:
                activity.record_ingest_failure(reason=str(exc) or type(exc).__name__)
            # On error, fall back to default cadence to avoid tight retry
            # loops or hour-long parks.
            next_sleep_s = float(_DEFAULT_INTERVAL_S)
            await asyncio.sleep(next_sleep_s)
    _LOGGER.info("Readings publisher stopped")
