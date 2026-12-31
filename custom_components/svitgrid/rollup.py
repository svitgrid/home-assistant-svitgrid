"""Pure aggregation for raw->hourly->daily roll-ups (Sub-project 1)."""

from __future__ import annotations

from typing import Any, NamedTuple

from .const import DAILY_COUNTER_FIELDS, INSTANTANEOUS_FIELDS, PEAK_FIELDS

# `edge_reading_pipeline` stores the readings of a Svitgrid board with these.
_CLOUD_NAMES = {
    "dailyGridImportEnergy": "dailyImportEnergy",
    "dailyGridExportEnergy": "dailyExportEnergy",
}


class Integral(NamedTuple):
    """How the energy of a daily counter is computed from the stored power."""

    # In the `energy` of an hour: its energy in kWh, for an hour in which the
    # inverter told no such counter. In the `energy` of a day: the mark that the
    # counter beside it was computed from those hours. The cloud's name.
    name: str
    power: str
    # 1 or -1: the sign that this power has while it adds to this energy.
    sign: int


# By daily counter. The signs are the store's: charge is positive. Grid import and
# export come from counters only: `gridPower` of some string inverters is their own
# output, and a settlement takes these energies (svitgrid D-3743).
INTEGRALS = {
    "dailyPvEnergy": Integral("pvEnergyIntegrated", "pvPower", 1),
    "dailyLoadEnergy": Integral("loadEnergyIntegrated", "loadPower", 1),
    "dailyBatteryChargeEnergy": Integral("batteryChargeEnergyIntegrated", "batteryPower", 1),
    "dailyBatteryDischargeEnergy": Integral("batteryDischargeEnergyIntegrated", "batteryPower", -1),
}
_INTEGRAL_NAMES = frozenset(i.name for i in INTEGRALS.values())


def counters_of(energy: dict[str, float]) -> dict[str, float]:
    """The `energy` of a day without what was computed: the inverter's own."""
    computed = {c for c, integral in INTEGRALS.items() if integral.name in energy}
    return {f: v for f, v in energy.items() if f not in computed | _INTEGRAL_NAMES}


def _counter(payload: dict[str, Any], field: str) -> float | None:
    """A daily counter of one reading, under the add-on's name or the cloud's."""
    for name in (field, _CLOUD_NAMES.get(field)):
        if isinstance(value := payload.get(name), (int, float)):
            return value
    return None


# As in the cloud (`firstPostResetIndex`): only a drop so soon after midnight is
# the start of the inverter's own day, and only from a level above 1 kWh.
RESET_WINDOW_HOURS = 4
_LEVEL_KWH = 1


def last_totals(payloads: list[dict[str, Any]]) -> dict[str, float]:
    """Each daily counter at the end of these readings, the oldest first. The
    highest of the last three, because one of them can be bad."""
    out: dict[str, float] = {}
    for f in DAILY_COUNTER_FIELDS:
        last: list[float] = []
        for payload in reversed(payloads):
            if (v := _counter(payload, f)) is not None:
                last.append(v)
                if len(last) == 3:
                    break
        if last:
            out[f] = max(last)
    return out


def drop_totals_of_yesterday(
    day: list[tuple[str, dict[str, Any]]], yesterday: dict[str, float], until: str
) -> None:
    """Takes out of the first readings of a local day the counters that are still
    the total of the day before: the clock of the inverter is slow (D-3743).

    `day` is its readings by time, `yesterday` the `last_totals` before it. The
    new day of a counter begins at the first two readings in a row under half of
    yesterday's total, before `until`. With a right clock these are the first two,
    and nothing goes. One low reading alone is a bad one. The cloud stores no
    readings, so there two counters have to fall together instead.
    """
    for f, total in yesterday.items():
        if total <= _LEVEL_KWH:
            continue
        old: list[dict[str, Any]] = []
        low: dict[str, Any] | None = None
        for ts, payload in day:
            if (v := _counter(payload, f)) is None:
                continue
            if v >= total / 2:
                if low is not None:
                    old.append(low)
                    low = None
                if ts >= until:
                    break
                old.append(payload)
            elif low is None:
                if ts >= until:
                    break
                low = payload
            else:
                for stale in old:
                    stale.pop(f, None)
                    stale.pop(_CLOUD_NAMES.get(f), None)
                break


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    payloads = [r["payload"] for r in rows]
    avgs: dict[str, float] = {}
    for f in INSTANTANEOUS_FIELDS:
        vals = [p[f] for p in payloads if isinstance(p.get(f), (int, float))]
        if vals:
            avgs[f] = sum(vals) / len(vals)
    peaks: dict[str, float] = {}
    for f in PEAK_FIELDS:
        vals = [p[f] for p in payloads if isinstance(p.get(f), (int, float))]
        if vals:
            peaks[f] = max(vals)
    energy: dict[str, float] = {}
    for f in DAILY_COUNTER_FIELDS:
        vals = [v for p in payloads if (v := _counter(p, f)) is not None]
        if vals:
            energy[f] = max(vals)
    return {"sample_count": len(payloads), "avgs": avgs, "peaks": peaks, "energy": energy}


