"""Tuya Wi-Fi power clamps (svitgrid D-2592): what their data points mean, and
the energy of the station's day.

With the cloud, the host posts a clamp's raw numbers and the server gives them
a meaning. On an island the app reads the clamp from Home Assistant, so this
is a port of the server's `services/api/src/services/tuya-meter.ts`. Change
both together. The map is the public `tuya-local` definition of the OWON
PC321-TY. It has not been compared with a real clamp yet.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

# More than any house draws: a value past it is a decoding error.
_MAX_POWER_W = 300_000
# A gap over midnight longer than this adds nothing: its energy belongs to no
# one day.
_MIDNIGHT_GAP = timedelta(minutes=30)
_PHASES = {"a": 100, "b": 110, "c": 120}
_DATA_POINT = re.compile(r"[0-9]{1,3}")


def raw_numbers(dps: dict[str, Any]) -> dict[str, int | float]:
    """The numbers of a status or a push, by data point."""
    return {
        k: v
        for k, v in dps.items()
        if isinstance(k, str)
        and _DATA_POINT.fullmatch(k)
        and isinstance(v, int | float)
        and not isinstance(v, bool)
        and math.isfinite(v)
    }


def _defined(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def meter_from_dps(dps: dict[str, int | float]) -> dict[str, Any]:
    """A clamp's values. One that the clamp did not send is absent, never 0.
    Power is negative when it flows back to the grid."""

    def power(dp: int) -> float | None:
        v = dps.get(str(dp))
        return v if v is not None and abs(v) <= _MAX_POWER_W else None

    def counter(dp: int) -> float | None:
        # Counters are in 0.01 kWh.
        v = dps.get(str(dp))
        return v * 10 if v is not None and v >= 0 else None

    phases: dict[str, dict[str, Any]] = {}
    for name, base in _PHASES.items():
        volts = dps.get(str(base + 1))
        phase = _defined(
            {
                "powerW": power(base + 3),
                "voltageV": volts / 10 if volts is not None else None,
                "currentMa": dps.get(str(base + 2)),
            }
        )
        if phase:
            phases[name] = phase
    total = power(133)
    powers = [p["powerW"] for p in phases.values() if "powerW" in p]
    if total is None and "133" not in dps and powers:
        total = sum(powers)
    return _defined(
        {
            "powerW": total,
            "currentMa": dps.get("132"),
            "consumedWh": counter(131),
            "exportedWh": counter(139),
            "phases": phases,
        }
    )


def next_meter_state(
    prev: dict[str, Any] | None,
    meter: dict[str, Any],
    at: datetime,
    day_of: Callable[[datetime], str],
) -> dict[str, Any]:
    """The state after `meter`, read at `at`. Today's energy is what the
    clamp's counters moved since the previous reading. A counter that went
    down has restarted: the step adds nothing, and counting goes on from the
    new value."""
    prev = prev or {}
    prev_at = _parse(prev.get("at"))
    if prev_at is not None and prev_at >= at:
        return prev
    day = day_of(at)
    same_day = prev.get("day") == day
    joined = same_day or (prev_at is not None and at - prev_at <= _MIDNIGHT_GAP)

    def today(counter: str, total: str) -> float | None:
        now, before = meter.get(counter), prev.get(counter)
        if now is None and before is None:
            return None
        step = max(0, now - before) if joined and now is not None and before is not None else 0
        return (prev.get(total) or 0 if same_day else 0) + step

    return _defined(
        {
            **meter,
            # A reading without a counter keeps the last one, for the next step.
            "consumedWh": meter.get("consumedWh", prev.get("consumedWh")),
            "exportedWh": meter.get("exportedWh", prev.get("exportedWh")),
            "at": at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "day": day,
            "consumedTodayWh": today("consumedWh", "consumedTodayWh"),
            "exportedTodayWh": today("exportedWh", "exportedTodayWh"),
        }
    )


def stored_state(raw: Any) -> dict[str, Any] | None:
    """A state from this integration's storage, or None when it is damaged."""
    if not isinstance(raw, dict) or _parse(raw.get("at")) is None:
        return None
    numbers = ("consumedWh", "exportedWh", "consumedTodayWh", "exportedTodayWh")
    if any(k in raw and not _is_number(raw[k]) for k in numbers):
        return None
    return raw


def _is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _parse(v: Any) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        at = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None
