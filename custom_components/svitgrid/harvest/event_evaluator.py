"""Local port of the cloud's isEventInWindow (evaluator.ts:385-427) and
evaluate_event (Task 4) — per-mode condition evaluator with activation guards.

Parity with the TypeScript cloud evaluator is the contract.
Cloud-only inputs (forecast / price / scheduled-outage) are NEVER evaluated
locally — events that depend on them are skipped with an explicit reason.

TS mapping:
  parseTimeToMinutes  → parse_time_to_minutes
  getLocalParts       → datetime.astimezone(ZoneInfo(tz)) + manual weekday remap
  isEventInWindow     → is_event_in_window
  deriveGridPresent   → _derive_grid_present   (derive-grid-present.ts)
  decideGenForce      → _decide_gen_force       (gen-force-decision.ts)
  evaluateConditions  → _evaluate_conditions    (custom-event-decision.ts)
  decideCustomEvent   → _decide_custom_event    (custom-event-decision.ts)
"""

from __future__ import annotations

import copy
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..battery_maintenance import is_maintenance_due
from . import priority_profile as pp
from . import srne_settings as srne
from .brand_commands import (
    BATTERY_CHARGE_CURRENT_CAPABLE_MODELS,
    DEYE_REGISTER_WRITABLE_MODELS,
    brand_kind,
    must_prior_thresholds,
    pi30_prior_thresholds,
    priority_profile_protocol,
    profile_for_mode,
    valid_must_thresholds,
    valid_pi30_thresholds,
)
from .charge_cap_guard import (
    BCC_REVERT_AT_KEY,
    battery_charge_current_target_a,
    bcc_renewal_due,
    bcc_revert_at_ms,
)
from .reading_metrics import reading_metrics, valid_metric_condition
from .socket_actions import OUTAGE_ESSENTIALS_TEMPLATE_ID

_LOGGER = logging.getLogger(__name__)

# ─────────────────────────────── Window helpers ───────────────────────────────


def parse_time_to_minutes(hhmm: str) -> int:
    """Convert "HH:mm" to minutes since midnight.

    Mirrors TS: const [h, m] = time.split(':').map(Number); return h * 60 + m;
    """
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _is_one_time_event_date(schedule: dict, date_str: str) -> bool:
    """Port of isOneTimeEventDate: the start date, or the day after it when
    the window wraps midnight."""
    start_date = schedule.get("startDate")
    if not start_date or start_date == date_str:
        return True
    start = parse_time_to_minutes(schedule["startTime"])
    end = parse_time_to_minutes(schedule["endTime"])
    if end > start:
        return False
    next_day = (datetime.fromisoformat(start_date) + timedelta(days=1)).strftime("%Y-%m-%d")
    return next_day == date_str


def is_event_in_window(schedule: dict, now_utc: datetime, tz: str) -> bool:
    """Return True when now_utc falls within the event's scheduled window.

    Faithful port of TS isEventInWindow (evaluator.ts:385-427).

    Local-parts resolution (mirrors TS getLocalParts via Intl.DateTimeFormat):
      - Convert now_utc → local wall-clock via zoneinfo.ZoneInfo(tz).
      - weekday: 0=Sun..6=Sat (matches TS weekdayMap Sun:0 Mon:1 … Sat:6).
        Python datetime.weekday() is 0=Mon..6=Sun, so we remap:
        local_weekday = (python_weekday + 1) % 7

    Date bounds (TS lines 391-392):
      - startDate present → localDate >= startDate (ISO string compare)
      - endDate   present → localDate <= endDate

    Recurrence (TS lines 394-412):
      - 'always'        → a rule: in window, before any date check
      - 'none'          → on startDate; an overnight window also on the next
                           morning, until endTime
      - 'daily'         → always active within date range
      - 'weekly'/'custom' → only when local weekday is in weekdays[];
                           d % 7 collapses both 0=Sun (legacy) and 1=Mon Dart
                           conventions onto 0=Sun..6=Sat so the compare is
                           convention-agnostic (TS comment lines 405-408).

    Time window (TS lines 415-426):
      - Normal: startMinutes <= nowMinutes < endMinutes
      - Overnight wrap (endMinutes <= startMinutes, e.g. 23:00-07:00):
        nowMinutes >= startMinutes OR nowMinutes < endMinutes
    """
    # A rule (recurrence 'always', the app's «Постійно») has no window and no
    # dates: it is in window whenever it is enabled. The API returns before the
    # date checks too (evaluator.ts isEventInWindow).
    if schedule.get("recurrence") == "always":
        return True

    # ── Resolve local parts ────────────────────────────────────────────────────
    local = now_utc.astimezone(ZoneInfo(tz))
    local_date_str = local.strftime("%Y-%m-%d")
    local_hours = local.hour
    local_minutes = local.minute
    # Remap Python Mon=0..Sun=6 → Sun=0..Sat=6 (matches TS weekdayMap)
    local_weekday = (local.weekday() + 1) % 7

    # ── Date bounds ────────────────────────────────────────────────────────────
    start_date = schedule.get("startDate")
    end_date = schedule.get("endDate")
    if start_date and local_date_str < start_date:
        return False
    if end_date and local_date_str > end_date:
        return False

    # ── Recurrence ────────────────────────────────────────────────────────────
    now_minutes = local_hours * 60 + local_minutes
    recurrence = schedule.get("recurrence", "daily")
    if recurrence == "none":
        # Only fires on its startDate, or on the next day for the morning half
        # of an overnight window (isOneTimeEventDate).
        if not _is_one_time_event_date(schedule, local_date_str):
            return False
        if start_date:
            # A one-time overnight window is [startTime@startDate,
            # endTime@startDate+1): on startDate only the evening half matches,
            # on the next day only the morning half (evaluator.ts case 'none').
            s_min = parse_time_to_minutes(schedule["startTime"])
            e_min = parse_time_to_minutes(schedule["endTime"])
            if e_min <= s_min:
                if start_date == local_date_str:
                    if now_minutes < s_min:
                        return False
                elif now_minutes >= e_min:
                    return False
    elif recurrence == "daily":
        pass  # Always active within date range
    elif recurrence in ("weekly", "custom"):
        weekdays = schedule.get("weekdays") or []
        if weekdays and not any(d % 7 == local_weekday for d in weekdays):
            return False

    # ── Time window ───────────────────────────────────────────────────────────
    start_minutes = parse_time_to_minutes(schedule["startTime"])
    end_minutes = parse_time_to_minutes(schedule["endTime"])

    if end_minutes <= start_minutes:
        # Overnight wrap: [start, 24:00) ∪ [00:00, end)
        # e.g. start=23:00 end=07:00 → active at 23:30 (>=1380) or 02:00 (<420)
        return now_minutes >= start_minutes or now_minutes < end_minutes

    return now_minutes >= start_minutes and now_minutes < end_minutes


# ─────────────────────────── EvaluatorDecision ───────────────────────────────


@dataclass
class EvaluatorDecision:
    """Result of evaluate_event.

    action     : 'activate' | 'update' | 'deactivate' | 'hold' | 'skip'
                 'update' is a write while the event stays active (battery
                 maintenance's grid fallback, and its hand-back at SOC 99);
                 the scheduler dispatches it like a transition.
    commands   : list[tuple[str, dict]] — (command_name, payload) to dispatch
    new_state  : updated executionState dict (always a deep copy)
    skip_reason: non-None only when action == 'skip'
    maintenance_run: 'completed' | 'incomplete' | None — a battery
                 maintenance run that ended with this decision, which the
                 scheduler records once the decision's state is kept
                 (``BatteryMaintenanceStore.async_record_run``).
    """

    action: str
    commands: list
    new_state: dict
    skip_reason: str | None = None
    maintenance_run: str | None = None


# ──────────────────────── Constants (derive-grid-present.ts) ─────────────────

_VOLTAGE_DOWN_V = 30.0
_FREQ_DOWN_HZ = 30.0
_POWER_NEAR_ZERO_W = 50.0
_RELAY_GLITCH_MIN_V = 180.0
_RELAY_GLITCH_MIN_POWER_W = 200.0

# gen-force-decision.ts
_GEN_FORCE_START_SUSTAIN_MIN = 1  # minutes

# Condition types that require cloud data — NEVER evaluated locally
_CLOUD_CONDITION_TYPES: frozenset[str] = frozenset(
    {
        "forecast_today",
        "forecast_tomorrow",
        "dam_price",
        "scheduled_outage",
        # The region's emergency-outage flag, from the cloud's outage document.
        "emergency_outage",
    }
)


# ─────────────────── Grid presence (derive-grid-present.ts) ──────────────────


def _derive_grid_present(reading: dict) -> bool | None:
    """Port of deriveGridPresent. Returns True / False / None."""
    relay = reading.get("gridRelayClosed")
    if relay is True:
        return True

    raw = reading.get("phaseVoltages")
    phase_voltages: list[float] = [
        float(v)
        for v in (raw if isinstance(raw, list) else [])
        if isinstance(v, (int, float)) and math.isfinite(float(v))
    ]
    if not phase_voltages:
        gv = reading.get("gridVoltage")
        if isinstance(gv, (int, float)) and math.isfinite(float(gv)):
            phase_voltages = [float(gv)]

    has_voltage = bool(phase_voltages)

    freq = reading.get("gridFrequency")
    has_freq = isinstance(freq, (int, float)) and math.isfinite(float(freq))

    pwr = reading.get("gridPower")
    has_power = isinstance(pwr, (int, float)) and math.isfinite(float(pwr))

    if relay is False:
        volts_healthy = has_voltage and all(v >= _RELAY_GLITCH_MIN_V for v in phase_voltages)
        power_flowing = has_power and abs(float(pwr)) >= _RELAY_GLITCH_MIN_POWER_W  # type: ignore[arg-type]
        if not (volts_healthy and power_flowing):
            return False
        # else: relay bit contradicted by physics → fall through

    if not has_voltage and not has_freq:
        return None

    volts_down = has_voltage and all(v < _VOLTAGE_DOWN_V for v in phase_voltages)
    freq_down = has_freq and float(freq) < _FREQ_DOWN_HZ  # type: ignore[arg-type]
    power_near_zero = has_power and abs(float(pwr)) < _POWER_NEAR_ZERO_W  # type: ignore[arg-type]

    if freq_down and volts_down:
        return False
    if volts_down and power_near_zero:
        return False
    # An Anern SPI (D-3743) reports no grid power. It has a flag for the mains.
    if volts_down and reading.get("mainsPresent") is False:
        return False
    return not (freq_down and power_near_zero)


# ─────────────────── Timestamp helpers ───────────────────────────────────────


# The grid verdict ingest stored for the reading, with the last relay read
# carried forward and the first "down" debounced (`ingestGridPresent` in the
# cloud's evaluator.ts). The scheduler sets it; a rule judges the grid by it
# rather than by the raw sample (svitgrid D-2792, the cloud's D-2771).
INGEST_GRID_PRESENT_KEY = "ingestGridPresent"


def _reading_grid_present(reading: dict) -> bool | None:
    """`readingGridPresent`: the ingest's verdict, else derived from `reading`."""
    verdict = reading.get(INGEST_GRID_PRESENT_KEY)
    if isinstance(verdict, bool):
        return verdict
    return _derive_grid_present(reading)


