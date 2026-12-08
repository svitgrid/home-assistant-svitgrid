"""Direct-harvest engine: poll the inverter, decode, append to the store.

Reuses the existing store/cadence/sender/gate pipeline from readings_publisher.
Single-snapshot-per-tick cadence only (no idle aggregation — spec §3.4).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..battery_sign import capture_battery_current
from ..readings_publisher import (
    _DEFAULT_INTERVAL_S,
    _FIRST_READING_RETRY_S,
    _clamp_interval,
    _summary_of,
    assemble_payload,
    gate_payload,
)
from .decoder import decode, grid_answered, sanitize
from .load_source import CT_LEGS, load_source
from .lost_words import LostWords
from .read_now import ReadNowTrigger
from .spec_health import report_spec_unavailable
from .transport import read_raw

_LOGGER = logging.getLogger(__name__)

# Until the first reading is stored, a gated or failed tick is retried on a
# doubling back-off from _FIRST_READING_RETRY_S, capped here: 5, 10, 20, 30, 30…
# The first four retries land within 65 s, inside the app's 90 s first-reading
# wait. The regular cadence (300 s default) outlasted that wait entirely.
_FIRST_READING_RETRY_MAX_S = 30


# After the first stored reading the sender learns the server's cadence about a
# second later (svitgrid#1117), but the loop has already chosen a sleep from the
# cold-start default. For this long after that reading, the wait re-reads the
# shared cadence every _FIRST_READING_RETRY_S and adopts a new value, measured
# from the tick, without an extra poll.
_CADENCE_SETTLE_S = 30


def _first_reading_backoff(attempt: int) -> float:
    return float(min(_FIRST_READING_RETRY_S * (2**attempt), _FIRST_READING_RETRY_MAX_S))


def _is_unreachable(exc: Exception) -> bool:
    if isinstance(exc, (OSError, ConnectionError, TimeoutError)):
        return True
    text = str(exc).lower()
    return "unreachable" in text or "failed to connect" in text


async def poll_once(
    *,
    hass,
    spec,
    cfg,
    inverter_id: str,
    store,
    missing_out: list[str] | None = None,
    lost_words: LostWords | None = None,
) -> dict | None:
    """Read the inverter once, decode + sanitize, gate, and append to store.

    Returns the appended payload dict on success; None when gated (missing
    required fields) — caller should log the outcome at the right verbosity but
    need not treat None as an error (transient gaps are normal at startup /
    cloudy days). When gated, the missing field names are appended to
    ``missing_out`` if given.

    ``lost_words`` is the caller's memory across polls. With it, a poll that
    lost a PV, grid or load word (on a Victron, a battery word too) which
    answered before is gated as well, and ``missing_out`` names the figure.
    """
    raw = await read_raw(hass, spec, cfg)
    lost = lost_words.observe(spec, raw) if lost_words is not None else []
    if lost:
        _LOGGER.debug("harvest %s discarded: lost a word behind %s", inverter_id, lost)
        if missing_out is not None:
            missing_out.extend(lost)
        return None
    fields = sanitize(decode(spec, raw), spec)
    if not grid_answered(spec, raw):
        # decode() and sanitize() produce gridPower = 0 for Dart parity even
        # when nothing measured the grid: a spec with no grid source, or a
        # frame where no grid leg answered. Uploaded, that 0 reads as a
        # measured zero; omitted, the day reads as unmeasured.
        fields.pop("gridPower", None)
    source = load_source(spec, raw)
    if source is not None:
        fields.update(source.stored)
    non_none: dict[str, Any] = {k: v for k, v in fields.items() if v is not None}
    payload = assemble_payload(inverter_id=inverter_id, fields=non_none)
    payload, missing = gate_payload(payload)
    if missing:
        _LOGGER.debug("harvest %s gated: missing required fields %s", inverter_id, missing)
        if missing_out is not None:
            missing_out.extend(missing)
        return None
    if spec.flags.battery_positive_is_discharge:
        # The decoder normalized batteryPower but left batteryCurrent in the
        # register's sign; the store holds both charge-positive, and the upload
        # paths flip the marked current back (svitgrid D-2950).
        payload = capture_battery_current(payload)
    # Keep compatibility defaults in the stored packet and publish only measured fields to HA.
    measured = {
        key: value
        for key, value in decode(spec, raw, require_inputs=True).items()
        if value is not None
    }
    if source is not None and source.stored:
        for field in ("loadPower", *CT_LEGS):
            measured.pop(field, None)
        measured.update(source.measured)
    measured_payload = assemble_payload(inverter_id=inverter_id, fields=measured)
    await store.append(payload, measured_fields=set(measured_payload))
    return payload


async def run_direct_harvest_loop(
    *,
    hass,
    store,
    cadence,
    inverter_id: str,
    cfg: dict,
    spec_holder,
    lifecycle=None,
    activity=None,
    read_now: ReadNowTrigger | None = None,
    has_battery: bool | None = None,
    clock=time.monotonic,
) -> None:
    """Single-snapshot-per-tick harvest loop mirroring readings_publisher.run_loop.

    Lifecycle: exits when hass.is_stopping is True or (when provided)
    lifecycle.active becomes False — same contract as the entity publisher.

    Cadence: interval_s is read from the shared cadence holder each tick
    (so the sender can adjust it) and clamped to sane bounds. On exception
    the loop falls back to _DEFAULT_INTERVAL_S to avoid tight retry loops.
    Before the first reading is stored, a gated or failed tick is retried on
    a short capped back-off instead (see _first_reading_backoff). The wait
    after the first stored reading adopts the cadence the sender learns from
    the server's reply to it (see _CADENCE_SETTLE_S).

    Read now: when ``read_now`` is given, the loop waits on it instead of a
    plain sleep. A request runs one extra poll and the loop then waits out the
    REST of the original interval, so the regular schedule is neither reset
    nor doubled.

    spec_holder.spec is refreshed by the cache; the loop skips a tick (with
    a debug log) when it is None so we don't attempt reads before the spec
    is ready.

    No idle sub-sampling (spec §3.4): each tick is one synchronous inverter
    read + decode, never an aggregation window.
    """
    _LOGGER.info("Direct harvest loop started for inverter %s", inverter_id)
    # Consecutive ticks skipped because no spec is loaded. A missing spec is
    # the SAME user-visible symptom as a broken one (nothing at all, for ever),
    # so it gets the same escalation instead of an eternal debug line.
    specless_ticks = 0
    lost_words = LostWords(has_battery=has_battery)

    def alive() -> bool:
        return not hass.is_stopping and (lifecycle is None or lifecycle.active)

    async def tick(period_s: float) -> dict[str, Any]:
        nonlocal specless_ticks
        waiters = read_now.begin_tick() if read_now is not None else []
        outcome: dict[str, Any] = {"inverterId": inverter_id, "missingFields": [], "detail": ""}
        try:
            spec = getattr(spec_holder, "spec", None)
            if spec is None:
                specless_ticks += 1
                report_spec_unavailable(
                    model_id=str(cfg.get("model_id", "unknown")),
                    inverter_id=inverter_id,
                    consecutive=specless_ticks,
                    activity=activity,
                )
                outcome["outcome"] = "no_spec"
                return outcome
            if specless_ticks:
                # The cache filled in — retract the warning so the
                # diagnostics sensor stops accusing a healthy install.
                specless_ticks = 0
                if activity is not None and getattr(activity, "spec_problem", None):
                    activity.clear_spec_problem()
            missing: list[str] = []
            payload = await poll_once(
                hass=hass,
                spec=spec,
                cfg=cfg,
                inverter_id=inverter_id,
                store=store,
                missing_out=missing,
                lost_words=lost_words,
            )
            if payload is None:
                outcome["outcome"] = "incomplete"
                outcome["missingFields"] = missing
                if activity is not None:
                    activity.record_ingest_skipped(
                        missing_fields=missing, entities=dict.fromkeys(missing)
                    )
                return outcome
            outcome["outcome"] = "stored"
            if activity is not None:
                # Mirror the entity run_loop call: sample_count=1, period_sec
                # from the current cadence, summary from the payload so the
                # activity dashboard shows headline fields (parity with entity
                # publisher which passes _summary_of(payload)).
                activity.record_ingest_success(
                    sample_count=1,
                    period_sec=int(period_s),
                    summary=_summary_of(payload),
                )
            return outcome
        except Exception as exc:  # noqa: BLE001  — fail-soft, retry next tick
            _LOGGER.exception("harvest %s poll failed; backing off", inverter_id)
            reason = str(exc) or type(exc).__name__
            if activity is not None:
                activity.record_ingest_failure(reason=reason)
            outcome["outcome"] = "unreachable" if _is_unreachable(exc) else "failed"
            outcome["detail"] = reason
            return outcome
        finally:
            if read_now is not None:
                read_now.end_tick(waiters, outcome)

    stored_any = False
    first_retries = 0
    while alive():
        interval_s = _clamp_interval(float(cadence.interval_s))
        result = (await tick(interval_s))["outcome"]
        first_stored = not stored_any and result == "stored"
        stored_any = stored_any or result == "stored"
        failed = result in ("unreachable", "failed")
        if not stored_any and (failed or result == "incomplete"):
            next_sleep_s = min(_first_reading_backoff(first_retries), interval_s)
            first_retries += 1
        elif failed:
            next_sleep_s = float(_DEFAULT_INTERVAL_S)
        else:
            next_sleep_s = interval_s
        # Only the wait after the first stored reading watches for the
        # server's cadence; every later wait keeps its interval.
        settle_s = float(_CADENCE_SETTLE_S) if first_stored else 0.0

        if read_now is None:
            slept_s = 0.0
            while slept_s < min(settle_s, next_sleep_s):
                step_s = min(float(_FIRST_READING_RETRY_S), next_sleep_s - slept_s)
                await asyncio.sleep(step_s)
                slept_s += step_s
                learned_s = _clamp_interval(float(cadence.interval_s))
                if learned_s != interval_s:
                    next_sleep_s = learned_s
                    break
            if next_sleep_s > slept_s:
                await asyncio.sleep(next_sleep_s - slept_s)
            continue
        started = clock()
        deadline = started + next_sleep_s
        settling = settle_s > 0
        while alive():
            now = clock()
            remaining = deadline - now
            if remaining <= 0:
                break
            settling = settling and now - started < settle_s
            if settling:
                remaining = min(remaining, float(_FIRST_READING_RETRY_S))
            woke = await read_now.wait(remaining)
            if settling:
                learned_s = _clamp_interval(float(cadence.interval_s))
                if learned_s != interval_s:
                    deadline = started + learned_s
                    settling = False
            if woke:
                extra = await tick(interval_s)
                stored_any = stored_any or extra["outcome"] == "stored"
    _LOGGER.info("Direct harvest loop stopped for inverter %s", inverter_id)