def aggregate_hour(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """`aggregate` of one hour, with its `INTEGRALS`.

    The cloud's rule (`foldHourAccumulator`, `legacy_mean`): the mean power of
    each 5 minutes has one vote, however many readings it holds, and the hour's
    mean counts for the whole hour. A gap inside an hour is filled by that, and
    an hour without readings adds nothing. An hour with charge and discharge has
    only its net.
    """
    agg = aggregate(rows)
    means: dict[str, float] = {}
    for counter, integral in INTEGRALS.items():
        if counter in agg["energy"] or integral.power not in agg["avgs"]:
            continue
        if integral.power not in means:
            means[integral.power] = _mean_of_5_minutes(rows, integral.power)
        agg["energy"][integral.name] = _kwh_of_hour(means[integral.power], integral)
    return agg


def keep_counters(energy: dict[str, float], stored: dict[str, float]) -> None:
    """Puts the counters of a stored hour back into its `energy`. One that the
    stored hour lacks stays: an older version did not read all of them."""
    for f in DAILY_COUNTER_FIELDS & stored.keys():
        energy[f] = stored[f]
        if integral := INTEGRALS.get(f):
            energy.pop(integral.name, None)


def _mean_of_5_minutes(rows: list[dict[str, Any]], power: str) -> float:
    buckets: dict[str, list[float]] = {}
    for payload in (r["payload"] for r in rows):
        if isinstance(watts := payload.get(power), (int, float)):
            ts = payload["timestamp"]
            buckets.setdefault(f"{ts[:14]}{int(ts[14:16]) // 5}", []).append(watts)
    means = [sum(watts) / len(watts) for watts in buckets.values()]
    return sum(means) / len(means)


def _kwh_of_hour(mean_watts: float, integral: Integral) -> float:
    return max(0.0, mean_watts * integral.sign) / 1000


def hour_kwh(hour: dict[str, Any], integral: Integral) -> float | None:
    """The computed energy of a stored hour, or None when it has no such power.
    An hour that an older version stored has only its mean power."""
    stored = hour["energy"].get(integral.name)
    if stored is None and integral.power in hour["avgs"]:
        return _kwh_of_hour(hour["avgs"][integral.power], integral)
    return stored


def merge_day(
    hourly: list[dict[str, Any]],
    *,
    told: set[str],
    whole: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """`merge_hourly` of one day. For each daily counter that the inverter does
    not have, the day gets the sum of its hours (svitgrid D-3743), as in the
    cloud. Without a stored power there is no sum, and never a 0.

    `told` is the counters that the inverter told before this day. Then a day
    without one stays without, as ever. `whole` leaves out the hour that still
    runs, because the sum takes each hour as a whole one.
    """
    day = merge_hourly(hourly)
    for counter, integral in INTEGRALS.items():
        if counter in day["energy"] or counter in told:
            continue
        hours = [hour_kwh(h, integral) for h in (hourly if whole is None else whole)]
        if any(kwh is not None for kwh in hours):
            total = sum(kwh for kwh in hours if kwh is not None)
            day["energy"] |= {counter: total, integral.name: total}
    return day


def merge_hourly(hourly: list[dict[str, Any]]) -> dict[str, Any]:
    avgs: dict[str, float] = {}
    fields = {f for h in hourly for f in h["avgs"]}
    for f in fields:
        num = sum(h["avgs"][f] * h["sample_count"] for h in hourly if f in h["avgs"])
        den = sum(h["sample_count"] for h in hourly if f in h["avgs"]) or 1
        avgs[f] = num / den
    peaks: dict[str, float] = {}
    for f in {f for h in hourly for f in h["peaks"]}:
        peaks[f] = max(h["peaks"][f] for h in hourly if f in h["peaks"])
    energy: dict[str, float] = {}
    for f in {f for h in hourly for f in h["energy"]} - _INTEGRAL_NAMES:
        energy[f] = max(h["energy"][f] for h in hourly if f in h["energy"])
    return {
        "sample_count": sum(h["sample_count"] for h in hourly),
        "avgs": avgs,
        "peaks": peaks,
        "energy": energy,
    }