def _iso_to_ms(value: str | float | int | None) -> float | None:
    """Convert an ISO-8601 string or epoch-ms number to epoch milliseconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.timestamp() * 1000.0
    except (ValueError, TypeError):
        return None


def _now_ms(now_utc: datetime) -> float:
    return now_utc.timestamp() * 1000.0


def _local_hour(now_utc: datetime, tz: str) -> int:
    return now_utc.astimezone(ZoneInfo(tz)).hour


def _local_total_minutes(now_utc: datetime, tz: str) -> int:
    local = now_utc.astimezone(ZoneInfo(tz))
    return local.hour * 60 + local.minute


def _time_to_packed_hhmm(hhmm: str) -> int:
    """'10:45' → 1045 (matches timeToPackedHHMM in evaluator.ts)."""
    h, m = hhmm.split(":")
    return int(h) * 100 + int(m)


# ─────────────────── Gen-force decision (gen-force-decision.ts) ──────────────


def _parse_hm(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def _in_quiet_hours(now_local_min: int, start: str | None, end: str | None) -> bool:
    if not start or not end:
        return False
    s, e = _parse_hm(start), _parse_hm(end)
    if s == e:
        return False
    if s < e:
        return s <= now_local_min < e
    return now_local_min >= s or now_local_min < e


def _decide_gen_force(
    now_ms: float,
    now_local_min: int,
    signals: dict,
    config: dict,
    state: dict,
) -> dict:
    """Port of decideGenForce (gen-force-decision.ts).

    requireScheduledOutage is stripped before this function is called;
    outageHourNow is always False here.
    """
    require_grid_down = bool(config.get("requireGridDown"))
    grid_gated = require_grid_down  # requireScheduledOutage already filtered
    grid_present = signals.get("gridPresent")

    grid_permitted = True if not grid_gated else require_grid_down and grid_present is False

    soc = float(signals.get("batterySoc", 100))
    soc_start = config.get("startSocPercent")
    soc_demand = True if soc_start is None else soc <= float(soc_start)
    activation_desired = grid_permitted and soc_demand

    quiet = _in_quiet_hours(
        now_local_min, config.get("quietHoursStart"), config.get("quietHoursEnd")
    )
    crit_soc = config.get("quietHoursCriticalOverrideSoc")
    crit_override = crit_soc is not None and soc <= float(crit_soc)
    quiet_blocked = quiet and not crit_override

    rest_min = float(config.get("minRestMinutes") or 0)
    last_deact_ms = _iso_to_ms(state.get("lastDeactivatedAt"))
    rest_ok = last_deact_ms is None or (now_ms - last_deact_ms) >= rest_min * 60_000.0

    status = state.get("status", "idle")

    if status == "active":
        soc_target = config.get("targetSocPercent")
        stop_on_grid = bool(config.get("stopOnGridRestored"))
        stop_reason: str | None = None
        if soc_target is not None and soc >= float(soc_target):
            stop_reason = "target_soc"
        elif stop_on_grid and grid_present is True:
            stop_reason = "grid_restored"
        if stop_reason is None:
            return {"action": "none", "reason": "running"}
        run_min = float(config.get("minRunMinutes") or 0)
        last_act_ms = _iso_to_ms(state.get("lastActivatedAt"))
        min_run_ok = last_act_ms is None or (now_ms - last_act_ms) >= run_min * 60_000.0
        if not min_run_ok:
            return {"action": "none", "reason": "min_run"}
        return {"action": "deactivate", "reason": stop_reason}

    if status == "pending_condition":
        if not activation_desired or quiet_blocked:
            return {"action": "clear_sustain", "reason": "condition_lost"}
        cms_ms = _iso_to_ms(state.get("conditionMetSince"))
        if cms_ms is not None and (now_ms - cms_ms) >= _GEN_FORCE_START_SUSTAIN_MIN * 60_000.0:
            reason = (
                "low_soc"
                if (soc_demand and soc_start is not None)
                else ("grid_unavailable" if grid_gated else "scheduled")
            )
            return {"action": "activate", "reason": reason}
        return {"action": "none", "reason": "sustaining"}

    # idle
    if not activation_desired:
        return {"action": "none", "reason": "no_demand"}
    if quiet_blocked:
        return {"action": "none", "reason": "quiet_hours"}
    if not rest_ok:
        return {"action": "none", "reason": "min_rest"}
    return {"action": "start_sustain", "reason": "start_condition"}


# ─────────────────── Custom conditions (custom-event-decision.ts) ─────────────


def _usable_grid_voltages(reading: dict) -> list[float]:
    """Port of usableGridVoltages: finite phase voltages above 0, else gridVoltage."""

    def usable(v) -> bool:
        return (
            isinstance(v, int | float)
            and not isinstance(v, bool)
            and math.isfinite(float(v))
            and float(v) > 0
        )

    raw = reading.get("phaseVoltages")
    phases = [float(v) for v in (raw if isinstance(raw, list) else []) if usable(v)]
    if phases:
        return phases
    gv = reading.get("gridVoltage")
    return [float(gv)] if usable(gv) else []


# Conditions that read the reading's numbers. A rule holding one of them does
# nothing on a reading older than _STALE_READING_MS (evaluator.ts
# hasReadingDependentCondition): acting on a stale SOC risks a false start.
_READING_CONDITION_TYPES = frozenset(
    {
        "battery_soc",
        "pv_power",
        "load_power",
        "grid",
        "grid_voltage",
        "reading_value",
        "inverter_temperature",
    }
)
_STALE_READING_MS = 15 * 60_000.0

# The window outside which an inverter temperature is not a measurement
# (INVERTER_TEMPERATURE_MIN_C / _MAX_C, custom-event-decision.ts). Several
# register maps report -100 or a raw sentinel when no sensor answers.
_INVERTER_TEMPERATURE_MIN_C = -40.0
_INVERTER_TEMPERATURE_MAX_C = 120.0

# The household's battery temperature, which the island scheduler adds to the
# reading it passes for an event with a `bms_temperature` condition
# (bms_temperature.bms_temperature_from_states). It is not a reading field.
BMS_TEMPERATURE_KEY = "bmsTemperatureC"

# The Zigbee devices a rule's conditions name, as signals keyed by device id
# (``zigbee_devices.zigbee_signal_from_doc``). The island scheduler adds them
# to the reading it passes for an event with a Zigbee condition (svitgrid
# D-2161). It is not a reading field.
ZIGBEE_SIGNALS_KEY = "zigbeeSignals"

# The four Zigbee condition types, and the signal value each numeric one reads
# (custom-event-decision.ts).
ZIGBEE_CONDITION_TYPES = frozenset(
    {"zigbee_temperature", "zigbee_humidity", "zigbee_socket_power", "zigbee_socket_on"}
)
_ZIGBEE_NUMERIC = {
    "zigbee_temperature": ("temperatureC", "thresholdC", "releaseThresholdC"),
    "zigbee_humidity": ("humidityPct", "thresholdPct", "releaseThresholdPct"),
    "zigbee_socket_power": ("powerW", "thresholdW", "releaseThresholdW"),
}


def _finite_or_none(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v) if math.isfinite(v) else None


def is_quick_override(event: dict) -> bool:
    """A one-time Charge now or Use battery now event from the app."""
    schedule = event.get("schedule")
    return (
        event.get("source") == "quick_override"
        and event.get("mode") in ("battery_charge", "use_battery")
        and isinstance(schedule, dict)
        and schedule.get("recurrence") == "none"
    )


def quick_reading_ready(event: dict, snapshot: dict, now_utc: datetime) -> bool:
    """A new override needs a recent sample, and a charge needs a battery level."""
    reading = snapshot["payload"]
    if not fresh_inverter_reading(
        {"timestamp": reading.get("timestamp", snapshot.get("ts"))}, now_utc
    ):
        return False
    soc = _finite_or_none(reading.get("batterySoc"))
    return event.get("mode") != "battery_charge" or (soc is not None and 0 <= soc <= 100)


def fresh_inverter_reading(reading: dict, now_utc: datetime) -> bool:
    """Use the cloud reading window, allowing five minutes of clock skew."""
    try:
        ts = _iso_to_ms(reading.get("timestamp"))
    except (OverflowError, OSError):
        return False
    return ts is not None and -5 * 60_000 <= _now_ms(now_utc) - ts <= _STALE_READING_MS


def _measurement_deferred(
    conditions: list, reading: dict, now_utc: datetime, *, renewal: bool = False
) -> bool:
    measured = {
        c.get("type") for c in conditions if isinstance(c, dict) and isinstance(c.get("type"), str)
    } & _READING_CONDITION_TYPES
    if not measured:
        return False
    # Legacy SOC, load, PV and voltage events can start without a timestamp.
    # Extending a timed write always requires a current measurement.
    if (
        not renewal
        and "timestamp" not in reading
        and not measured.intersection({"grid", "reading_value", "inverter_temperature"})
    ):
        return False
    return not fresh_inverter_reading(reading, now_utc)


def plausible_inverter_temperature(v) -> float | None:
    """Port of plausibleInverterTemperatureC: None when missing or outside -40..120."""
    t = _finite_or_none(v)
    if t is None or t < _INVERTER_TEMPERATURE_MIN_C or t > _INVERTER_TEMPERATURE_MAX_C:
        return None
    return t


def _numeric_holds(
    op: str,
    value: float,
    on_threshold: float,
    release_threshold: float | None,
    held: bool,
) -> bool:
    rel = release_threshold if release_threshold is not None else on_threshold
    if op == "lte":
        return value <= rel if held else value <= on_threshold
    # gte
    return value >= rel if held else value >= on_threshold


def _one_holds(condition: dict, signals: dict, held: bool) -> bool:
    ctype = condition.get("type")
    if ctype == "reading_value":
        if not valid_metric_condition(condition):
            return False
        value = signals["readingValues"].get(condition["metric"])
        return value is not None and _numeric_holds(
            condition["op"], value, condition["threshold"], condition.get("releaseThreshold"), held
        )
    if ctype == "battery_soc":
        soc = signals.get("batterySoc")
        if soc is None:
            return False
        return _numeric_holds(
            condition["op"],
            float(soc),
            float(condition["threshold"]),
            condition.get("releaseThreshold"),
            held,
        )
    if ctype == "pv_power":
        return _numeric_holds(
            condition["op"],
            float(signals.get("pvPowerW", 0)),
            float(condition["thresholdW"]),
            condition.get("releaseThresholdW"),
            held,
        )
    if ctype == "load_power":
        # SolaX, Megarevo and Huawei never report load. Read as 0 W, `<= N`
        # would hold forever and `>= N` never (#1562, custom-event-decision.ts).
        load = signals.get("loadPowerW")
        if load is None:
            return False
        return _numeric_holds(
            condition["op"],
            float(load),
            float(condition["thresholdW"]),
            condition.get("releaseThresholdW"),
            held,
        )
    if ctype == "grid":
        gp = signals.get("gridPresent")
        if gp is None:
            return False
        return bool(gp) if condition.get("state") == "up" else not bool(gp)
    if ctype == "grid_voltage":
        # A sag reads the lowest usable phase, a surge the highest. Silence is
        # not a sag, and it never clears a latch: with no usable voltage the
        # condition keeps its previous state (custom-event-decision.ts).
        op = condition["op"]
        v = signals.get("gridVoltageMinV" if op == "lte" else "gridVoltageMaxV")
        if v is None:
            return held
        return _numeric_holds(
            op,
            float(v),
            float(condition["thresholdV"]),
            condition.get("releaseThresholdV"),
            held,
        )
    if ctype in ("inverter_temperature", "bms_temperature"):
        # Unknown is not met, so an active rule releases, like Zigbee and
        # unlike grid_voltage (#1326 decisions).
        v = signals.get(
            "inverterTemperatureC" if ctype == "inverter_temperature" else "bmsTemperatureC"
        )
        if v is None:
            return False
        return _numeric_holds(
            condition["op"],
            float(v),
            float(condition["thresholdC"]),
            condition.get("releaseThresholdC"),
            held,
        )
    if ctype in ZIGBEE_CONDITION_TYPES:
        # Unknown is not met, even while held: a sensor that stops reporting
        # must not keep a heater on its last reading (zigbeeValue).
        device = (signals.get(ZIGBEE_SIGNALS_KEY) or {}).get(condition.get("deviceId")) or {}
        if ctype == "zigbee_socket_on":
            on = device.get("on")
            return isinstance(on, bool) and on == condition.get("on")
        key, on_key, release_key = _ZIGBEE_NUMERIC[ctype]
        v = _finite_or_none(device.get(key))
        if v is None:
            return False
        return _numeric_holds(
            condition["op"], v, float(condition[on_key]), condition.get(release_key), held
        )
    # Cloud-only types are pre-filtered; an unrecognised type must be fail-closed
    # so a future cloud condition type not yet listed in _CLOUD_CONDITION_TYPES
    # does NOT accidentally pass the guard and always-activate.
    return False


def _evaluate_conditions(
    conditions: list, signals: dict, held: bool, active_event: dict | None = None
) -> bool:
    """An active run can have a different end point from its start condition."""
    event = active_event or {}
    outage = event.get("templateId") == OUTAGE_ESSENTIALS_TEMPLATE_ID
    actions = (event.get("config") or {}).get("customActions") or []
    target = next(
        (
            a.get("socTarget")
            for a in actions
            if a.get("type") == "tou_slots" and a.get("gridChargeEnabled") is True
        ),
        None,
    )

    def holds(condition: dict) -> bool:
        kind = condition.get("type")
        if outage and kind == "grid" and condition.get("state") == "down":
            # The outage starts the run. Battery recovery hands the sockets back.
            return True
        if active_event and kind == "battery_soc" and condition.get("op") == "lte":
            soc = signals.get("batterySoc")
            release = condition.get("releaseThreshold")
            threshold = condition["threshold"]
            if outage:
                stop = release if release is not None else min(100, threshold + 10)
                return soc is None or not math.isfinite(float(soc)) or float(soc) < stop
            if release is None and isinstance(target, (int, float)) and threshold < target <= 100:
                return soc is not None and float(soc) < target
        return _one_holds(condition, signals, held)

    return all(holds(c) for c in conditions)


def _decide_custom_event(
    now_ms: float,
    conditions: list,
    signals: dict,
    sustain_minutes: float,
    state: dict,
    event: dict | None = None,
) -> dict:
    """Port of decideCustomEvent (custom-event-decision.ts).

    state must contain:
      status           : 'idle' | 'pending_condition' | 'active'
      conditionMetSince: ISO string or epoch ms or None
      conditionLostSince: ISO string or epoch ms or None
    """
    sustain_ms = max(0.0, sustain_minutes) * 60_000.0
    status = state.get("status", "idle")
    held = status in ("active", "pending_condition")
    conditions_hold = _evaluate_conditions(
        conditions, signals, held, event if status == "active" else None
    )

    if status == "idle":
        if conditions_hold:
            return {"action": "start_sustain", "reason": "conditions_met"}
        return {"action": "none", "reason": "conditions_not_met"}

    if status == "pending_condition":
        if not conditions_hold:
            return {"action": "clear_sustain", "reason": "conditions_lost_before_activation"}
        # Use nowMs as sentinel when conditionMetSince is absent (sustain=0 → immediate)
        cms_ms = _iso_to_ms(state.get("conditionMetSince")) or now_ms
        if now_ms - cms_ms >= sustain_ms:
            return {"action": "activate", "reason": "sustained"}
        return {"action": "none", "reason": "sustaining"}

    # active
    if conditions_hold:
        return {"action": "none", "reason": "conditions_still_met"}
    # Release hysteresis. A rule can have its own wait before the end, which
    # lets it start at once without ending at once (svitgrid D-2700).
    own = ((event or {}).get("config") or {}).get("releaseSustainMinutes")
    release_ms = sustain_ms if own is None else max(0.0, float(own)) * 60_000.0
    lost_ms = _iso_to_ms(state.get("conditionLostSince")) or now_ms
    if now_ms - lost_ms >= release_ms:
        return {"action": "deactivate", "reason": "conditions_released"}
    return {"action": "none", "reason": "release_sustaining"}


# ─────────────────── What an event writes, and its restore ───────────────────


# The restore of a battery charge, as the cloud sends it: the six-slot table the
# activation's set_battery_charge pre-read (the ACK's ``prevSlots``), which
# WriteExecutor writes back slot by slot on the set_battery_charge recipe.
RESTORE_CHARGE = "restore_battery_charge"

# ``lastCommandError.reason`` for a restore with no captured prior value. The
# app words it as "could not read the inverter's settings".
_NO_PRIOR_REASON = "prev_read_failed"

# The execution-state key that keeps a register's prior value, by the command
# that writes the register. The scheduler fills them from the activation's
# ACKs (event_scheduler_loop.capture_priors): every one is read from the
# inverter by the write itself, never defaulted. The keys are the cloud's
# (CalendarEventDoc.executionState); the solar-sell bit keeps the key it had
# for battery maintenance in every mode.
COMMAND_PRIOR_KEYS = {
    "set_work_mode": "previousWorkMode",
    "set_grid_charge_toggle": "previousTimerEnabled",
    "set_solar_sell": "maintenancePriorSolarSell",
    "set_sell_power_cap": "previousSellPowerCapW",
    "set_gen_force": "previousGenForce",
    "set_gen_port_mode": "previousGenPortMode",
    "set_energy_pattern": "previousEnergyPattern",
    "set_battery_charge_current": "previousBatteryChargeCurrentA",
    "set_battery_charge": "prevSlots",
}
PRIOR_KEYS = tuple(dict.fromkeys(COMMAND_PRIOR_KEYS.values()))

# The restore of each prior value. The sell cap uses the API's restore command,
# which WriteExecutor does not clamp to the set limit (#52); the slot table is
# written back whole.
_RESTORES = {
    "previousWorkMode": lambda v: ("set_work_mode", {"workMode": v}),
    "previousTimerEnabled": lambda v: ("set_grid_charge_toggle", {"gridChargeEnabled": bool(v)}),
    "maintenancePriorSolarSell": lambda v: ("set_solar_sell", {"solarSell": 1 if v else 0}),
    "previousSellPowerCapW": lambda v: ("restore_sell_power_cap", {"sellPowerCapW": v}),
    "previousGenForce": lambda v: ("set_gen_force", {"on": bool(v)}),
    "previousGenPortMode": lambda v: ("set_gen_port_mode", {"genPortMode": v}),
    "previousEnergyPattern": lambda v: ("set_energy_pattern", {"energyPattern": v}),
    "previousBatteryChargeCurrentA": lambda v: (
        "restore_battery_charge_current",
        {"batteryChargeCurrentA": v},
    ),
    "prevSlots": lambda v: (RESTORE_CHARGE, {"prevSlots": v}),
}

# Marks an event whose restore already ran inside its window: smart sell's PV
# release and the sell floor. Its priors stay for a re-activation in the same
# window, as the cloud keeps its snapshot, but nothing of it is on the inverter.
RELEASED_KEY = "restoredInWindow"

# Per-run markers a window end clears, so the next run starts fresh. The API's
# window-end reset clears the same maintenance markers.
_RUN_KEYS = (
    "completed",
    "gridFallbackFired",
    "belowMinSoc",
    "sellGridCharge",
    "salePausedSlots",
    "salePauseModel",
    RELEASED_KEY,
)

# Execution-state key of an event the app cancelled while it held a register
# (event_scheduler_loop.REMOVAL_KEY). Its restore is pending: it hands nothing
# back to another event.
_REMOVAL_KEY = "pendingRemoval"

# sunset-restore-guard.ts (#576): restoring Selling First (work mode 0) with
# less PV than this sells the battery at full power. The guard writes Zero
# Export To Load (1) instead, which works with or without a CT.
_SELLING_FIRST = 0
_ZERO_EXPORT_TO_LOAD = 1
_SELLING_FIRST_PV_FLOOR_W = 500


@dataclass(frozen=True)
class _Write:
    """One register an active event holds.

    ``key`` is the execution-state key of the register's prior value (None
    for a legacy custom command the island does not know). ``restore`` is a
    fixed restore that needs no prior: generator force ends with the port
    off, as in the API, and a legacy custom action may carry its own.
    """

    key: str | None
    command: str
    payload: dict
    restore: tuple[str, dict] | None = None
    sunset_guard: bool = False


def _charge_payload(config: dict, schedule: dict, target_soc, grid: bool) -> dict:
    payload: dict = {
        "gridChargeEnabled": grid,
        "gridChargeSoc": target_soc,
        "slotIndex": 0,
        "disableOtherSlots": True,
        "slotStart": _time_to_packed_hhmm(schedule.get("startTime", "00:00")),
        "slotEnd": _time_to_packed_hhmm(schedule.get("endTime", "23:59")),
    }
    # powerLimit only when the event sets one, and no chargeVoltage: the same
    # payload the API builds (buildBatteryChargePayload). The island knows no
    # battery chemistry or cell count, which is the API's chargeVoltage-0
    # case, so both registers keep the user's own values (write_compute skips
    # an absent field).
    power_limit = config.get("chargePowerLimitW")
    if power_limit is not None:
        payload["powerLimit"] = power_limit
    return payload


def _sell_writes(config: dict) -> list[_Write]:
    """sell_to_grid's writes, as activateSellToGrid sends them: Selling First,
    then the sell cap when the event sets one, then the TOU master off when
    ``disableTouDuringEvent`` is set."""
    writes = [_Write("previousWorkMode", "set_work_mode", {"workMode": 0}, sunset_guard=True)]
    cap = config.get("sellPowerCapW")
    if isinstance(cap, int | float) and not isinstance(cap, bool) and cap >= 0:
        writes.append(_Write("previousSellPowerCapW", "set_sell_power_cap", {"sellPowerCapW": cap}))
    if config.get("disableTouDuringEvent") is True:
        writes.append(
            _Write("previousTimerEnabled", "set_grid_charge_toggle", {"gridChargeEnabled": False})
        )
    return writes


# The app's custom action types (custom_action.dart, the API's
# CustomActionSchema) the island can write, and their payloads, as the API's
# buildActivatePayload builds them.
_CUSTOM_ACTIONS = {
    "work_mode": ("set_work_mode", lambda a: {"workMode": a["value"]}),
    "solar_sell": ("set_solar_sell", lambda a: {"solarSell": a["value"]}),
    "sell_power_cap": ("set_sell_power_cap", lambda a: {"sellPowerCapW": a["valueW"]}),
    "grid_charge_toggle": ("set_grid_charge_toggle", lambda a: {"gridChargeEnabled": a["enabled"]}),
    "gen_force": ("set_gen_force", lambda a: {"on": a["on"]}),
    "gen_port_mode": ("set_gen_port_mode", lambda a: {"genPortMode": a["value"]}),
    "energy_pattern": ("set_energy_pattern", lambda a: {"energyPattern": a["value"]}),
    "battery_charge_current": (
        "set_battery_charge_current",
        lambda a: {"batteryChargeCurrentA": a["currentA"]},
    ),
}


# The custom action that caps the battery charge current (Max A Charge).
_CHARGE_CAP_ACTION = "battery_charge_current"

# The cap's prior key, and the restore sent when no prior is stored: the host
# writes the prior its guard holds (restore_battery_charge_current {}).
_CHARGE_CAP_PRIOR_KEY = COMMAND_PRIOR_KEYS["set_battery_charge_current"]
_CHARGE_CAP_BARE_RESTORE = ("restore_battery_charge_current", {})

# executionState.skipReason while a planned charge holds a cap off (the API's
# BCC_CHARGE_INTENT_SKIP).
CHARGE_INTENT_SKIP = "charge_intent_active"

# The calendar modes that charge the battery on purpose (the API's
# CHARGE_INTENT_MODES). Quick overrides are battery_charge events.
# The island also runs the legacy ``battery_maintenance`` mode, whose grid
# fallback charges the battery; the cloud has no such mode.
_CHARGE_INTENT_MODES = frozenset(
    {"battery_charge", "battery_maintenance_charge", "battery_maintenance"}
)


def _has_charge_cap(event: dict) -> bool:
    if event.get("mode") != "custom":
        return False
    actions = (event.get("config") or {}).get("customActions") or []
    return any(isinstance(a, dict) and a.get("type") == _CHARGE_CAP_ACTION for a in actions)


def _charge_intent_active(events, inverter_id: str | None, self_id: str | None) -> bool:
    """Whether a planned charge is running on *inverter_id* (chargeIntentActive).

    An active ``battery_charge`` or ``battery_maintenance_charge`` event, or an
    active custom event carrying a ``grid_charge_current`` action. A cap stands
    down for it whatever the owner's priority order says, because the register
    families do not overlap and the contention rules never see the conflict.
    Plain TOU slots are not a charge intent: the cap blocks them by design.
    """
    for e in events or ():
        if e.get("id") == self_id or e.get("inverterId") != inverter_id:
            continue
        if (e.get("executionState") or {}).get("status") != "active":
            continue
        mode = e.get("mode")
        if mode in _CHARGE_INTENT_MODES:
            return True
        if mode == "custom":
            actions = (e.get("config") or {}).get("customActions")
            if isinstance(actions, list) and any(
                isinstance(a, dict) and a.get("type") == "grid_charge_current" for a in actions
            ):
                return True
    return False


def _charge_cap_action(event: dict) -> dict | None:
    for a in (event.get("config") or {}).get("customActions") or []:
        if isinstance(a, dict) and a.get("type") == _CHARGE_CAP_ACTION:
            return a
    return None


# executionState key: the charge step a running rule is on, by action type.
CHARGE_STEPS_KEY = "chargeSteps"

# How far below a step's level the battery falls before the rule goes back to it.
_STEP_BACK_SOC = 2


def _charge_step_for(steps: list[dict], soc, held) -> int:
    """The step for a battery level (the API's chargeStepFor, D-4318)."""
    last = len(steps) - 1
    start = held if isinstance(held, int) and 0 <= held <= last else None
    if not isinstance(soc, int | float) or isinstance(soc, bool):
        if start is not None:
            return start
        return min(range(len(steps)), key=lambda i: steps[i]["currentA"])
    at = start or 0
    while at < last and soc >= steps[at]["upToSoc"] + 1:
        at += 1
    while at > 0 and soc <= steps[at - 1]["upToSoc"] - _STEP_BACK_SOC:
        at -= 1
    return at


def _at_charge_step(event: dict, reading: dict, exec_state: dict) -> tuple[dict, int | None]:
    """The event with the cap's ``currentA`` of its present step, and that step.
    The event itself and None when its cap has no steps."""
    action = _charge_cap_action(event)
    steps = action.get("steps") if action else None
    if not isinstance(steps, list) or not steps:
        return event, None
    held = None
    if exec_state.get("status") == "active":
        held = (exec_state.get(CHARGE_STEPS_KEY) or {}).get(_CHARGE_CAP_ACTION)
    try:
        at = _charge_step_for(steps, (reading or {}).get("batterySoc"), held)
        amps = steps[at]["currentA"]
    except (KeyError, TypeError):
        # Damaged steps: the rule runs at its one current.
        return event, None
    config = event.get("config") or {}
    actions = [
        {**a, "currentA": amps} if a is action else a for a in config.get("customActions") or []
    ]
    return {**event, "config": {**config, "customActions": actions}}, at


def _charge_step_change(
    event: dict, reading: dict, exec_state: dict, model_id, now_ms: float, new_state: dict, step
) -> EvaluatorDecision | None:
    """The cap's set for a new step, in the run that is active. The host keeps
    the owner's value that it read at the first set."""
    if step is None or (exec_state.get(CHARGE_STEPS_KEY) or {}).get(_CHARGE_CAP_ACTION) == step:
        return None
    payload = _charge_cap_set_payload(_charge_cap_action(event), model_id, reading, now_ms)
    _record_charge_cap_deadline(new_state, payload["revertAtMs"])
    new_state[CHARGE_STEPS_KEY] = {_CHARGE_CAP_ACTION: step}
    return EvaluatorDecision(
        action="update",
        commands=[("set_battery_charge_current", payload)],
        new_state=new_state,
    )


def _charge_cap_set_payload(action: dict, model_id, reading: dict, now_ms: float) -> dict:
    """The API's bccSetPayload: the rule's amps held to the model's and the
    BMS's limits, and a revert deadline 6 h out."""
    return {
        "batteryChargeCurrentA": battery_charge_current_target_a(
            action["currentA"], model_id, (reading or {}).get("bmsChargeCurrentLimit")
        ),
        "revertAtMs": bcc_revert_at_ms(now_ms),
    }


def _record_charge_cap_deadline(state: dict, revert_at_ms: int) -> None:
    snapshot = dict(state.get(CUSTOM_SNAPSHOT_KEY) or {})
    snapshot[BCC_REVERT_AT_KEY] = revert_at_ms
    state[CUSTOM_SNAPSHOT_KEY] = snapshot


def _drop_charge_cap_deadline(state: dict) -> None:
    snapshot = state.get(CUSTOM_SNAPSHOT_KEY)
    if not isinstance(snapshot, dict) or BCC_REVERT_AT_KEY not in snapshot:
        return
    snapshot = {k: v for k, v in snapshot.items() if k != BCC_REVERT_AT_KEY}
    if snapshot:
        state[CUSTOM_SNAPSHOT_KEY] = snapshot
    else:
        state.pop(CUSTOM_SNAPSHOT_KEY, None)


def _with_charge_cap_set(
    commands: list, event: dict, reading: dict, model_id, now_ms: float, new_state: dict
) -> list:
    """*commands* with the cap's set carrying its capped target and deadline,
    which is recorded in ``customSnapshot`` as the API records it."""
    action = _charge_cap_action(event)
    out = []
    for name, payload in commands:
        if name == "set_battery_charge_current" and action is not None:
            try:
                payload = _charge_cap_set_payload(action, model_id, reading, now_ms)
            except KeyError:
                continue
            _record_charge_cap_deadline(new_state, payload["revertAtMs"])
        out.append((name, payload))
    return out


def _charge_cap_renewal(
    event: dict, reading: dict, exec_state: dict, model_id, now_ms: float, new_state: dict
) -> EvaluatorDecision | None:
    """renewBatteryChargeCurrent: an active cap sends its set again with a
    fresh deadline once less than 2 h of the last one remain, or none is
    recorded. The host skips the write (the register is at target) and its
    ACK keeps the held prior. The deadline is recorded with the update, so
    one renewal is in flight at a time."""
    snapshot = exec_state.get(CUSTOM_SNAPSHOT_KEY) or {}
    if not bcc_renewal_due(snapshot, now_ms):
        return None
    action = _charge_cap_action(event)
    if action is None or "currentA" not in action:
        return None
    payload = _charge_cap_set_payload(action, model_id, reading, now_ms)
    _record_charge_cap_deadline(new_state, payload["revertAtMs"])
    return EvaluatorDecision(
        action="update",
        commands=[("set_battery_charge_current", payload)],
        new_state=new_state,
    )


# skipReason and lastCommandError reason of a cap on a model outside the 19.
UNSUPPORTED_MODEL = "unsupported_model"


def _refuse_charge_cap(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    others,
    model_id,
) -> EvaluatorDecision:
    """A battery charge current rule on an inverter whose model is unknown or
    outside the 19 LV models: no set is sent, and a cap already active is
    restored. Recorded once in ``lastCommandError``, as an unsupported write
    is."""
    error = new_state.get("lastCommandError") or {}
    if error.get("reason") != UNSUPPORTED_MODEL:
        _LOGGER.warning(
            "Event %s: battery charge current is not supported on model %r; not applied",
            event.get("id"),
            model_id,
        )
        new_state["lastCommandError"] = {
            "command": "set_battery_charge_current",
            "reason": UNSUPPORTED_MODEL,
            "at": now_utc.isoformat(),
        }
    new_state["skipReason"] = UNSUPPORTED_MODEL
    if exec_state.get("status") == "active":
        commands, _missing = _restore_plan(event, exec_state, reading, others)
        new_state["status"] = "idle"
        new_state["conditionLostSince"] = None
        _drop_charge_cap_deadline(new_state)
        return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)
    if new_state.get("status") == "pending_condition":
        new_state["status"] = "idle"
        new_state.pop("conditionMetSince", None)
    return EvaluatorDecision(
        action="skip", commands=[], new_state=new_state, skip_reason=UNSUPPORTED_MODEL
    )


