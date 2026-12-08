"""Battery-power sign convention for HA-sourced inverters.

The Home Assistant "Solarman" integration exposes battery power as
DISCHARGE-positive / CHARGE-negative — the inverse of Svitgrid's convention
(charge positive, discharge negative), which every other harvester path, the
cloud, and the mobile app use.

Two coordinated flips keep every consumer correct WITHOUT touching the server:

1. CAPTURE (readings_publisher.build_reading_payload): for solarman inverters
   we negate `batteryPower` and `batteryCurrent` together, so the local SQLite
   store, and therefore the branded panel and an island station that read it,
   hold Svitgrid's convention. Otherwise a charging battery (negative HA
   value) renders as "discharging".

2. SEND (reading_sender.drain_once): we re-invert both for the same inverters
   before upload, so the cloud keeps receiving the raw discharge-positive
   values that its `home_assistant_solarman` hook already negates together
   (packages/reading-core/src/battery-sign.ts). The server contract is
   unchanged, so there is no cross-version transition window.

Not every stored row has its current flipped: a relay row stored before the
current was normalized (svitgrid D-2663), and a native-harvest row stored
before D-2950, keep the source's sign. So a row flipped at capture carries
`BATTERY_CURRENT_FLIPPED`, and only its current is flipped back, by both upload
paths and for every inverter. A native-harvest row on a spec with
`batteryPositiveIsDischarge` has its power normalized by the decoder and its
current flipped by `capture_battery_current` (harvest/engine.py), so the cloud
still receives the register's current (svitgrid D-2316, D-2950). The history upload (history_upload.fold_buckets) flips back the
current alone: the cloud's import keeps the stored power and negates the
current. The marker never leaves the store for the cloud.

Convention key: an inverter uses the discharge-positive convention iff it was
configured from a Solarman preset. All such presets are seeded (see
`scripts/seed-ha-presets.cjs`) with ids like `deye-sg04lp3-solarman-v1` and
`protocolId: 'home_assistant_solarman'`; raw `home_assistant` presets
(e.g. `anenji-*`) and manual (preset-less) inverters never contain `solarman`.
"""

from __future__ import annotations

from typing import Any

BATTERY_CURRENT_FLIPPED = "batteryCurrentFlipped"


def preset_is_discharge_positive(preset_id: str | None) -> bool:
    """True iff an inverter's preset uses the HA-Solarman discharge-positive
    battery convention (and therefore needs sign normalization)."""
    return bool(preset_id) and "solarman" in preset_id


def _negated(payload: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """Return a shallow copy of ``payload`` with each numeric field negated.

    A field that is absent or not a real number is left alone; ``bool`` is
    rejected so a stray ``True``/``False`` never gets treated as 1/0.
    """
    out = dict(payload)
    for field in fields:
        value = out.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        # -0.0 equals 0 but renders as "-0".
        out[field] = -value if value else value
    return out


def flip_battery_sign(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` with ``batteryPower`` and ``batteryCurrent`` negated together."""
    return _negated(payload, ("batteryPower", "batteryCurrent"))


def capture_battery_sign(payload: dict[str, Any]) -> dict[str, Any]:
    """A source payload in Svitgrid's convention, marked so that the upload
    paths know this row's current was flipped."""
    return {**flip_battery_sign(payload), BATTERY_CURRENT_FLIPPED: True}


def capture_battery_current(payload: dict[str, Any]) -> dict[str, Any]:
    """A native-harvest row whose power the decoder already normalized: its
    ``batteryCurrent`` negated to match, and marked so that the upload paths
    flip it back. A row without a numeric current is returned unchanged."""
    current = payload.get("batteryCurrent")
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        return payload
    return {**_negated(payload, ("batteryCurrent",)), BATTERY_CURRENT_FLIPPED: True}


def without_marker(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` without the store-only marker, signs untouched."""
    return {k: v for k, v in payload.items() if k != BATTERY_CURRENT_FLIPPED}


def restore_battery_current(payload: dict[str, Any]) -> dict[str, Any]:
    """A stored row with the source's own ``batteryCurrent`` sign and without
    the marker. A row that carries no marker is returned unchanged."""
    if BATTERY_CURRENT_FLIPPED not in payload:
        return payload
    return without_marker(_negated(payload, ("batteryCurrent",)))


def restore_battery_sign(payload: dict[str, Any]) -> dict[str, Any]:
    """A stored row as the live sender uploads it: discharge-positive power and
    current. An unmarked row's current is already in the source's sign."""
    return _negated(restore_battery_current(payload), ("batteryPower",))