def _tou_slot_payload(action: dict) -> dict:
    """The API's single-slot ``tou_slots`` payload. Its whole-program form needs
    the cloud's settings mirror; the restore writes the six slots the write
    read, so the next slot's start this form moves is put back too."""
    payload: dict = {
        "slotIndex": action.get("slotIndex", 0),
        "gridChargeEnabled": action["gridChargeEnabled"],
        "gridChargeSoc": action["socTarget"],
        "powerLimit": action["powerW"],
    }
    if action.get("chargeVoltage") is not None:
        payload["chargeVoltage"] = action["chargeVoltage"]
    payload["slotStart"] = _time_to_packed_hhmm(action["startTime"])
    payload["slotEnd"] = _time_to_packed_hhmm(action["endTime"])
    payload["disableOtherSlots"] = False
    return payload


def _custom_write(action: dict) -> _Write | None:
    """One custom action as a write, in the app's shape or the legacy one.

    The legacy shape, ``{command, payload, restorePayload}``, keeps its own
    restore when it carries one. An action the island cannot write (a smart
    plug, an EV charger, a priority profile, or a register no recipe has) is
    skipped and logged.
    """
    command = action.get("command")
    if command:
        restore = action.get("restorePayload")
        return _Write(
            COMMAND_PRIOR_KEYS.get(command),
            command,
            dict(action.get("payload") or {}),
            (command, dict(restore)) if restore else None,
        )
    kind = action.get("type")
    if kind in ("priority_profile", "smart_device", "smart_device_except", "srne_schedule"):
        # Written through the box's priority profile, never a register; a
        # socket action is the scheduler's (socket_actions); the SRNE
        # schedule is _evaluate_srne_schedule's (svitgrid D-4094).
        return None
    try:
        if kind == "tou_slots":
            return _Write("prevSlots", "set_battery_charge", _tou_slot_payload(action))
        if kind in _CUSTOM_ACTIONS:
            name, build = _CUSTOM_ACTIONS[kind]
            return _Write(COMMAND_PRIOR_KEYS[name], name, build(action))
    except KeyError:
        _LOGGER.warning("Custom action %s is missing a field; skipped", action)
        return None
    _LOGGER.warning("Custom action type %r cannot be written by the island; skipped", kind)
    return None


def _event_writes(event: dict, exec_state: dict) -> list[_Write]:
    """The registers *event* writes while active, in activation order."""
    mode = event.get("mode", "")
    config = event.get("config") or {}
    schedule = event.get("schedule") or {}
    if mode == "battery_charge":
        source = config.get("chargeSource", "solar")
        grid = source in ("grid", "both", "solar_surplus_grid")
        payload = _charge_payload(config, schedule, config.get("targetSoc", 100), grid)
        return [_Write("prevSlots", "set_battery_charge", payload)]
    if mode == "sell_to_grid":
        writes = _sell_writes(config)
        if exec_state.get("salePausedSlots"):
            writes.append(
                _Write(
                    "prevSlots", "set_battery_charge", {"prevSlots": exec_state["salePausedSlots"]}
                )
            )
        return writes
    if mode == "use_battery":
        return [
            _Write("previousWorkMode", "set_work_mode", {"workMode": 2}, sunset_guard=True),
            _Write("previousTimerEnabled", "set_grid_charge_toggle", {"gridChargeEnabled": False}),
        ]
    if mode == "gen_force":
        # The API ends a generator force with the port off, not a prior value.
        return [
            _Write(
                "previousGenForce", "set_gen_force", {"on": True}, ("set_gen_force", {"on": False})
            )
        ]
    if mode in _MAINTENANCE_MODES:
        writes = [_Write("maintenancePriorSolarSell", "set_solar_sell", {"solarSell": 0})]
        if exec_state.get("gridFallbackFired"):
            payload = _charge_payload(config, schedule, 100, True)
            writes.append(_Write("prevSlots", "set_battery_charge", payload))
        return writes
    if mode == "custom":
        writes = (_custom_write(a) for a in config.get("customActions") or [])
        return [w for w in writes if w is not None]
    return []


def has_landed_writes(exec_state: dict) -> bool:
    """Return True when a write of this event's run is still on the inverter.

    True for an active event, and for one whose activation failed partway:
    the scheduler keeps the prior value of every write that landed. False
    once the restore ran inside the window (``restoredInWindow``).
    """
    if exec_state.get(RELEASED_KEY):
        return False
    return (
        exec_state.get("status") == "active"
        or any(exec_state.get(k) is not None for k in PRIOR_KEYS)
        or pp.is_held(exec_state.get(pp.PREV_KEY))
    )


def _started_at(state: dict) -> float:
    """When an event's run started, for ordering the events that hold one
    setting. A start that was not recorded counts as the latest (the cloud's
    rule in smg-grid-chain.ts)."""
    at = _iso_to_ms(state.get(LAST_ACTIVATED_KEY))
    return math.inf if at is None else at


def _holds(state: dict, keys) -> bool:
    """Whether an event's run still holds the setting its prior *keys* name."""
    if state.get(RELEASED_KEY) or state.get(_REMOVAL_KEY):
        return False
    return all(state.get(k) is not None for k in keys)


def _holder(key: str | None, others) -> _Write | None:
    """Another event's write of the register *key* names, while it holds it.

    Two events overlap on one register: the one that ends hands the register
    back to the one still running, rather than to the owner's value. The API
    skips the restore when another sell_to_grid event is active
    (deactivateSellToGrid); writing the other event's value also covers two
    modes that write different values to one register.

    With several holders, the one that started last wins: its value is the
    one on the inverter, and an earlier one's would undo it for the rest of
    its window. The owner's value is safe either way: each holder took it from
    the event that held the register when it started
    (``event_scheduler_loop.capture_priors``), and the last one to end writes
    it back.
    """
    if key is None:
        return None
    best: _Write | None = None
    best_at = -math.inf
    for other in others or ():
        state = other.get("executionState") or {}
        if not _holds(state, (key,)):
            continue
        at = _started_at(state)
        if best is not None and at <= best_at:
            continue
        for write in _event_writes(other, state):
            if write.key == key:
                best, best_at = write, at
                break
    return best


def _guard_sunset(work_mode, reading: dict | None):
    """resolveRestoreWorkMode: never restore Selling First with no sun."""
    pv = (reading or {}).get("pvPower")
    if (
        work_mode == _SELLING_FIRST
        and isinstance(pv, int | float)
        and not isinstance(pv, bool)
        and pv < _SELLING_FIRST_PV_FLOOR_W
    ):
        _LOGGER.warning(
            "Not restoring Selling First with %s W of PV: it would sell the battery; "
            "restoring Zero Export To Load",
            pv,
        )
        return _ZERO_EXPORT_TO_LOAD
    return work_mode


def _restore_plan(
    event: dict,
    exec_state: dict,
    reading: dict | None = None,
    others=(),
    landed_only: bool = False,
) -> tuple[list, list]:
    """Return ``(restore commands, restores that cannot run)`` for an event.

    Each restore writes back the value the activation read from the inverter.
    A restore whose value was never read cannot run, and is named in the
    second list instead: there is nothing true to write. The old defaults
    (work mode 2, TOU master on, solar sell off, SOC 0 over the event's window
    in slot 1) overwrote whatever the owner had set.

    *landed_only* is the restore of an activation that failed partway: only
    the writes that landed (their prior is held) are put back, and a write
    that never landed is not reported. A register another event in *others*
    still holds is handed back to that event's value instead.
    """
    if landed_only and exec_state.get(RELEASED_KEY):
        return [], []
    commands: list = []
    missing: list = []
    writes = _event_writes(event, exec_state)
    # A prior held for a register the event's config no longer writes (the
    # owner edited the event while it ran) is still our write on the inverter.
    covered = {w.key for w in writes}
    writes += [
        _Write(key, _RESTORES[key](None)[0], {})
        for key in PRIOR_KEYS
        if key not in covered and exec_state.get(key) is not None
    ]
    for write in writes:
        holder = _holder(write.key, others)
        if holder is not None:
            commands.append((holder.command, dict(holder.payload)))
            continue
        prior = exec_state.get(write.key) if write.key else None
        if write.restore is not None:
            if not landed_only or prior is not None:
                commands.append((write.restore[0], dict(write.restore[1])))
            continue
        if write.key is None:
            continue
        if prior is None and write.key == _CHARGE_CAP_PRIOR_KEY:
            # The cloud's restore always goes out, value or not: the host's
            # guard holds the prior a failed set recorded, and writes it.
            commands.append(_CHARGE_CAP_BARE_RESTORE)
            continue
        if prior is None or (write.key == "prevSlots" and not prior):
            if not landed_only:
                missing.append(_RESTORES[write.key](None)[0])
            continue
        if write.sunset_guard:
            prior = _guard_sunset(prior, reading)
        commands.append(_RESTORES[write.key](prior))
    return commands, missing


def _restore_commands(event: dict, exec_state: dict) -> list:
    """Return the restore (de-activation) command list for the given mode."""
    return _restore_plan(event, exec_state)[0]


def unrestorable_command(event: dict, exec_state: dict) -> str | None:
    """Return the first restore that cannot run for want of a prior value, or None."""
    missing = _restore_plan(event, exec_state)[1]
    return missing[0] if missing else None


def _report_missing(event: dict, state: dict, missing: list, now_utc: datetime) -> None:
    """Record restores with no prior value in ``lastCommandError``, the field the
    app shows on the event. Retrying could not make a value up, so none is set."""
    if not missing:
        return
    _LOGGER.warning(
        "Event %s: %s not written back — the inverter's prior value was never read, "
        "so the inverter keeps the event's setting",
        event.get("id"),
        ", ".join(missing),
    )
    state["lastCommandError"] = {
        "command": missing[0],
        "reason": _NO_PRIOR_REASON,
        "at": now_utc.isoformat(),
    }


def _drop_run_state(state: dict) -> None:
    # lastActivatedAt stays: with lastDeactivatedAt it is the history the app
    # shows for a true island, which keeps no run records.
    for key in (
        "conditionMetSince",
        "conditionLostSince",
        *PRIOR_KEYS,
        *_RUN_KEYS,
    ):
        state.pop(key, None)


# A run's priority-profile keys, dropped by its restore. The owner's values
# (priorityProfilePrev) go with it: they are back on the inverter.
_PRIORITY_RUN_KEYS = (pp.PREV_KEY, pp.APPLY_CMD_ID_KEY, pp.REVERT_AT_KEY, pp.CONTROLLED_KEY)


def _priority_controlled(exec_state: dict) -> bool:
    """A run that went through apply_priority_profile ends with
    restore_priority_profile, never a Deye restore."""
    return exec_state.get(pp.CONTROLLED_KEY) is True or pp.is_held(exec_state.get(pp.PREV_KEY))


def _priority_restore_plan(exec_state: dict, landed_only: bool = False) -> tuple[list, list]:
    """The priority-profile restore: the owner's values the apply's ack held.

    With no held ``prev`` (the apply never acked one) nothing is sent: a
    restore without ``prev`` has nothing true to write back.
    """
    prev = exec_state.get(pp.PREV_KEY)
    if pp.is_held(prev):
        return [(pp.RESTORE_COMMAND, pp.priority_restore_payload(prev, exec_state))], []
    return [], ([] if landed_only else [pp.RESTORE_COMMAND])


def restore_decision(
    event: dict,
    exec_state: dict,
    now_utc: datetime,
    reading: dict | None = None,
    others=(),
) -> tuple[list, dict]:
    """Return ``(restore commands, idle state)`` for ending an event.

    Used by the window end and by a cancel (delete or disable) from the app,
    so both put back the same values. An active event restores every write
    and reports, in ``lastCommandError``, a restore with no captured prior
    value. An event whose activation failed partway restores the writes that
    landed. *reading* feeds the sunset guard; *others* are the inverter's
    other events, whose held registers are handed back to them.

    An Anenji catalogue rule and an SRNE schedule take the same restore as at
    their window end (svitgrid D-4324): a cancel sent nothing for them before.
    """
    landed_only = exec_state.get("status") != "active"
    if _priority_controlled(exec_state):
        commands, missing = _priority_restore_plan(exec_state, landed_only)
    elif srne_schedule_held(exec_state) is not None:
        commands, missing = _srne_restore(event, exec_state).commands, []
    elif CUSTOM_SNAPSHOT_KEY in exec_state and needs_settings(event):
        commands, missing = _threshold_restore_plan(event, exec_state)
    elif _smg_run(event, exec_state):
        commands, missing = _smg_restore_plan(event, exec_state, others, landed_only)
    else:
        commands, missing = _restore_plan(event, exec_state, reading, others, landed_only)
    new_state = copy.deepcopy(exec_state)
    for key in (
        *_PRIORITY_RUN_KEYS,
        CUSTOM_SNAPSHOT_KEY,
        *SMG_PRIOR_KEYS,
        SRNE_SCHEDULE_KEY,
        SRNE_DEADLINE_KEY,
    ):
        new_state.pop(key, None)
    new_state["status"] = "idle"
    _drop_run_state(new_state)
    new_state[LAST_DEACTIVATED_KEY] = now_utc.isoformat()
    _report_missing(event, new_state, missing, now_utc)
    return commands, new_state


# ─────────────────── Main entry point ────────────────────────────────────────


# The island cannot run an event that needs cloud data: day planning, and any
# event that waits on a forecast, a day-ahead price or a scheduled outage. Such
# a skip is recorded on the event as `executionState.skippedReason`, which
# `GET /api/svitgrid/events` returns and the app shows as «Не працює без
# хмарної копії» (true-island contract, 2026-10-15).
SKIPPED_REASON_KEY = "skippedReason"
NEEDS_CLOUD = "needs_cloud"

# When the event last went active and last let go (the API's keys).
LAST_ACTIVATED_KEY = "lastActivatedAt"
LAST_DEACTIVATED_KEY = "lastDeactivatedAt"
_NEEDS_CLOUD_SKIPS: frozenset[str] = frozenset(
    {
        "cloud_only_mode",
        "requires_scheduled_outage",
        "cloud_only_condition",
        "cloud_only_threshold",
    }
)

# Config fields that gate an event on the forecast or the day-ahead price, in
# any mode: sell_to_grid's minForecastKwh and price floor, battery_charge's
# forecastThresholdKwh and price ceiling.
_CLOUD_THRESHOLD_FIELDS = (
    "minForecastKwh",
    "forecastThresholdKwh",
    "damPriceMinUahKwh",
    "damPriceMaxUahKwh",
)


def _cloud_skip_reason(event: dict) -> str | None:
    """Why the island cannot run *event* without cloud-only inputs, or None.

    Mirrors the app's cloudInputOf (cloud_dependency.dart), whose stricter
    list wins (owner, 2026-10-15): an event that waits for a forecast or a
    price is skipped, never run without its threshold. The shared vectors in
    tests/fixtures/needs_cloud_vectors.json keep the two in step.
    """
    config = event.get("config") or {}
    if event.get("mode") == "day_planning":
        return "cloud_only_mode"
    conditions = config.get("customConditions") or []
    if any(isinstance(c, dict) and c.get("type") in _CLOUD_CONDITION_TYPES for c in conditions):
        return "cloud_only_condition"
    if any(config.get(field) is not None for field in _CLOUD_THRESHOLD_FIELDS):
        return "cloud_only_threshold"
    if config.get("requireScheduledOutage") is True:
        return "requires_scheduled_outage"
    return None


def needs_cloud(event: dict) -> bool:
    """True when the island cannot run *event* without cloud-only inputs.

    The same test evaluate_event skips on, so the scheduler can say so for an
    event it has no reading to evaluate against yet.
    """
    return _cloud_skip_reason(event) is not None


# skip_reason, and lastCommandError.reason, of an event on an edge inverter
# whose brand the island cannot write yet (EdgeBoxExecutor's word for it).
UNSUPPORTED_FIELD = "unsupported_field"

# Custom actions that drive a smart plug or an EV charger, not the inverter.
_DEVICE_ACTION_TYPES = frozenset({"smart_device", "smart_device_except", "ev_charger"})

# The box's command for a custom action only a non-Deye brand has.
_BRAND_ACTION_COMMANDS = {
    "priority_profile": "apply_priority_profile",
    "pi30_thresholds": "set_pi30_thresholds",
    "must_thresholds": "set_must_thresholds",
}


def _unsupported_command(
    event: dict, exec_state: dict, kind: str, model_id: str | None = None
) -> str | None:
    """The inverter write *event* needs that an inverter of *kind* cannot get
    from the island, or None when the event writes nothing to the inverter.

    The Deye family is written, and a priority-profile brand's profile modes
    and rules (``_evaluate_priority``) and its own threshold rules
    (``_evaluate_thresholds``). Anything else sends nothing rather than a
    partial payload.
    """
    if kind == "deye":
        # Max A Charge was measured on the LV family only: an HV Deye gets no
        # battery_charge_current, as the advert says (island_writes).
        if model_id not in BATTERY_CHARGE_CURRENT_CAPABLE_MODELS and _has_charge_cap(event):
            return _CUSTOM_ACTIONS[_CHARGE_CAP_ACTION][0]
        return None
    if event.get("mode") == "custom":
        for action in (event.get("config") or {}).get("customActions") or []:
            kind_ = action.get("type") if isinstance(action, dict) else None
            if kind_ in _DEVICE_ACTION_TYPES:
                continue
            if kind_ in _BRAND_ACTION_COMMANDS:
                return _BRAND_ACTION_COMMANDS[kind_]
            command = action.get("command") if isinstance(action, dict) else None
            return command or (_CUSTOM_ACTIONS.get(kind_) or (kind_,))[0]
        return None
    writes = _event_writes(event, exec_state)
    if not writes:
        return None
    if kind == "priority" and profile_for_mode(event.get("mode", "")):
        return "apply_priority_profile"
    return writes[0].command


def _unsupported(event: dict, exec_state: dict, command: str, now_utc: datetime):
    """Skip an event the island cannot write, recorded once in lastCommandError.

    No command is dispatched, so the scheduler has nothing to retry; the
    error keeps the time it was first recorded.
    """
    state = copy.deepcopy(exec_state)
    error = state.get("lastCommandError") or {}
    if error.get("reason") != UNSUPPORTED_FIELD or error.get("command") != command:
        state["lastCommandError"] = {
            "command": command,
            "reason": UNSUPPORTED_FIELD,
            "at": now_utc.isoformat(),
        }
    return EvaluatorDecision(
        action="skip", commands=[], new_state=state, skip_reason=UNSUPPORTED_FIELD
    )


def evaluate_event(
    event: dict,
    reading: dict,
    exec_state: dict,
    now_utc: datetime,
    tz: str,
    others=(),
    inverter: dict | None = None,
    settings: dict | None = None,
    model_id: str | None = None,
    socket_control: bool = False,
    maintenance: dict | None = None,
) -> EvaluatorDecision:
    """Evaluate a calendar event; see `_evaluate_event`.

    Records `skippedReason: "needs_cloud"` on the new state of an event
    skipped for cloud-only inputs, and clears it from any other.

    *inverter* is the brand of an inverter on an adopted edge box
    (``brand_commands.edge_inverter``: ``modelId``, ``transport``,
    ``protocolId``), or None for one the integration writes itself, which is
    evaluated as before. An event that would write to an edge inverter whose
    brand the island cannot write yet is skipped with ``unsupported_field``.
    A priority-profile mode or rule on a PI30, MUST, LuxPower SNA, SMG II or
    SRNE runs through ``_evaluate_priority``, and a PI30 or MUST threshold
    rule through ``_evaluate_thresholds``.

    *settings* is the edge settings snapshot the box posted for the inverter
    (``settings_sync.find_edge_settings_snapshot``): a threshold rule reads
    the owner's voltages from it when it activates.

    *model_id* is the model of an inverter the integration writes itself
    (its harvest config). A battery charge current cap holds its target to
    the model's limit (``battery_charge_current_target_a``); an edge box's
    inverter takes its model from *inverter*.

    *socket_control* is True on an island that switches Zigbee sockets (an
    adopted edge box). The ``lower_consumption`` and ``consume_from_sun``
    modes then run as the cloud's do, and the scheduler switches their
    sockets (svitgrid D-2159); without it they never act, as before.
    *maintenance* is the inverter's battery maintenance settings the app sent
    (``battery_maintenance.BatteryMaintenanceStore.settings``), or None. A
    ``battery_maintenance_charge`` event runs the cloud's due check on them
    (``_maintenance_gate``); with none, a recurring one is held.
    """
    if model_id is None and inverter is not None:
        model_id = inverter.get("modelId")
    decision = None
    if _cloud_skip_reason(event) is None and _runs_on_srne_schedule(event, model_id):
        # The add-on writes it itself, or relays it to the adopted Edge board.
        decision = _evaluate_srne_schedule(
            event, reading, exec_state, now_utc, tz, others, settings
        )
    elif inverter is not None and _cloud_skip_reason(event) is None:
        kind = brand_kind(inverter, settings)
        protocol = priority_profile_protocol(
            inverter.get("modelId"), inverter.get("transport"), inverter.get("protocolId")
        )
        if kind == "priority" and _runs_on_priority_profile(event):
            decision = _evaluate_priority(
                event, reading, exec_state, now_utc, tz, others, protocol, maintenance
            )
        elif kind == "priority" and _runs_on_thresholds(event, protocol):
            decision = _evaluate_thresholds(event, reading, exec_state, now_utc, tz, settings)
        else:
            command = _unsupported_command(event, exec_state, kind, inverter.get("modelId"))
            if command is not None:
                return _unsupported(event, exec_state, command, now_utc)
    if (
        decision is None
        and inverter is None
        and _cloud_skip_reason(event) is None
        and _runs_on_smg_rules(event, model_id)
    ):
        decision = _evaluate_smg_rules(event, reading, exec_state, now_utc, tz, others)
    if decision is None:
        decision = _evaluate_event(
            event, reading, exec_state, now_utc, tz, others, model_id, socket_control, maintenance
        )
    state = {k: v for k, v in decision.new_state.items() if k != SKIPPED_REASON_KEY}
    if decision.action == "skip" and decision.skip_reason in _NEEDS_CLOUD_SKIPS:
        state[SKIPPED_REASON_KEY] = NEEDS_CLOUD
    elif (
        decision.action == "skip"
        and event.get("mode") == MAINTENANCE_MODE
        and decision.skip_reason in MAINTENANCE_GAP_SKIPS
    ):
        # The app keeps its maintenance warning while this is set.
        state[SKIPPED_REASON_KEY] = decision.skip_reason
    # The run's times, which the app shows as the event's history on a true
    # island. The scheduler keeps this state only when the dispatch succeeds.
    if decision.action == "activate":
        state[LAST_ACTIVATED_KEY] = now_utc.isoformat()
    elif decision.action == "deactivate":
        state[LAST_DEACTIVATED_KEY] = now_utc.isoformat()
    decision.new_state = state
    return decision


def _evaluate_event(
    event: dict,
    reading: dict,
    exec_state: dict,
    now_utc: datetime,
    tz: str,
    others=(),
    model_id: str | None = None,
    socket_control: bool = False,
    maintenance: dict | None = None,
) -> EvaluatorDecision:
    """Evaluate a calendar event against a live reading.

    Returns EvaluatorDecision with action, commands, new_state, skip_reason.

    Cloud-only modes / conditions are NEVER evaluated — they return skip with
    an explicit reason so the scheduler can surface the reason to the user.

    *others* are the inverter's other events. A restore hands a register one
    of them still holds back to that event (see ``_holder``).

    An event that is not active but still has writes on the inverter (an
    activation that failed partway) puts them back as soon as it stops trying
    to activate: at window end, or in-window when its condition goes.
    """
    mode = event.get("mode", "")

    # ── Cloud-only inputs: day planning, a forecast, a price, an outage ───────
    cloud_reason = _cloud_skip_reason(event)
    if cloud_reason is not None:
        return EvaluatorDecision(
            action="skip",
            commands=[],
            new_state=dict(exec_state),
            skip_reason=cloud_reason,
        )

    # ── A rule an in-window event pauses (rule-pause.ts) ──────────────────────
    if _is_custom_rule(event):
        pauser = _pauser(event, exec_state, others, now_utc, tz)
        if pauser is not None:
            return _pause_rule(event, reading, exec_state, pauser, now_utc, others)
        if PAUSED_BY_KEY in exec_state:
            exec_state = {k: v for k, v in exec_state.items() if k != PAUSED_BY_KEY}

    # ── Window check ──────────────────────────────────────────────────────────
    schedule = event.get("schedule") or {}
    in_window = is_event_in_window(schedule, now_utc, tz)
    new_state = copy.deepcopy(exec_state)
    if _paused_by(new_state.get("skipReason")):
        new_state.pop("skipReason", None)

    if in_window and not _is_rule(event):
        blocked = _blocked_by_rule(event, exec_state, new_state, others)
        if blocked is not None:
            return blocked

    if not in_window:
        current_status = exec_state.get("status", "idle")
        if has_landed_writes(exec_state):
            restore_cmds, new_state = restore_decision(event, exec_state, now_utc, reading, others)
            return EvaluatorDecision(
                action="deactivate",
                commands=restore_cmds,
                new_state=new_state,
                maintenance_run=_maintenance_window_end(event, exec_state),
            )
        if current_status == "pending_condition":
            new_state["status"] = "idle"
            new_state.pop("conditionMetSince", None)
        # Nothing of this run is at the inverter to restore. Priors kept for a
        # re-activation would otherwise outlive the window and stand in for
        # the next run's own reading.
        for key in (*PRIOR_KEYS, *_RUN_KEYS):
            new_state.pop(key, None)
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    # ── In-window: per-mode evaluation ────────────────────────────────────────
    if socket_control and mode in _SOCKET_MODE_EVALUATORS:
        decision = _SOCKET_MODE_EVALUATORS[mode](event, reading, exec_state, new_state, now_utc)
    else:
        decision = _eval_mode(
            mode, event, reading, exec_state, new_state, now_utc, tz, others, model_id, maintenance
        )
    if decision.action == "activate":
        decision.new_state.pop(RELEASED_KEY, None)
        return decision
    if decision.action == "deactivate" and not decision.new_state.get(RELEASED_KEY):
        # The run's writes are restored: its priors must not pose as writes
        # still on the inverter, nor as the next run's own reading.
        for key in PRIOR_KEYS:
            decision.new_state.pop(key, None)
        return decision
    if (
        decision.action in ("hold", "skip")
        and exec_state.get("status") != "active"
        and decision.new_state.get("status") != "active"
        and has_landed_writes(exec_state)
    ):
        return _undo_partial(event, reading, exec_state, decision.new_state, others)
    return decision


# ─────────────────── Rule vs windowed event (rule-pause.ts, priority.ts) ─────

# The id of the windowed event a rule stands down for (the API's key).
PAUSED_BY_KEY = "pausedBy"
# skipReason of a windowed event that stands down for a rule the owner placed
# above it (the API's value).
_PAUSED_BY_EVENT = "paused_by_event:"


def _paused_by(skip_reason) -> bool:
    return isinstance(skip_reason, str) and skip_reason.startswith(_PAUSED_BY_EVENT)


def _is_rule(event: dict) -> bool:
    return (event.get("schedule") or {}).get("recurrence") == "always"


def _is_custom_rule(event: dict) -> bool:
    return event.get("mode") == "custom" and _is_rule(event)


def _rank(event: dict) -> tuple[float, int]:
    """priority.ts arbitrationRank: the owner's slot, then 0 for a windowed
    event and 1 for a rule. A slot that is not a non-negative integer is
    unplaced, below every placed automation."""
    raw = event.get("sortOrder")
    slot = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else math.inf
    return (slot, 1 if _is_rule(event) else 0)


def _outranks(a: dict, b: dict) -> bool:
    """priority.ts outranks: strictly higher priority."""
    return _rank(a) < _rank(b)


def _registers(event: dict, state: dict) -> set[str]:
    """The registers *event* writes, by the key of their prior value. Two
    events share a register family on the island when they share one."""
    return {w.key for w in _event_writes(event, state) if w.key}


def _live(other: dict) -> bool:
    state = other.get("executionState") or {}
    return other.get("enabled", True) is not False and not state.get(_REMOVAL_KEY)


def _pauser(rule: dict, state: dict, others, now_utc: datetime, tz: str) -> dict | None:
    """The windowed event that holds *rule* off, or None.

    One that shares a register with the rule, is enabled and runnable here,
    is active or in its window, and that the owner has not placed below the
    rule (pauserStillLive, rulesToPause).
    """
    mine = _registers(rule, state)
    if not mine:
        return None
    for other in others or ():
        if _is_rule(other) or not _live(other) or needs_cloud(other):
            continue
        if _outranks(rule, other):
            continue
        other_state = other.get("executionState") or {}
        if not mine & _registers(other, other_state):
            continue
        if other_state.get("status") == "active" or is_event_in_window(
            other.get("schedule") or {}, now_utc, tz
        ):
            return other
    return None


def _pause_rule(
    rule: dict, reading: dict, exec_state: dict, pauser: dict, now_utc: datetime, others
) -> EvaluatorDecision:
    """Stand *rule* down for *pauser*: restore what it holds, then stay idle."""
    new_state = copy.deepcopy(exec_state)
    new_state[PAUSED_BY_KEY] = pauser.get("id")
    new_state["status"] = "idle"
    new_state.pop("conditionMetSince", None)
    new_state.pop("conditionLostSince", None)
    if not has_landed_writes(exec_state):
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    landed_only = exec_state.get("status") != "active"
    commands, missing = _restore_plan(rule, exec_state, reading, others, landed_only)
    for key in PRIOR_KEYS:
        new_state.pop(key, None)
    new_state.pop(RELEASED_KEY, None)
    _drop_charge_cap_deadline(new_state)
    _report_missing(rule, new_state, missing, now_utc)
    _LOGGER.info("Rule %s: paused by event %s", rule.get("id"), pauser.get("id"))
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


def _blocked_by_rule(
    event: dict, exec_state: dict, new_state: dict, others
) -> EvaluatorDecision | None:
    """Hold a windowed *event* that a rule still keeps from its register.

    A rule the owner placed above the event keeps the register: the event
    stands down with skipReason ``paused_by_event:<rule id>``. A rule the
    event outranks is paused by it (``_pauser``), and the event waits until
    the rule's restore has run, so it reads the owner's value, not the rule's.
    """
    if exec_state.get("status") == "active" or has_landed_writes(exec_state):
        return None
    mine = _registers(event, exec_state)
    if not mine:
        return None
    waiting = False
    for other in others or ():
        if not _is_custom_rule(other) or not _live(other):
            continue
        other_state = other.get("executionState") or {}
        holds = other_state.get("status") in ("active", "pending_condition")
        if not mine & _registers(other, other_state):
            continue
        if holds and not _outranks(event, other):
            new_state["status"] = "idle"
            new_state.pop("conditionMetSince", None)
            new_state["skipReason"] = f"{_PAUSED_BY_EVENT}{other.get('id')}"
            return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
        if has_landed_writes(other_state):
            waiting = True
    if waiting:
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    return None


def _undo_partial(
    event: dict, reading: dict, exec_state: dict, new_state: dict, others
) -> EvaluatorDecision:
    """Put back the writes of an activation that failed partway.

    The event no longer wants to activate (its condition went, or the sell
    floor holds it off), so the writes that landed would otherwise stay on the
    inverter with nothing left to restore them.
    """
    commands, _missing = _restore_plan(event, exec_state, reading, others, landed_only=True)
    for key in PRIOR_KEYS:
        new_state.pop(key, None)
    _drop_charge_cap_deadline(new_state)
    _LOGGER.info(
        "Event %s: activation failed partway; putting back what landed (%s)",
        event.get("id"),
        ", ".join(c[0] for c in commands) or "nothing",
    )
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


def _eval_mode(
    mode: str,
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    tz: str,
    others=(),
    model_id: str | None = None,
    maintenance: dict | None = None,
) -> EvaluatorDecision:
    if mode == "battery_charge":
        return _eval_battery_charge(event, reading, exec_state, new_state, now_utc)
    if mode == "sell_to_grid":
        return _eval_sell_to_grid(event, reading, exec_state, new_state, now_utc, others)
    if mode == "lower_consumption":
        return _eval_lower_consumption(event, reading, exec_state, new_state, now_utc)
    if mode == "consume_from_sun":
        return _eval_consume_from_sun(event, reading, exec_state, new_state, now_utc)
    if mode == "battery_maintenance":
        return _eval_battery_maintenance(event, reading, exec_state, new_state, now_utc, tz, others)
    if mode == MAINTENANCE_MODE:
        return _eval_maintenance_charge(
            event, reading, exec_state, new_state, now_utc, tz, others, model_id, maintenance
        )
    if mode == "use_battery":
        return _eval_use_battery(event, exec_state, new_state, now_utc)
    if mode == "gen_force":
        return _eval_gen_force(event, reading, exec_state, new_state, now_utc, tz)
    if mode == "custom":
        return _eval_custom(event, reading, exec_state, new_state, now_utc, others, model_id)
    # Unknown mode → hold
    return EvaluatorDecision(action="hold", commands=[], new_state=new_state)


# ─────────────────── battery_charge ──────────────────────────────────────────


def _eval_battery_charge(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
) -> EvaluatorDecision:
    """In-window → activate set_battery_charge once; hold when already active.

    An event with a forecast or price gate is skipped as needing the cloud.
    """
    if exec_state.get("status") == "active":
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    new_state["status"] = "active"
    new_state["lastActivatedAt"] = now_utc.isoformat()
    return EvaluatorDecision(
        action="activate",
        commands=_activation_commands(event, exec_state),
        new_state=new_state,
    )


def _activation_commands(event: dict, exec_state: dict) -> list:
    # A sale retries against the latest settings in sale_charge.prepare. The
    # earlier pause belongs to the restore plan, never to a new activation.
    if event.get("mode") == "sell_to_grid":
        return [(w.command, dict(w.payload)) for w in _sell_writes(event.get("config") or {})]
    return [(w.command, dict(w.payload)) for w in _event_writes(event, exec_state)]


# ─────────────────── sell_to_grid ────────────────────────────────────────────


def _eval_sell_to_grid(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    others=(),
) -> EvaluatorDecision:
    """Simple mode: activate once. An event gated on the forecast or a price
    never gets here: it is skipped as needing the cloud.
    Smart mode: PV-power-gated with 2-min hysteresis on the OFF edge.

    Both stop at the battery floor ``minSocPercent`` and restore, and resume
    only when SOC is 5 points above it (evaluateSellToGrid, issue #717). The
    API's preferred floor behaviour, holding the battery with solar sell in a
    zero-export mode, is not ported: see ``_floor_check``.

    TS lines 2043-2348.
    """
    config = event.get("config") or {}
    sell_mode = config.get("sellMode", "simple")
    status = exec_state.get("status", "idle")
    now_ms = _now_ms(now_utc)

    floor = _floor_check(event, reading, exec_state, new_state, now_utc, others)
    if floor is not None:
        return floor

    def activate() -> EvaluatorDecision:
        # The prior values come from these writes' ACKs, which the scheduler
        # keeps; none is defaulted here.
        new_state["status"] = "active"
        new_state["lastActivatedAt"] = now_utc.isoformat()
        return EvaluatorDecision(
            action="activate",
            commands=_activation_commands(event, exec_state),
            new_state=new_state,
        )

    # ── Smart mode ────────────────────────────────────────────────────────────
    if sell_mode == "smart":
        pv_threshold = float(config.get("pvThresholdW", 500))
        pv_power = float(reading.get("pvPower") or 0)
        pv_above = pv_power >= pv_threshold

        if status == "idle":
            if not pv_above:
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
            new_state.pop("conditionMetSince", None)
            new_state.pop("conditionLostSince", None)
            return activate()

        if status == "active":
            if pv_above:
                # Clear any stale OFF timer
                new_state.pop("conditionLostSince", None)
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
            # PV dropped — start or continue 2-min hysteresis
            lost_str = exec_state.get("conditionLostSince")
            if not lost_str:
                new_state["conditionLostSince"] = now_utc.isoformat()
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
            lost_ms = _iso_to_ms(lost_str)
            if lost_ms is None or (now_ms - lost_ms) < 2 * 60_000.0:
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
            # Hysteresis elapsed → deactivate + restore the captured values.
            new_state.pop("conditionLostSince", None)
            new_state["conditionMetSince"] = None
            return _release_in_window(event, reading, exec_state, new_state, now_utc, others)

        # pending_condition: waiting for PV recovery + 2-min confirmation
        if status == "pending_condition":
            if not pv_above:
                new_state.pop("conditionMetSince", None)
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
            cms_str = exec_state.get("conditionMetSince")
            if not cms_str:
                new_state["conditionMetSince"] = now_utc.isoformat()
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
            cms_ms = _iso_to_ms(cms_str)
            if cms_ms is None or (now_ms - cms_ms) < 2 * 60_000.0:
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
            # Hysteresis met → re-activate
            new_state.pop("conditionMetSince", None)
            return activate()

        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    # ── Simple mode (a forecast or price gate is skipped as needs_cloud) ──────
    if status == "active":
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    return activate()


def _release_in_window(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    others,
) -> EvaluatorDecision:
    """Restore an active sale inside its window and wait in pending_condition.

    The captured values stay for a re-activation in this window, as the cloud
    keeps its snapshot; ``restoredInWindow`` records that none of the event's
    writes is on the inverter any more.
    """
    commands, missing = _restore_plan(event, exec_state, reading, others)
    new_state["status"] = "pending_condition"
    new_state[RELEASED_KEY] = True
    _report_missing(event, new_state, missing, now_utc)
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


# evaluator.ts SELL_MIN_SOC_RESUME_HYSTERESIS_PERCENT: once selling stopped at
# the floor, SOC must climb this far above it before selling resumes.
_SELL_RESUME_HYSTERESIS = 5


def _floor_check(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    others,
) -> EvaluatorDecision | None:
    """The sell floor ``minSocPercent`` (issue #717), or None to sell on.

    At or below the floor an active sale is restored; below floor + 5 after
    that, no sale starts. This is the API's fallback, which it takes for a
    model it cannot tell to sell only the surplus. Its preferred hold (solar
    sell on, work mode zero-export, battery held at the floor) is not ported:
    the island cannot tell whether the executor writes the work mode with the
    solar-sell bit, and a hold that half-lands keeps selling the battery.
    """
    floor = (event.get("config") or {}).get("minSocPercent")
    soc = reading.get("batterySoc")
    if not isinstance(floor, int | float) or not isinstance(soc, int | float):
        return None
    was_held = exec_state.get("belowMinSoc") is True
    below = soc < floor + _SELL_RESUME_HYSTERESIS if was_held else soc <= floor
    if not below:
        if was_held:
            _LOGGER.info(
                "Event %s: battery back above the floor; selling may resume", event.get("id")
            )
            new_state["belowMinSoc"] = False
        return None
    new_state["belowMinSoc"] = True
    if exec_state.get("status") != "active":
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    _LOGGER.info(
        "Event %s: battery at %s %% reached the floor of %s %%; stopping the sale",
        event.get("id"),
        soc,
        floor,
    )
    new_state["conditionMetSince"] = None
    new_state.pop("conditionLostSince", None)
    return _release_in_window(event, reading, exec_state, new_state, now_utc, others)


# ─────────────────── lower_consumption ───────────────────────────────────────


def _eval_lower_consumption(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
) -> EvaluatorDecision:
    """batterySoc < socThreshold → would activate, but device-control actions
    (turn off smart loads) are outside the island WriteExecutor's capability.
    Returns skip:device_control_unavailable instead of a fake-activate with empty
    commands, so no spurious activate→deactivate lifecycle is created.

    The event will be hidden from the island event-creation UI in a later mobile
    task (consume_from_sun has the same deferral).

    TS lines 693-782.
    """
    config = event.get("config") or {}
    threshold = float(config.get("socThreshold", 30))
    status = exec_state.get("status", "idle")
    soc = float(reading.get("batterySoc", 100) or 100)
    soc_below = soc < threshold

    if soc_below and status != "active":
        # State stays idle — no spurious lifecycle
        return EvaluatorDecision(
            action="skip",
            commands=[],
            skip_reason="device_control_unavailable",
            new_state=new_state,
        )

    if not soc_below and status == "active":
        new_state["status"] = "idle"
        return EvaluatorDecision(action="deactivate", commands=[], new_state=new_state)

    return EvaluatorDecision(action="hold", commands=[], new_state=new_state)


# ─────────────────── consume_from_sun ────────────────────────────────────────


def _eval_consume_from_sun(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
) -> EvaluatorDecision:
    """PV + SOC threshold with minDurationMinutes hysteresis on both edges.

    When conditions are met and the sustain period elapses, this mode would
    activate smart-device controls (e.g. turn on high-load appliances) which
    are outside the island WriteExecutor's capability.  Returns
    skip:device_control_unavailable instead of a fake-activate with empty
    commands, so no spurious activate→deactivate lifecycle is created.

    The event will be hidden from the island event-creation UI in a later
    mobile task (lower_consumption has the same deferral).

    TS uses pvVoltage as ON gate (curtailment-proof); locally we use pvPower
    (available from HA sensors). The config field is solarFloorW / minPvThresholdW.
    TS lines 789-1039.
    """
    config = event.get("config") or {}
    soc_on = float(config.get("socOnThreshold", config.get("socMin", 95)))
    soc_off_raw = float(config.get("socOffThreshold", 80))
    soc_off = soc_off_raw if soc_off_raw < soc_on else soc_on - 10
    solar_floor = float(config.get("solarFloorW", config.get("minPvThresholdW", 500)))
    min_duration = float(config.get("minDurationMinutes", config.get("sustainMinutes", 5)))

    status = exec_state.get("status", "idle")
    now_ms = _now_ms(now_utc)
    soc = float(reading.get("batterySoc", 0) or 0)
    pv_power = float(reading.get("pvPower") or 0)
    battery_power = float(reading.get("batteryPower") or 0)

    # ON condition: SOC ≥ socOn AND PV ≥ solar_floor
    condition_met = soc >= soc_on and pv_power >= solar_floor

    if status == "idle":
        if condition_met:
            new_state["status"] = "pending_condition"
            new_state["conditionMetSince"] = now_utc.isoformat()
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    if status == "pending_condition":
        if not condition_met:
            new_state["status"] = "idle"
            new_state["conditionMetSince"] = None
            return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
        cms_ms = _iso_to_ms(exec_state.get("conditionMetSince"))
        elapsed_min = ((now_ms - cms_ms) / 60_000.0) if cms_ms is not None else 0.0
        if elapsed_min >= min_duration:
            # Reset to idle — device_control_unavailable, no spurious lifecycle
            new_state["status"] = "idle"
            new_state["conditionMetSince"] = None
            return EvaluatorDecision(
                action="skip",
                commands=[],
                skip_reason="device_control_unavailable",
                new_state=new_state,
            )
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    # active
    # OFF condition: SOC < socOff OR (pvPower < solar_floor AND battery discharging)
    battery_discharging = battery_power < -50.0
    off_condition = soc < soc_off or (pv_power < solar_floor and battery_discharging)

    if not off_condition:
        new_state.pop("conditionLostSince", None)
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    # OFF condition — start/continue hysteresis timer
    lost_str = exec_state.get("conditionLostSince")
    if not lost_str:
        new_state["conditionLostSince"] = now_utc.isoformat()
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    lost_ms = _iso_to_ms(lost_str)
    elapsed_min = ((now_ms - lost_ms) / 60_000.0) if lost_ms is not None else 0.0
    if elapsed_min < min_duration:
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    # Sustained → deactivate
    new_state["status"] = "idle"
    new_state["conditionMetSince"] = None
    new_state["conditionLostSince"] = None
    return EvaluatorDecision(action="deactivate", commands=[], new_state=new_state)


# ─────────────────── The two socket modes on an edge island (D-2159) ─────────
#
# The scheduler switches the sockets of each transition (socket_actions); these
# decide the transitions, as evaluateLowerConsumption and evaluateConsumeFromSun
# do. Neither writes the inverter, so the decisions carry no command.

# evaluateConsumeFromSun's ON gate: the panels' voltage, which a full battery
# does not curtail, unlike PV power.
_PV_VOLTAGE_FLOOR_V = 50.0
_PV_VOLTAGE_KEYS = ("pvVoltage1", "pvVoltage2", "pvVoltage3", "pvVoltage4")
# Input 2 of an Anern EVO-8200 or EVO-10200 is posted at night too, when it
# floats at 40 to 54 V, and its hosts take 90 V as sun. `pvChargePower` is only
# in a PI30 reading, and no other PI30 inverter posts `pvVoltage2`.
_ANERN_INPUT_2_FLOOR_V = 90.0


def _socket_ids(event: dict) -> list:
    ids = (event.get("config") or {}).get("smartDeviceIds") or []
    return [i for i in ids if isinstance(i, str) and i]


def _activate_sockets(new_state: dict, now_utc: datetime) -> EvaluatorDecision:
    new_state["status"] = "active"
    new_state["lastActivatedAt"] = now_utc.isoformat()
    new_state["conditionLostSince"] = None
    return EvaluatorDecision(action="activate", commands=[], new_state=new_state)


def _eval_lower_consumption_sockets(
    event: dict, reading: dict, exec_state: dict, new_state: dict, now_utc: datetime
) -> EvaluatorDecision:
    """SOC below ``socThreshold`` switches the sockets off; at or above it
    they go back on. A reading with no SOC changes nothing."""
    soc = _finite_or_none(reading.get("batterySoc"))
    if not _socket_ids(event) or soc is None:
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    threshold = float((event.get("config") or {}).get("socThreshold", 30))
    active = exec_state.get("status") == "active"
    if soc < threshold and not active:
        return _activate_sockets(new_state, now_utc)
    if soc >= threshold and active:
        new_state["status"] = "idle"
        return EvaluatorDecision(action="deactivate", commands=[], new_state=new_state)
    return EvaluatorDecision(action="hold", commands=[], new_state=new_state)


def _sun_is_up(reading: dict, solar_floor: float) -> bool:
    """The cloud's ON gate reads the panels' voltage. A reading that carries
    none falls back to PV power, as the island did before."""
    volts = {k: _finite_or_none(reading.get(k)) for k in _PV_VOLTAGE_KEYS}
    is_pi30 = _finite_or_none(reading.get("pvChargePower")) is not None
    if is_pi30 and (volts["pvVoltage2"] or 0) < _ANERN_INPUT_2_FLOOR_V:
        # Dark, and not unknown, when it was read.
        volts["pvVoltage2"] = volts["pvVoltage2"] and 0.0
    known = [v for v in volts.values() if v is not None]
    if known:
        return max(known) >= _PV_VOLTAGE_FLOOR_V
    return float(_finite_or_none(reading.get("pvPower")) or 0) >= solar_floor


def _eval_consume_from_sun_sockets(
    event: dict, reading: dict, exec_state: dict, new_state: dict, now_utc: datetime
) -> EvaluatorDecision:
    """A full battery and the sun up for ``minDurationMinutes`` switch the
    sockets on. SOC below ``socOffThreshold``, or PV below ``solarFloorW``
    while the battery discharges, for as long switches them off."""
    hold = EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    soc = _finite_or_none(reading.get("batterySoc"))
    if not _socket_ids(event) or soc is None:
        return hold
    config = event.get("config") or {}
    soc_on = float(config.get("socOnThreshold", 95))
    soc_off = float(config.get("socOffThreshold", 80))
    if soc_off >= soc_on:
        soc_off = soc_on - 10
    solar_floor = float(config.get("solarFloorW", 500))
    min_duration = float(config.get("minDurationMinutes", 5))
    now_ms = _now_ms(now_utc)
    status = exec_state.get("status", "idle")
    condition_met = soc >= soc_on and _sun_is_up(reading, solar_floor)

    if status == "idle":
        if condition_met:
            new_state["status"] = "pending_condition"
            new_state["conditionMetSince"] = now_utc.isoformat()
        return hold

    if status == "pending_condition":
        if not condition_met:
            new_state["status"] = "idle"
            new_state["conditionMetSince"] = None
            return hold
        since = _iso_to_ms(exec_state.get("conditionMetSince"))
        if since is not None and (now_ms - since) / 60_000 >= min_duration:
            return _activate_sockets(new_state, now_utc)
        return hold

    pv_power = float(_finite_or_none(reading.get("pvPower")) or 0)
    discharging = float(_finite_or_none(reading.get("batteryPower")) or 0) < -50
    if not (soc < soc_off or (pv_power < solar_floor and discharging)):
        new_state["conditionLostSince"] = None
        return hold
    lost = _iso_to_ms(exec_state.get("conditionLostSince"))
    if lost is None:
        new_state["conditionLostSince"] = now_utc.isoformat()
        return hold
    if (now_ms - lost) / 60_000 < min_duration:
        return hold
    new_state["status"] = "idle"
    new_state["conditionMetSince"] = None
    new_state["conditionLostSince"] = None
    return EvaluatorDecision(action="deactivate", commands=[], new_state=new_state)


_SOCKET_MODE_EVALUATORS = {
    "lower_consumption": _eval_lower_consumption_sockets,
    "consume_from_sun": _eval_consume_from_sun_sockets,
}


# ─────────────────── battery_maintenance ─────────────────────────────────────


def _eval_battery_maintenance(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    tz: str,
    others=(),
    fallback_hour: int | None = None,
) -> EvaluatorDecision:
    """Periodic full-charge cycle: the legacy body of the API's
    evaluateBatteryMaintenanceCharge (no fill/drain windows, no due-gate).

    - Activation writes set_solar_sell {solarSell: 0}. Its ACK reports the
      prior bit, which the scheduler keeps as ``maintenancePriorSolarSell``.
    - SOC >= 99 marks the run completed. A grid fallback already written is
      handed back at once (restore_battery_charge from the table its
      set_battery_charge read), as the API's endMaintenanceSlotHold does, and
      a completed run never re-arms it.
    - From gridFallbackHour (local) with SOC < 100, set_battery_charge to 100 %
      once per run. When that hour comes after activation, the write is an
      ``update``: the scheduler dispatches it while the event stays active.
      Before, it rode on a ``hold``, which the scheduler never dispatches.
    """
    config = event.get("config") or {}
    schedule = event.get("schedule") or {}
    if fallback_hour is None:
        fallback_hour = int(config.get("gridFallbackHour", 17))
    now_hour = _local_hour(now_utc, tz)
    soc = float(reading.get("batterySoc", 0) or 0)
    activating = exec_state.get("status", "idle") != "active"

    cmds: list = []
    if activating:
        cmds.append(("set_solar_sell", {"solarSell": 0}))
        new_state["status"] = "active"
        new_state["lastActivatedAt"] = now_utc.isoformat()

    if soc >= 99:
        new_state["completed"] = True
        if exec_state.get("gridFallbackFired"):
            holder = _holder("prevSlots", others)
            if holder is not None:
                cmds.append((holder.command, dict(holder.payload)))
            elif exec_state.get("prevSlots"):
                cmds.append((RESTORE_CHARGE, {"prevSlots": exec_state["prevSlots"]}))
            else:
                _report_missing(event, new_state, [RESTORE_CHARGE], now_utc)
            new_state.pop("gridFallbackFired", None)
            new_state.pop("prevSlots", None)
    elif (
        now_hour >= fallback_hour
        and not exec_state.get("completed")
        and not exec_state.get("gridFallbackFired")
    ):
        cmds.append(("set_battery_charge", _charge_payload(config, schedule, 100, True)))
        new_state["gridFallbackFired"] = True

    # The first reading at 99 % ends the run (stampMaintenanceLastRun).
    run = "completed" if soc >= 99 and not exec_state.get("completed") else None
    if activating:
        return EvaluatorDecision(
            action="activate", commands=cmds, new_state=new_state, maintenance_run=run
        )
    if cmds:
        return EvaluatorDecision(
            action="update", commands=cmds, new_state=new_state, maintenance_run=run
        )
    return EvaluatorDecision(action="hold", commands=[], new_state=new_state, maintenance_run=run)


# ─────────────────── battery_maintenance_charge (svitgrid D-2163) ────────────

# The cloud's mode, and the island's own legacy one, which writes the same.
MAINTENANCE_MODE = "battery_maintenance_charge"
_MAINTENANCE_MODES = frozenset({"battery_maintenance", MAINTENANCE_MODE})

# skip_reason values of a maintenance event the island holds.
MAINTENANCE_NOT_DUE = "maintenance_not_due"
MAINTENANCE_SETTINGS_MISSING = "maintenance_settings_missing"
MAINTENANCE_WINDOWS_UNSUPPORTED = "maintenance_windows_unsupported"
# The ones that mean the island cannot run the charge at all. Recorded as
# ``skippedReason``, which the app reads to keep its maintenance warning.
MAINTENANCE_GAP_SKIPS = frozenset(
    {MAINTENANCE_SETTINGS_MISSING, MAINTENANCE_WINDOWS_UNSUPPORTED, "unsupported_model"}
)


def _maintenance_skip(new_state: dict, reason: str) -> EvaluatorDecision:
    new_state["skipReason"] = reason
    return EvaluatorDecision(action="skip", commands=[], new_state=new_state, skip_reason=reason)


def _maintenance_gate(
    event: dict,
    exec_state: dict,
    new_state: dict,
    maintenance: dict | None,
    now_utc: datetime,
    tz: str,
) -> EvaluatorDecision | None:
    """The cloud's due gate (evaluateBatteryMaintenanceCharge), or None to run.

    A run already active is never gated again: its own completion stamps
    today's date, and the run holds to its window end. A run-now event
    (recurrence ``none``) is the owner's tap and always runs. Any other
    recurrence runs only when ``isMaintenanceDue`` says so, and is held when
    the app never sent the settings: without ``intervalDays`` a daily event
    would charge every day.
    """
    if exec_state.get("status") == "active":
        return None
    if (event.get("schedule") or {}).get("recurrence") == "none":
        return None
    if maintenance is None:
        return _maintenance_skip(new_state, MAINTENANCE_SETTINGS_MISSING)
    due = is_maintenance_due(
        enabled=maintenance.get("enabled") is True,
        interval_days=maintenance.get("intervalDays") or 0,
        last_run_at=maintenance.get("lastRunAt"),
        today=now_utc,
        forced_next_run_date=maintenance.get("forcedNextRunDate"),
        today_local_date_str=now_utc.astimezone(ZoneInfo(tz)).date().isoformat(),
    )
    if not due:
        return _maintenance_skip(new_state, MAINTENANCE_NOT_DUE)
    if new_state.get("skipReason") in (MAINTENANCE_NOT_DUE, *MAINTENANCE_GAP_SKIPS):
        new_state.pop("skipReason", None)
    return None


def _maintenance_fallback_hour(config: dict, maintenance: dict | None) -> int:
    """The event's gridFallbackHour, else deriveMaintenanceFallbackHour: a
    constant sunset of 19 less the offset in whole hours, clamped to 0-23."""
    hour = config.get("gridFallbackHour")
    if isinstance(hour, int | float) and not isinstance(hour, bool):
        return int(hour)
    offset = (maintenance or {}).get("gridFallbackOffsetMinutes")
    if isinstance(offset, bool) or not isinstance(offset, int | float):
        offset = 120
    return max(0, min(23, 19 - math.ceil(offset / 60)))


def _maintenance_window_end(event: dict, exec_state: dict) -> str | None:
    """``incomplete`` for a maintenance run its window ends before 99 %."""
    if event.get("mode") != MAINTENANCE_MODE or exec_state.get("completed"):
        return None
    held = exec_state.get("status") == "active" or pp.is_held(exec_state.get(pp.PREV_KEY))
    return "incomplete" if held else None


def _eval_maintenance_charge(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    tz: str,
    others,
    model_id: str | None,
    maintenance: dict | None,
) -> EvaluatorDecision:
    """battery_maintenance_charge on the register path (svitgrid D-2163).

    The cloud's legacy body: solar sell off for the run, a grid charge to
    100 % from the fallback hour, and the charge program handed back at 99 %
    (``_eval_battery_maintenance``), the window end restoring solar sell. Only
    on a model the cloud writes (DEYE_REGISTER_WRITABLE_MODELS). Settings with
    a fill window drive the cloud's fill/drain phase machine, which the
    island does not run, so such an event is held.
    """
    if exec_state.get("status") != "active":
        if model_id not in DEYE_REGISTER_WRITABLE_MODELS:
            return _maintenance_skip(new_state, UNSUPPORTED_MODEL)
        if maintenance is not None and maintenance.get("fillStartTime"):
            return _maintenance_skip(new_state, MAINTENANCE_WINDOWS_UNSUPPORTED)
    gated = _maintenance_gate(event, exec_state, new_state, maintenance, now_utc, tz)
    if gated is not None:
        return gated
    fallback_hour = _maintenance_fallback_hour(event.get("config") or {}, maintenance)
    return _eval_battery_maintenance(
        event, reading, exec_state, new_state, now_utc, tz, others, fallback_hour
    )


# ─────────────────── use_battery ─────────────────────────────────────────────


def _eval_use_battery(
    event: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
) -> EvaluatorDecision:
    """In-window → activate workMode=2 + disable grid charge. Idempotent.

    TS lines 2802-2855.
    """
    if exec_state.get("status") == "active":
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    # previousWorkMode and previousTimerEnabled come from the two ACKs
    # (prevWorkMode, prevGridChargeEnabled), kept by the scheduler.
    new_state["status"] = "active"
    new_state["lastActivatedAt"] = now_utc.isoformat()
    return EvaluatorDecision(
        action="activate",
        commands=_activation_commands(event, exec_state),
        new_state=new_state,
    )


# ─────────────────── gen_force ───────────────────────────────────────────────


def _eval_gen_force(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    tz: str,
) -> EvaluatorDecision:
    """SOC + grid-presence-gated generator force with 1-min sustain.

    requireScheduledOutage is filtered before this is called (skip path).
    TS lines 2863-2995.
    """
    config = event.get("config") or {}
    grid_present = _reading_grid_present(reading)
    now_ms = _now_ms(now_utc)
    now_local_min = _local_total_minutes(now_utc, tz)

    signals = {
        "batterySoc": float(reading.get("batterySoc", 100) or 100),
        "gridPresent": grid_present,
        "outageHourNow": False,  # cloud-only, requireScheduledOutage already blocked
    }
    state_view = {
        "status": exec_state.get("status", "idle"),
        "conditionMetSince": exec_state.get("conditionMetSince"),
        "lastActivatedAt": exec_state.get("lastActivatedAt"),
        "lastDeactivatedAt": exec_state.get("lastDeactivatedAt"),
    }

    decision = _decide_gen_force(now_ms, now_local_min, signals, config, state_view)
    d_action = decision["action"]

    if d_action == "start_sustain":
        new_state["status"] = "pending_condition"
        new_state["conditionMetSince"] = now_utc.isoformat()
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    if d_action == "clear_sustain":
        new_state["status"] = "idle"
        new_state["conditionMetSince"] = None
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    if d_action == "activate":
        new_state["status"] = "active"
        new_state["lastActivatedAt"] = now_utc.isoformat()
        new_state["conditionMetSince"] = None
        return EvaluatorDecision(
            action="activate",
            commands=[("set_gen_force", {"on": True})],
            new_state=new_state,
        )

    if d_action == "deactivate":
        new_state["status"] = "idle"
        new_state["conditionMetSince"] = None
        new_state["lastDeactivatedAt"] = now_utc.isoformat()
        return EvaluatorDecision(
            action="deactivate",
            commands=[("set_gen_force", {"on": False})],
            new_state=new_state,
        )

    # none
    return EvaluatorDecision(action="hold", commands=[], new_state=new_state)


# ─────────────────── custom ───────────────────────────────────────────────────


def _eval_custom(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    others=(),
    model_id: str | None = None,
    *,
    smg_rules: bool = False,
) -> EvaluatorDecision:
    """Evaluate custom event local conditions (battery_soc, pv_power, load_power, grid).

    forecast_today / dam_price / scheduled_outage conditions are blocked
    before this function is called — they return skip at the top level.
    TS evaluator.ts lines 3043+; custom-event-decision.ts.

    The actions are the app's ``{type, ...}`` objects (see ``_custom_write``);
    each restore writes back the value its write read from the inverter, as
    the API's buildRestorePayload does from its snapshot.
    """
    config = event.get("config") or {}
    conditions = config.get("customConditions") or []
    sustain_minutes = float(config.get("sustainMinutes") or 0)

    now_ms = _now_ms(now_utc)
    # An Anenji's battery charge current is a catalogue write
    # (_evaluate_smg_rules), not Deye's Max A Charge cap.
    cap = _has_charge_cap(event) and not smg_rules
    step = None
    if cap:
        event, step = _at_charge_step(event, reading, exec_state)

    # An event with nothing to do is dropped, as the API drops it. A rule
    # whose only setting is the notification has something to do.
    if not config.get("customActions") and config.get("notifyOnStartStop") is not True:
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    if _measurement_deferred(conditions, reading, now_utc):
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    # Max A Charge is written only on the 19 LV models whose register was
    # measured; the API's capability gate is that same set. A model the
    # island does not know is refused, never capped to 0 A.
    if cap and model_id not in BATTERY_CHARGE_CURRENT_CAPABLE_MODELS:
        return _refuse_charge_cap(event, reading, exec_state, new_state, now_utc, others, model_id)

    signals = _custom_signals(reading)

    state_view = {
        "status": exec_state.get("status", "idle"),
        "conditionMetSince": exec_state.get("conditionMetSince"),
        "conditionLostSince": exec_state.get("conditionLostSince"),
    }

    decision = _decide_custom_event(now_ms, conditions, signals, sustain_minutes, state_view, event)
    d_action = decision["action"]

    # A planned charge beats a battery charge current cap, whatever the
    # owner's order says (the API's evaluateCustom). An active cap releases
    # through its normal restore; one that would activate waits, and
    # activates on the first evaluation after the charge ends.
    if cap:
        if _charge_intent_active(others, event.get("inverterId"), event.get("id")):
            if exec_state.get("status") == "active":
                commands, missing = _restore_plan(event, exec_state, reading, others)
                new_state["status"] = "idle"
                new_state["conditionLostSince"] = None
                new_state["skipReason"] = CHARGE_INTENT_SKIP
                _drop_charge_cap_deadline(new_state)
                _report_missing(event, new_state, missing, now_utc)
                _LOGGER.info(
                    "Event %s: a planned charge is running, the charge current cap stands down",
                    event.get("id"),
                )
                return EvaluatorDecision(
                    action="deactivate", commands=commands, new_state=new_state
                )
            if d_action in ("activate", "start_sustain"):
                new_state["skipReason"] = CHARGE_INTENT_SKIP
                return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
        elif new_state.get("skipReason") == CHARGE_INTENT_SKIP:
            new_state.pop("skipReason")

    if d_action == "start_sustain":
        new_state["status"] = "pending_condition"
        new_state["conditionMetSince"] = now_utc.isoformat()
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    if d_action == "clear_sustain":
        new_state["status"] = "idle"
        new_state["conditionMetSince"] = None
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    if d_action == "activate":
        new_state["status"] = "active"
        new_state["lastActivatedAt"] = now_utc.isoformat()
        new_state["conditionLostSince"] = None
        commands = _activation_commands(event, exec_state)
        if cap:
            commands = _with_charge_cap_set(commands, event, reading, model_id, now_ms, new_state)
            new_state.pop(CHARGE_STEPS_KEY, None)
            if step is not None:
                new_state[CHARGE_STEPS_KEY] = {_CHARGE_CAP_ACTION: step}
        return EvaluatorDecision(action="activate", commands=commands, new_state=new_state)

    if d_action == "deactivate":
        commands, missing = _restore_plan(event, exec_state, reading, others)
        new_state["status"] = "idle"
        new_state["conditionLostSince"] = None
        _drop_charge_cap_deadline(new_state)
        _report_missing(event, new_state, missing, now_utc)
        return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)

    # Only an uninterrupted loss of the active conditions counts toward release.
    if decision["reason"] == "release_sustaining" and not exec_state.get("conditionLostSince"):
        new_state["conditionLostSince"] = now_utc.isoformat()
    elif decision["reason"] == "conditions_still_met" and exec_state.get("conditionLostSince"):
        new_state["conditionLostSince"] = None
    if exec_state.get("status") == "active" and cap:
        renewal = _charge_step_change(
            event, reading, exec_state, model_id, now_ms, new_state, step
        ) or _charge_cap_renewal(event, reading, exec_state, model_id, now_ms, new_state)
        if renewal is not None:
            return renewal
    return EvaluatorDecision(action="hold", commands=[], new_state=new_state)


def _custom_signals(reading: dict) -> dict:
    """The live signals a custom event's conditions read."""
    grid_present = _reading_grid_present(reading)
    voltages = _usable_grid_voltages(reading)

    return {
        "batterySoc": reading.get("batterySoc"),
        "pvPowerW": float(reading.get("pvPower") or 0),
        # Unknown when the reading carries no load, never 0 W (#1562).
        "loadPowerW": _finite_or_none(reading.get("loadPower")),
        "gridPresent": grid_present,
        "gridVoltageMinV": min(voltages) if voltages else None,
        "gridVoltageMaxV": max(voltages) if voltages else None,
        "readingValues": reading_metrics(reading),
        "inverterTemperatureC": plausible_inverter_temperature(reading.get("inverterTemperature")),
        "bmsTemperatureC": _finite_or_none(reading.get(BMS_TEMPERATURE_KEY)),
        ZIGBEE_SIGNALS_KEY: reading.get(ZIGBEE_SIGNALS_KEY) or {},
        # Cloud-only fields unavailable locally; skip guard already fired
        "outageHourNow": False,
        "forecastTodayKwh": None,
        "damPriceUahKwh": None,
    }


# ─────────────────── Priority profile (priority-profile-dispatch.ts) ─────────

# battery_charge grid-charges only when the Deye path would (ruling R7).
_GRID_CHARGE_SOURCES = frozenset({"grid", "both", "solar_surplus_grid"})


def _priority_actions(event: dict) -> list:
    """The event's inverter actions: every custom action but a plug or a charger."""
    actions = (event.get("config") or {}).get("customActions") or []
    return [
        a for a in actions if not (isinstance(a, dict) and a.get("type") in _DEVICE_ACTION_TYPES)
    ]


def _runs_on_priority_profile(event: dict) -> bool:
    """A profile mode, or a custom event whose only inverter action is a profile."""
    mode = event.get("mode", "")
    if mode in pp.PRIORITY_PROFILE_MODES:
        return True
    if mode != "custom":
        return False
    actions = _priority_actions(event)
    return bool(actions) and all(
        isinstance(a, dict) and a.get("type") == "priority_profile" for a in actions
    )


def _priority_restore(event: dict, exec_state: dict, new_state: dict, now_utc: datetime):
    """End the run: restore the held prev, or send nothing and record why."""
    commands, missing = _priority_restore_plan(exec_state)
    for key in _PRIORITY_RUN_KEYS:
        new_state.pop(key, None)
    new_state["status"] = "idle"
    _report_missing(event, new_state, missing, now_utc)
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


def _priority_unsupported(new_state: dict) -> EvaluatorDecision:
    # An SNA has no battery_first: the box would report success and do nothing.
    return EvaluatorDecision(
        action="skip", commands=[], new_state=new_state, skip_reason="profile_unsupported"
    )


def _evaluate_priority(
    event: dict,
    reading: dict,
    exec_state: dict,
    now_utc: datetime,
    tz: str,
    others,
    protocol: str | None,
    maintenance: dict | None = None,
) -> EvaluatorDecision:
    """An event on a priority-profile inverter of an edge box.

    The box's ack is final (the dispatch waits for it), so an apply that
    acked is not re-sent in the same occurrence (ruling R13); a failed one is
    retried by the scheduler's backoff.

    A windowed event and an always-on rule on the profile take turns as on
    the register path (rule-pause.ts): the event pauses the rule, the rule
    restores its own apply first, and the event applies after it.
    """
    if _is_custom_rule(event):
        pauser = _priority_pauser(event, others, reading, now_utc, tz, protocol)
        if pauser is not None:
            return _pause_priority_rule(event, exec_state, pauser, now_utc)
        if PAUSED_BY_KEY in exec_state:
            exec_state = {k: v for k, v in exec_state.items() if k != PAUSED_BY_KEY}
    new_state = copy.deepcopy(exec_state)
    if _paused_by(new_state.get("skipReason")):
        new_state.pop("skipReason", None)
    schedule = event.get("schedule") or {}
    if not _is_rule(event) and is_event_in_window(schedule, now_utc, tz):
        ready = _priority_window_ready(event, exec_state, reading, now_utc, protocol)
        blocked = _priority_blocked_by_rule(event, exec_state, new_state, others, ready)
        if blocked is not None:
            return blocked
    if not is_event_in_window(schedule, now_utc, tz):
        if has_landed_writes(exec_state):
            out = _priority_restore(event, exec_state, new_state, now_utc)
            out.maintenance_run = _maintenance_window_end(event, exec_state)
            out.new_state.pop("completed", None)
            return out
        if new_state.get("status") == "pending_condition":
            new_state["status"] = "idle"
            new_state.pop("conditionMetSince", None)
        # A maintenance run's marker ends with its window, as on the register path.
        new_state.pop("completed", None)
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    if event.get("mode") == MAINTENANCE_MODE and not pp.is_held(exec_state.get(pp.PREV_KEY)):
        # The cloud's due gate runs before its priority-profile path too.
        gated = _maintenance_gate(event, exec_state, new_state, maintenance, now_utc, tz)
        if gated is not None:
            return gated
    if event.get("mode") == "custom":
        return _eval_priority_rule(event, reading, exec_state, new_state, now_utc, tz, protocol)
    return _eval_priority_mode(event, reading, exec_state, new_state, now_utc, tz, protocol)


def _profile_only(event: dict) -> bool:
    """On the profile path a second action keeps the original window priority."""
    actions = (event.get("config") or {}).get("customActions") or []
    return event.get("mode") == "custom" and len(actions) == 1


def _priority_window_ready(
    event: dict, state: dict, reading: dict, now_utc: datetime, protocol: str | None
) -> bool:
    """A conditional profile takes control only after its wait (D-4090).

    Both sides check the same reading. The window counts its wait while the
    rule runs. Once ready, it waits for the rule's restore to succeed.
    """
    if state.get("status") == "active" or has_landed_writes(state):
        return True
    config = event.get("config") or {}
    conditions = config.get("customConditions")
    if not conditions or not _profile_only(event):
        return True
    profile = _priority_actions(event)[0].get("profile")
    if profile not in pp.PROFILES_BY_PROTOCOL.get(protocol or "", ()):
        return False
    if _measurement_deferred(conditions, reading, now_utc):
        return False
    decision = _decide_custom_event(
        _now_ms(now_utc),
        conditions,
        _custom_signals(reading),
        float(config.get("sustainMinutes") or 0),
        state,
        event,
    )
    return decision["action"] == "activate"


def _priority_pauser(
    rule: dict, others, reading: dict, now_utc: datetime, tz: str, protocol: str | None
) -> dict | None:
    """The windowed event that holds a priority_profile *rule* off, or None.

    ``_pauser`` for the profile: every event that runs on the profile holds
    the same output and charger priority pair, so it shares the rule's family.
    """
    for other in others or ():
        if _is_rule(other) or not _live(other) or needs_cloud(other):
            continue
        if not _runs_on_priority_profile(other) or _outranks(rule, other):
            continue
        other_state = other.get("executionState") or {}
        if other_state.get("status") == "active" or (
            is_event_in_window(other.get("schedule") or {}, now_utc, tz)
            and (
                not _profile_only(rule)
                or _priority_window_ready(other, other_state, reading, now_utc, protocol)
            )
        ):
            return other
    return None


def _pause_priority_rule(
    rule: dict, exec_state: dict, pauser: dict, now_utc: datetime
) -> EvaluatorDecision:
    """Stand a priority_profile *rule* down for *pauser*: restore its own
    apply, naming it, then stay idle without a held prev, so the rule's next
    run snapshots the owner's values again."""
    new_state = copy.deepcopy(exec_state)
    new_state[PAUSED_BY_KEY] = pauser.get("id")
    new_state["status"] = "idle"
    new_state.pop("conditionMetSince", None)
    new_state.pop("conditionLostSince", None)
    if not has_landed_writes(exec_state):
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    commands, missing = _priority_restore_plan(exec_state)
    for key in _PRIORITY_RUN_KEYS:
        new_state.pop(key, None)
    _report_missing(rule, new_state, missing, now_utc)
    _LOGGER.info("Rule %s: paused by event %s", rule.get("id"), pauser.get("id"))
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


def _priority_blocked_by_rule(
    event: dict, exec_state: dict, new_state: dict, others, ready: bool
) -> EvaluatorDecision | None:
    """``_blocked_by_rule`` for the profile: a windowed *event* stands down
    for a priority_profile rule placed above it, and waits while a rule it
    pauses still holds its apply on the unit."""
    if exec_state.get("status") == "active" or has_landed_writes(exec_state):
        return None
    waiting = False
    for other in others or ():
        if not _is_custom_rule(other) or not _live(other):
            continue
        if not _runs_on_priority_profile(other) or (not ready and _profile_only(other)):
            continue
        other_state = other.get("executionState") or {}
        holds = other_state.get("status") in ("active", "pending_condition")
        if holds and not _outranks(event, other):
            new_state["status"] = "idle"
            new_state.pop("conditionMetSince", None)
            new_state["skipReason"] = f"{_PAUSED_BY_EVENT}{other.get('id')}"
            return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
        if has_landed_writes(other_state):
            waiting = True
    if waiting:
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    return None


def _eval_priority_mode(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    tz: str,
    protocol: str | None,
) -> EvaluatorDecision:
    """In-window battery_charge, maintenance fill or use_battery (runPriorityProfileMode)."""
    hold = EvaluatorDecision(action="hold", commands=[], new_state=new_state)
    mode = event.get("mode", "")
    config = event.get("config") or {}
    bounds = pp.occurrence_bounds(event.get("schedule") or {}, now_utc, tz)
    if bounds is None:
        return hold
    start_ms, end_ms = bounds
    prev = exec_state.get(pp.PREV_KEY)

    if mode == "battery_charge" and (config.get("chargeSource") or "solar") not in (
        _GRID_CHARGE_SOURCES
    ):
        # Nothing a profile can do. A prev still held from an earlier config goes back.
        return (
            _priority_restore(event, exec_state, new_state, now_utc) if pp.is_held(prev) else hold
        )

    if mode == "battery_charge":
        target_soc = config.get("targetSoc", 100)
    elif mode == "battery_maintenance_charge":
        target_soc = pp.MAINTENANCE_PRIORITY_TARGET_SOC
    else:
        target_soc = None
    soc = reading.get("batterySoc")
    if isinstance(soc, bool) or not isinstance(soc, int | float) or not math.isfinite(soc):
        soc = None
    reached_at = exec_state.get(pp.TARGET_REACHED_AT_KEY)
    if isinstance(reached_at, bool) or not isinstance(reached_at, int | float):
        reached_at = None

    decision = pp.decide_priority_profile(
        mode, True, end_ms, soc, target_soc, prev, reached_at, start_ms
    )
    now_ms = _now_ms(now_utc)

    # onTargetReached: the first sight of the target ends a maintenance run.
    maintenance_done = "completed" if mode == "battery_maintenance_charge" else None
    if decision["kind"] == "restore":
        out = _priority_restore(event, exec_state, new_state, now_utc)
        if reached_at is None or reached_at < start_ms:
            out.new_state[pp.TARGET_REACHED_AT_KEY] = now_ms
            if maintenance_done is not None:
                out.new_state["completed"] = True
            out.maintenance_run = maintenance_done
        return out

    if decision["kind"] == "idle":
        if decision.get("targetReached"):
            new_state[pp.TARGET_REACHED_AT_KEY] = now_ms
            new_state["status"] = "idle"
            if maintenance_done is not None:
                new_state["completed"] = True
            hold.maintenance_run = maintenance_done
        return hold

    # Ruling R13: one apply per occurrence; the box reverts at revertAt.
    if exec_state.get("status") == "active":
        return hold
    profile = decision["profile"]
    if profile not in pp.PROFILES_BY_PROTOCOL.get(protocol or "", ()):
        return _priority_unsupported(new_state)
    payload = pp.priority_apply_payload(
        profile, decision["revertAt"], protocol, (start_ms, end_ms, tz)
    )
    _mark_applied(new_state, decision["revertAt"], now_utc)
    return EvaluatorDecision(
        action="activate", commands=[(pp.APPLY_COMMAND, payload)], new_state=new_state
    )


def _mark_applied(new_state: dict, revert_at: int, now_utc: datetime) -> None:
    new_state["status"] = "active"
    new_state["lastActivatedAt"] = now_utc.isoformat()
    new_state[pp.CONTROLLED_KEY] = True
    new_state[pp.REVERT_AT_KEY] = revert_at
    # The ack of this apply records its id; an earlier run's must not stand in.
    new_state.pop(pp.APPLY_CMD_ID_KEY, None)


def _eval_priority_rule(
    event: dict,
    reading: dict,
    exec_state: dict,
    new_state: dict,
    now_utc: datetime,
    tz: str,
    protocol: str | None,
) -> EvaluatorDecision:
    """A custom event whose action is a priority profile.

    Its conditions run as any custom event's. Each apply holds for at most six
    hours (custom_priority_revert_at), so while the conditions hold the rule
    renews it once less than 30 minutes remain (renewCustomPriorityProfile).
    """
    profile = _priority_actions(event)[0].get("profile")
    decision = _eval_custom(event, reading, exec_state, new_state, now_utc)
    schedule = event.get("schedule") or {}

    if decision.action == "activate":
        if profile not in pp.PROFILES_BY_PROTOCOL.get(protocol or "", ()):
            return _priority_unsupported(copy.deepcopy(exec_state))
        revert_at = pp.custom_priority_revert_at(schedule, now_utc, tz)
        payload = pp.custom_priority_apply_payload(profile, revert_at, protocol, now_utc, tz)
        _mark_applied(decision.new_state, revert_at, now_utc)
        decision.commands = [(pp.APPLY_COMMAND, payload)]
        return decision

    if decision.action == "deactivate":
        return _priority_restore(event, exec_state, decision.new_state, now_utc)

    conditions = (event.get("config") or {}).get("customConditions") or []
    # A hold can mean a stale reading. Wait for a fresh one before renewing.
    if _measurement_deferred(conditions, reading, now_utc, renewal=True):
        return decision
    still_met = exec_state.get("status") == "active" and _evaluate_conditions(
        conditions, _custom_signals(reading), held=True, active_event=event
    )
    if decision.action == "hold" and still_met:
        next_revert_at = pp.custom_priority_revert_at(schedule, now_utc, tz)
        current = exec_state.get(pp.REVERT_AT_KEY)
        if pp.custom_priority_renewal_due(current, next_revert_at, _now_ms(now_utc)):
            payload = pp.custom_priority_apply_payload(
                profile, next_revert_at, protocol, now_utc, tz
            )
            decision.new_state[pp.REVERT_AT_KEY] = next_revert_at
            return EvaluatorDecision(
                action="update",
                commands=[(pp.APPLY_COMMAND, payload)],
                new_state=decision.new_state,
            )
    return decision


# ─────────────────── Threshold rules (custom-action-catalog.ts) ──────────────


@dataclass(frozen=True)
class _Threshold:
    """A threshold action: the protocol that has it, the box's two commands,
    the ``customSnapshot`` key of the owner's values, how those are read from
    the box's settings and from a stored snapshot, the skip reason without
    them, and the restore payload."""

    protocol: str
    activate: str
    restore: str
    key: str
    from_settings: object
    valid: object
    no_prior: str
    restore_payload: object


_THRESHOLDS = {
    "pi30_thresholds": _Threshold(
        protocol="pi30",
        activate="set_pi30_thresholds",
        restore="restore_pi30_thresholds",
        key="previousPi30Thresholds",
        from_settings=pi30_prior_thresholds,
        valid=valid_pi30_thresholds,
        no_prior="no_prior_pi30_thresholds",
        restore_payload=lambda prev: dict(prev),
    ),
    "must_thresholds": _Threshold(
        protocol="must",
        activate="set_must_thresholds",
        restore="restore_must_thresholds",
        key="previousMustThresholds",
        from_settings=must_prior_thresholds,
        valid=valid_must_thresholds,
        no_prior="no_prior_must_thresholds",
        restore_payload=lambda prev: {"prev": dict(prev)},
    ),
}

# The execution-state key of the owner's values a threshold rule set over
# (the cloud's executionState.customSnapshot).
CUSTOM_SNAPSHOT_KEY = "customSnapshot"

_NO_PRIOR_SKIPS = frozenset(t.no_prior for t in _THRESHOLDS.values())

# The box's local deadline after the window end (withMustThresholdsRevert).
_MUST_REVERT_MARGIN_MS = 15 * 60_000


def _runs_on_thresholds(event: dict, protocol: str | None) -> bool:
    """A custom event whose inverter actions are all this protocol's thresholds."""
    if event.get("mode") != "custom":
        return False
    actions = _priority_actions(event)
    return bool(actions) and all(
        isinstance(a, dict)
        and a.get("type") in _THRESHOLDS
        and _THRESHOLDS[a["type"]].protocol == protocol
        for a in actions
    )


def _threshold_activate_payload(action: dict, event: dict, now_utc: datetime, tz: str) -> dict:
    """buildActivatePayload, and withMustThresholdsRevert for a MUST: the
    window end plus 15 minutes, none for a rule with no window end."""
    if action["type"] == "pi30_thresholds":
        return {
            "backToGridVoltage": action.get("backToGridVoltage"),
            "backToBatteryVoltage": action.get("backToBatteryVoltage"),
        }
    payload = {
        "stopDischargeV": action.get("stopDischargeV"),
        "stopChargeV": action.get("stopChargeV"),
    }
    schedule = event.get("schedule") or {}
    if schedule.get("recurrence") != "always":
        bounds = pp.occurrence_bounds(schedule, now_utc, tz)
        if bounds is not None:
            payload["revertAtMs"] = int(bounds[1]) + _MUST_REVERT_MARGIN_MS
    return payload


def needs_settings(event: dict) -> bool:
    """True for an event with a threshold action, which reads the owner's
    voltages from the box's settings when it activates, or an SRNE schedule
    action, which reads the unit's identity and schedule (svitgrid D-4094)."""
    actions = (event.get("config") or {}).get("customActions") or []
    return event.get("mode") == "custom" and any(
        isinstance(a, dict)
        and (a.get("type") in _THRESHOLDS or a.get("type") == SRNE_SCHEDULE_ACTION)
        for a in actions
    )


def _threshold_restore_plan(event: dict, exec_state: dict) -> tuple[list, list]:
    """buildRestorePayload: the owner's values held since the activation. A
    value never held is not made up: its restore is reported missing."""
    held = exec_state.get(CUSTOM_SNAPSHOT_KEY) or {}
    commands, missing = [], []
    for action in _priority_actions(event):
        spec = _THRESHOLDS.get(action.get("type")) if isinstance(action, dict) else None
        if spec is None:
            continue
        prev = spec.valid(held.get(spec.key))
        if prev is None:
            missing.append(spec.restore)
        else:
            commands.append((spec.restore, spec.restore_payload(prev)))
    if _has_charge_cap(event):
        # A cap beside the thresholds is restored as on its own: the held
        # prior, else the bare restore the host's guard answers.
        prior = exec_state.get(_CHARGE_CAP_PRIOR_KEY)
        commands.append(
            _RESTORES[_CHARGE_CAP_PRIOR_KEY](prior)
            if prior is not None
            else _CHARGE_CAP_BARE_RESTORE
        )
    return commands, missing


def _threshold_restore(event: dict, exec_state: dict, new_state: dict, now_utc: datetime):
    """End the run: send back the owner's values, and tell the app of any
    that were never held."""
    commands, missing = _threshold_restore_plan(event, exec_state)
    new_state.pop(CUSTOM_SNAPSHOT_KEY, None)
    new_state["status"] = "idle"
    new_state["conditionLostSince"] = None
    _report_missing(event, new_state, missing, now_utc)
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


def _no_prior(exec_state: dict, reason: str) -> EvaluatorDecision:
    """Skip an activation whose restore could not run (no_prior_*_thresholds).

    The state is left as it was, with the reason, so the next tick that still
    finds no values records nothing new.
    """
    state = copy.deepcopy(exec_state)
    state["skipReason"] = reason
    return EvaluatorDecision(action="skip", commands=[], new_state=state, skip_reason=reason)


def _evaluate_thresholds(
    event: dict,
    reading: dict,
    exec_state: dict,
    now_utc: datetime,
    tz: str,
    settings: dict | None,
) -> EvaluatorDecision:
    """A PI30 or MUST threshold rule on an edge box (the cloud's activateCustom).

    The owner's voltages are read from the box's own settings when the rule
    activates and kept in ``customSnapshot``: by its restore the box may have
    synced the rule's own voltages. Without them the rule does not activate,
    because nothing could put the owner's back.
    """
    new_state = copy.deepcopy(exec_state)
    if not is_event_in_window(event.get("schedule") or {}, now_utc, tz):
        if exec_state.get("status") == "active" or exec_state.get(CUSTOM_SNAPSHOT_KEY):
            return _threshold_restore(event, exec_state, new_state, now_utc)
        if new_state.get("status") == "pending_condition":
            new_state["status"] = "idle"
            new_state.pop("conditionMetSince", None)
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    decision = _eval_custom(event, reading, exec_state, new_state, now_utc)
    if decision.action == "deactivate":
        return _threshold_restore(event, exec_state, new_state, now_utc)
    if decision.action != "activate":
        return decision

    snapshot, commands = {}, []
    for action in _priority_actions(event):
        spec = _THRESHOLDS[action["type"]]
        prev = spec.from_settings(settings)
        if prev is None:
            return _no_prior(exec_state, spec.no_prior)
        snapshot[spec.key] = prev
        commands.append((spec.activate, _threshold_activate_payload(action, event, now_utc, tz)))
    decision.new_state[CUSTOM_SNAPSHOT_KEY] = snapshot
    if decision.new_state.get("skipReason") in _NO_PRIOR_SKIPS:
        decision.new_state.pop("skipReason")
    decision.commands = commands
    return decision


# ─────────────── An Anenji's catalogue writes (svitgrid D-3873) ──────────────

# The Anenji models on an EyBond collector (the API's COLLECTOR_MODEL_IDS).
SMG_RULE_MODELS = frozenset(
    {"anenji_anj_4200", "anenji_anj_5kw", "anenji_anj_6200", "anenji_anj_11kw"}
)

# The register map whose catalogue has the rule registers (332, 333, 341, 342).
# Protocols 1, 2 and Com A11 hold them as battery rows instead (D-4097); the
# island advert names what each unit writes.
SMG_RULE_PROTOCOL = 11


@dataclass(frozen=True)
class _SmgRule:
    """One Anenji catalogue action: its two commands, the action's fields and
    the payload's names for them, the payload's names for the values the rule
    wrote (a restore carries them), and the execution-state keys of the
    owner's values the activation's ack reported."""

    activate: str
    restore: str
    fields: tuple[str, ...]
    values: tuple[str, ...]
    expected: tuple[str, ...]
    priors: tuple[str, ...]


_SMG_RULES = {
    "battery_charge_current": _SmgRule(
        activate="set_battery_charge_current",
        restore="restore_battery_charge_current",
        fields=("currentA",),
        values=("batteryChargeCurrentA",),
        expected=("expectedBatteryChargeCurrentA",),
        priors=("previousSmgBatteryChargeCurrentA",),
    ),
    "grid_charge_current": _SmgRule(
        activate="set_grid_charge_current",
        restore="restore_grid_charge_current",
        fields=("currentA",),
        values=("currentA",),
        expected=("expectedCurrentA",),
        priors=("previousSmgGridChargeCurrentA",),
    ),
    "smg_soc_thresholds": _SmgRule(
        activate="set_smg_soc_thresholds",
        restore="restore_smg_soc_thresholds",
        fields=("backToGridSoc", "backToBatterySoc"),
        values=("backToGridSoc", "backToBatterySoc"),
        expected=("expectedBackToGridSoc", "expectedBackToBatterySoc"),
        priors=("previousSmgBackToGridSoc", "previousSmgBackToBatterySoc"),
    ),
}

# The actions, in the app's order (the advert's writableActions).
SMG_RULE_ACTIONS = tuple(_SMG_RULES)

# Every execution-state key an Anenji rule holds the owner's values in.
SMG_PRIOR_KEYS = tuple(k for rule in _SMG_RULES.values() for k in rule.priors)


def _runs_on_smg_rules(event: dict, model_id: str | None) -> bool:
    """A custom event on an Anenji this integration reads itself, whose
    inverter actions are all catalogue actions."""
    if event.get("mode") != "custom" or model_id not in SMG_RULE_MODELS:
        return False
    actions = _priority_actions(event)
    return bool(actions) and all(
        isinstance(a, dict) and a.get("type") in _SMG_RULES for a in actions
    )


def _numbers(values) -> bool:
    return all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)


def _smg_holder(action_type: str, others) -> list | None:
    """The values another live Anenji rule wrote to the setting of
    *action_type*, or None when no other rule holds it.

    With several holders, the one that started last wins, as in ``_holder``.
    """
    rule = _SMG_RULES[action_type]
    best, best_at = None, -math.inf
    for other in others or ():
        state = other.get("executionState") or {}
        if not _holds(state, rule.priors):
            continue
        at = _started_at(state)
        if best is not None and at <= best_at:
            continue
        for action in _priority_actions(other):
            if not isinstance(action, dict) or action.get("type") != action_type:
                continue
            values = [action.get(f) for f in rule.fields]
            if _numbers(values):
                best, best_at = values, at
                break
    return best


def _smg_restore_plan(
    event: dict, exec_state: dict, others=(), landed_only: bool = False
) -> tuple[list, list]:
    """Return ``(restore commands, restores that cannot run)`` for an Anenji
    catalogue rule: the owner's values the activation read, or the values of
    another live rule that holds the setting (see ``_smg_restore``).

    *landed_only* is the restore of an activation that failed partway: only
    the settings whose owner's values are held are put back.
    """
    commands, missing = [], []
    for action in _priority_actions(event):
        rule = _SMG_RULES[action["type"]]
        prior = [exec_state.get(k) for k in rule.priors]
        if landed_only and any(p is None for p in prior):
            continue
        wrote = [action.get(f) for f in rule.fields]
        held = _smg_holder(action["type"], others)
        if held is not None:
            payload = dict(zip(rule.values, held, strict=True))
            if _numbers(wrote):
                payload.update(zip(rule.expected, wrote, strict=True))
            commands.append((rule.restore, payload))
            continue
        if any(p is None for p in prior):
            missing.append(rule.restore)
            continue
        payload = dict(zip(rule.values, prior, strict=True))
        if _numbers(wrote):
            payload.update(zip(rule.expected, wrote, strict=True))
        commands.append((rule.restore, payload))
    return commands, missing


def _smg_run(event: dict, exec_state: dict) -> bool:
    """Whether a cancelled event ran as an Anenji catalogue rule.

    The cancel does not know the inverter's model, so the run tells: every
    inverter action is a catalogue action, and the run holds an owner's value
    only an Anenji reports, or an action only an Anenji runs. A lone
    ``battery_charge_current`` with no such value is left to the Deye cap's
    restore.
    """
    if event.get("mode") != "custom":
        return False
    actions = _priority_actions(event)
    if not actions or not all(isinstance(a, dict) and a.get("type") in _SMG_RULES for a in actions):
        return False
    return any(exec_state.get(k) is not None for k in SMG_PRIOR_KEYS) or any(
        a["type"] != _CHARGE_CAP_ACTION for a in actions
    )


def _smg_restore(event: dict, exec_state: dict, new_state: dict, now_utc: datetime, others=()):
    """Write back the owner's values the activation read. The restore names
    the rule's own values, so the executor skips it when the owner changed
    the setting meanwhile. A value never read is reported, not made up.

    A setting another rule in *others* still holds is handed to that rule's
    values instead, named against this rule's own: the owner's value would
    undo the live rule for the rest of its window. The owner's value is not
    lost: the live rule holds it too (``event_scheduler_loop.capture_priors``)
    and writes it back when it ends. When this rule started first, the unit
    already holds the later rule's values, and the executor skips the write.
    """
    commands, missing = _smg_restore_plan(event, exec_state, others)
    for key in SMG_PRIOR_KEYS:
        new_state.pop(key, None)
    new_state["status"] = "idle"
    new_state["conditionLostSince"] = None
    _report_missing(event, new_state, missing, now_utc)
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


def _evaluate_smg_rules(
    event: dict, reading: dict, exec_state: dict, now_utc: datetime, tz: str, others=()
) -> EvaluatorDecision:
    """An Anenji catalogue rule (the cloud's activateCustom for D-3873).

    The activation sends the rule's values only: the executor beside the
    unit picks the catalogue key its protocol has and reports the owner's
    values (``prevSmg*``), which the scheduler keeps for the restore.
    """
    new_state = copy.deepcopy(exec_state)
    if not is_event_in_window(event.get("schedule") or {}, now_utc, tz):
        if exec_state.get("status") == "active":
            return _smg_restore(event, exec_state, new_state, now_utc, others)
        if new_state.get("status") == "pending_condition":
            new_state["status"] = "idle"
            new_state.pop("conditionMetSince", None)
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    decision = _eval_custom(event, reading, exec_state, new_state, now_utc, smg_rules=True)
    if decision.action == "deactivate":
        return _smg_restore(event, exec_state, copy.deepcopy(exec_state), now_utc, others)
    if decision.action != "activate":
        return decision
    commands = []
    for action in _priority_actions(event):
        rule = _SMG_RULES[action["type"]]
        values = [action.get(f) for f in rule.fields]
        if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in values):
            _LOGGER.warning("Custom action %s is missing a field; skipped", action)
            return EvaluatorDecision(
                action="hold", commands=[], new_state=copy.deepcopy(exec_state)
            )
        commands.append((rule.activate, dict(zip(rule.values, values, strict=True))))
    decision.commands = commands
    return decision


# ─────────────────── The SRNE schedule action (svitgrid D-4094) ──────────────
#
# «Розклад заряду/розряду SRNE» on an SRNE Anenji 12 kW the add-on reads
# itself or an adopted Edge board holds. The activation checks the action's
# windows against the last settings read, then sends ``set_srne_schedule``
# with the read's identity and a ``deadline``: the window end (or six hours,
# for a rule) plus the board's margin, after which an Edge board restores by
# itself. The scheduler keeps the set's ``prev`` and the values it applied
# (``SRNE_SCHEDULE_KEY``, in the persisted execution state), and the end
# sends ``restore_srne_schedule`` with the applied values as ``expected``, so
# a word the owner changed meanwhile is kept. Only one event at a time may
# hold an inverter's schedule.

SRNE_SCHEDULE_ACTION = "srne_schedule"
SRNE_SET_COMMAND = srne.SET_SCHEDULE_COMMAND
SRNE_RESTORE_COMMAND = srne.RESTORE_SCHEDULE_COMMAND
# ``{"identity", "prev", "applied"}``: what the set reported and wrote.
SRNE_SCHEDULE_KEY = "srneSchedule"
# The deadline the last set sent, epoch seconds.
SRNE_DEADLINE_KEY = "srneScheduleDeadline"
SRNE_HELD_BY_OTHER = "schedule_held_by_other"
_SRNE_PLAN_REASONS = {
    "setting_not_writable": "setting_not_writable",
    "setting_out_of_range": "value_out_of_range",
}


def _srne_action(event: dict) -> dict | None:
    actions = _priority_actions(event)
    if (
        len(actions) == 1
        and isinstance(actions[0], dict)
        and actions[0].get("type") == SRNE_SCHEDULE_ACTION
    ):
        return actions[0]
    return None


def _runs_on_srne_schedule(event: dict, model_id: str | None) -> bool:
    """A custom event on an SRNE settings model whose one inverter action is
    the schedule action."""
    return (
        event.get("mode") == "custom"
        and srne.is_srne_model(model_id)
        and _srne_action(event) is not None
    )


def srne_schedule_held(exec_state: dict) -> dict | None:
    """The schedule record an event holds, or None."""
    record = (exec_state or {}).get(SRNE_SCHEDULE_KEY)
    if not isinstance(record, dict):
        return None
    prev, applied = record.get("prev"), record.get("applied")
    if not isinstance(prev, dict) or not isinstance(applied, dict) or not prev:
        return None
    if not srne.valid_identity(record.get("identity")):
        return None
    return record


def _srne_words(settings: dict | None) -> tuple[dict[str, int] | None, dict | None]:
    """The raw schedule words by key and the identity of an SRNE settings read."""
    if not isinstance(settings, dict) or settings.get("kind") != "srne":
        return None, None
    body = settings.get("body")
    if not isinstance(body, dict):
        return None, None
    by_address: dict[int, int] = {}
    for block in body.get("blocks") or []:
        start = block.get("startRegister") if isinstance(block, dict) else None
        registers = block.get("registers") if isinstance(block, dict) else None
        if type(start) is int and isinstance(registers, list):
            by_address.update({start + i: w for i, w in enumerate(registers) if type(w) is int})
    words = {
        s.key: by_address[s.address]
        for s in srne.CATALOGUE.settings
        if s.key in srne.SCHEDULE_KEYS and s.address in by_address
    }
    identity = body.get("identity")
    return words, identity if srne.valid_identity(identity) else None


def _srne_refusal(values, settings: dict | None) -> tuple[str | None, dict | None]:
    """Why the action cannot be set, and the identity to set it with."""
    words, identity = _srne_words(settings)
    if words is None or any(
        k not in words for k in srne.SCHEDULE_KEYS if k.endswith(("Start", "End", "Enable"))
    ):
        return "settings_not_read", None
    if identity is None:
        return "identity_unknown", None
    reason, _key, plan = srne._plan_schedule(values, srne.CATALOGUE)
    if reason is not None:
        return _SRNE_PLAN_REASONS.get(reason, reason), None
    incomplete = srne.schedule_incomplete_window(values)
    if incomplete is not None:
        return incomplete, None
    if any(setting.key not in words for setting, _raw in plan):
        return "register_not_read", None
    merged = {**words, **{setting.key: raw for setting, raw in plan}}
    return srne.schedule_window_refusal(merged), identity


def _srne_skip(event: dict, exec_state: dict, reason: str) -> EvaluatorDecision:
    new_state = copy.deepcopy(exec_state)
    if reason != exec_state.get("skipReason"):
        _LOGGER.warning("Event %s: SRNE schedule not set: %s", event.get("id"), reason)
    new_state["skipReason"] = reason
    if new_state.get("status") == "pending_condition":
        new_state["status"] = "idle"
        new_state.pop("conditionMetSince", None)
    return EvaluatorDecision(action="skip", commands=[], new_state=new_state, skip_reason=reason)


def _srne_restore(event: dict, exec_state: dict) -> EvaluatorDecision:
    """Write back what the set reported, only where the unit still holds what
    it wrote. Nothing held (the set never reached the unit): nothing to send."""
    new_state = copy.deepcopy(exec_state)
    commands = []
    record = srne_schedule_held(exec_state)
    if record is not None:
        keys = [k for k in record["prev"] if k in record["applied"]]
        if keys:
            commands.append(
                (
                    SRNE_RESTORE_COMMAND,
                    {
                        "identity": record["identity"],
                        "values": {k: record["prev"][k] for k in keys},
                        "expected": {k: record["applied"][k] for k in keys},
                    },
                )
            )
    for key in (SRNE_SCHEDULE_KEY, SRNE_DEADLINE_KEY):
        new_state.pop(key, None)
    new_state["status"] = "idle"
    new_state["conditionLostSince"] = None
    return EvaluatorDecision(action="deactivate", commands=commands, new_state=new_state)


def _srne_other_holder(event: dict, others) -> dict | None:
    for other in others or ():
        if other.get("id") == event.get("id") or other.get("inverterId") != event.get("inverterId"):
            continue
        state = other.get("executionState") or {}
        if srne_schedule_held(state) is not None or (
            state.get("status") == "active" and _srne_action(other) is not None
        ):
            return other
    return None


def _evaluate_srne_schedule(
    event: dict,
    reading: dict,
    exec_state: dict,
    now_utc: datetime,
    tz: str,
    others,
    settings: dict | None,
) -> EvaluatorDecision:
    schedule = event.get("schedule") or {}
    held = srne_schedule_held(exec_state)
    if not is_event_in_window(schedule, now_utc, tz):
        if held is not None or exec_state.get("status") == "active":
            return _srne_restore(event, exec_state)
        new_state = copy.deepcopy(exec_state)
        if new_state.get("status") == "pending_condition":
            new_state["status"] = "idle"
            new_state.pop("conditionMetSince", None)
        return EvaluatorDecision(action="hold", commands=[], new_state=new_state)

    new_state = copy.deepcopy(exec_state)
    decision = _eval_custom(event, reading, exec_state, new_state, now_utc, smg_rules=True)
    if decision.action == "deactivate":
        return _srne_restore(event, exec_state)
    values = (_srne_action(event) or {}).get("values")
    if decision.action != "activate":
        if exec_state.get("status") == "active" and held is not None:
            renewal = _srne_renewal(
                exec_state, decision.new_state, values, held, now_utc, tz, schedule
            )
            if renewal is not None:
                return renewal
        return decision

    if _srne_other_holder(event, others) is not None:
        return _srne_skip(event, exec_state, SRNE_HELD_BY_OTHER)
    reason, identity = _srne_refusal(values, settings)
    if reason is not None:
        return _srne_skip(event, exec_state, reason)
    deadline = pp.custom_priority_revert_at(schedule, now_utc, tz)
    decision.new_state.pop("skipReason", None)
    decision.new_state[SRNE_DEADLINE_KEY] = deadline
    decision.commands = [
        (SRNE_SET_COMMAND, {"identity": identity, "values": dict(values), "deadline": deadline})
    ]
    return decision


def _srne_renewal(exec_state, new_state, values, held, now_utc, tz, schedule):
    """Send the set again with a later deadline before an Edge board's runs out
    (a rule holds six hours at a time). The writer leaves words it already
    holds alone, so the add-on writes nothing."""
    next_deadline = pp.custom_priority_revert_at(schedule, now_utc, tz)
    if not pp.custom_priority_renewal_due(
        exec_state.get(SRNE_DEADLINE_KEY), next_deadline, _now_ms(now_utc)
    ):
        return None
    new_state[SRNE_DEADLINE_KEY] = next_deadline
    payload = {"identity": held["identity"], "values": dict(values), "deadline": next_deadline}
    return EvaluatorDecision(
        action="update", commands=[(SRNE_SET_COMMAND, payload)], new_state=new_state
    )
