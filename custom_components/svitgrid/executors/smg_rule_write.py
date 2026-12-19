"""An Anenji's rule writes over its EyBond collector (svitgrid D-3873).

The cloud plans each write from the inverter's settings catalogue and names
the catalogue key and the unit's identity in the payload. This module decides
what such a payload may write, with the same rules as the S3's
``smg_rule_write.c`` and the phone's ``smg_rule_write.dart``:

- a command writes only the keys of its own action, so a signed charge
  current never becomes a write to another register;
- a cloud payload must carry the unit's identity (protocol and device type);
- the SOC pair is written in the order that keeps back-to-grid below
  back-to-battery on the unit after each step when it can; protocols 1 and 2
  refuse a pair with back-to-grid at or above back-to-battery
  (``back_to_grid_not_below_back_to_battery``), Com A11 and protocol 11 take
  it (svitgrid P-72, R-105);
- a restore that names the values the rule wrote is skipped (``superseded``)
  when the unit no longer holds them, so a manual change made during the rule
  is never undone.

The island scheduler sends the same commands with values only: it runs on this
add-on, beside the unit, so it names no key and no identity. The key is then
the one the live unit's catalogue has. The ack carries the prior values as
``prevSmg<Field>`` so the scheduler keeps them for the restore.

Each write goes through ``SmgSettingsExecutor.apply``: the catalogue range,
the cross-field validation against a fresh read, and a read-back. On
protocols 1, 2 and Com A11 the rule keys are D-2304 battery rows, which take
the manual edit's checks instead (D-4097). The Com A11 SOC pair (647/648) is
not in this add-on's catalogue, so it is refused as a key the unit does not
have.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

SMG_RULE_COMMANDS = frozenset(
    {
        "set_battery_charge_current",
        "restore_battery_charge_current",
        "set_grid_charge_current",
        "restore_grid_charge_current",
        "set_smg_soc_thresholds",
        "restore_smg_soc_thresholds",
    }
)

# Half a step of the finest catalogue scale (0.1 A).
_TOLERANCE = 0.05


class SmgRuleRefused(ValueError):
    """The command may not run; the message is the reason code."""


@dataclass(frozen=True)
class _Kind:
    # Payload value, expected value and ack prior names, per written field.
    values: tuple[str, ...]
    expected: tuple[str, ...]
    priors: tuple[str, ...]
    # Payload names of the keys, and the base key each must be.
    key_fields: tuple[str, ...]
    bases: tuple[str, ...]


_CURRENT = _Kind(
    values=("batteryChargeCurrentA",),
    expected=("expectedBatteryChargeCurrentA",),
    priors=("prevSmgBatteryChargeCurrentA",),
    key_fields=("setting",),
    bases=("maxChargeCurrent",),
)
_MAINS = _Kind(
    values=("currentA",),
    expected=("expectedCurrentA",),
    priors=("prevSmgGridChargeCurrentA",),
    key_fields=("setting",),
    bases=("maxMainsChargeCurrent",),
)
_SOC = _Kind(
    values=("backToGridSoc", "backToBatterySoc"),
    expected=("expectedBackToGridSoc", "expectedBackToBatterySoc"),
    priors=("prevSmgBackToGridSoc", "prevSmgBackToBatterySoc"),
    key_fields=("backToGridSetting", "backToBatterySetting"),
    bases=("socBackToUtility", "socBackToBattery"),
)

_KINDS = {
    "battery_charge_current": _CURRENT,
    "grid_charge_current": _MAINS,
    "smg_soc_thresholds": _SOC,
}


@dataclass(frozen=True)
class SmgRuleRequest:
    kind: _Kind
    restore: bool
    # None: the island named no key; the live catalogue decides.
    keys: tuple[str, ...] | None
    values: tuple[float, ...]
    expected: tuple[float, ...] | None


def _key_is(key: str, base: str) -> bool:
    return key in (base, f"{base}P1", f"{base}P2", f"{base}A11")


def is_rule_key(key: str) -> bool:
    """Whether *key* is a catalogue key some rule command may write."""
    return any(_key_is(key, base) for kind in _KINDS.values() for base in kind.bases)


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v) if math.isfinite(v) else None


def parse_smg_rule_request(command: str, payload: dict[str, Any]) -> SmgRuleRequest:
    """The request, or ``SmgRuleRefused`` with the reason."""
    if command not in SMG_RULE_COMMANDS:
        raise SmgRuleRefused("bad_payload")
    restore = command.startswith("restore_")
    kind = _KINDS[command.split("_", 1)[1]]
    named = [payload.get(f) for f in kind.key_fields]
    keys: tuple[str, ...] | None = None
    if any(k is not None for k in named):
        if not all(isinstance(k, str) and k for k in named):
            raise SmgRuleRefused("bad_payload")
        if not all(_key_is(k, b) for k, b in zip(named, kind.bases, strict=True)):
            raise SmgRuleRefused("setting_not_allowed")
        if (
            type(payload.get("protocolNumber")) is not int
            or type(payload.get("deviceType")) is not int
        ):
            raise SmgRuleRefused("identity_required")
        keys = tuple(named)
    values = tuple(_num(payload.get(n)) for n in kind.values)
    if any(v is None for v in values):
        raise SmgRuleRefused("bad_payload")
    expected = tuple(_num(payload.get(n)) for n in kind.expected)
    return SmgRuleRequest(
        kind=kind,
        restore=restore,
        keys=keys,
        values=values,  # type: ignore[arg-type]
        expected=None if any(e is None for e in expected) else expected,  # type: ignore[arg-type]
    )


def first_index(request: SmgRuleRequest, current: list[float]) -> int:
    """The index to write first: back-to-grid while it stays below the
    battery point the unit holds now, else back-to-battery."""
    if len(request.values) < 2:
        return 0
    return 0 if request.values[0] < current[1] else 1


def superseded(request: SmgRuleRequest, current: list[float]) -> bool:
    if not request.restore or request.expected is None:
        return False
    return any(abs(c - e) > _TOLERANCE for c, e in zip(current, request.expected, strict=True))


async def run_smg_rule_write(executor, request: SmgRuleRequest) -> dict[str, Any]:
    """Run *request* through an ``SmgSettingsExecutor`` on the live link.

    Raises ``SmgRuleRefused`` when nothing may be written or a write fails;
    returns the ack body otherwise.
    """
    catalogue = {s.key: s for s in executor.settings}
    if request.keys is None:
        keys = []
        for base in request.kind.bases:
            key = next((k for k in catalogue if _key_is(k, base)), None)
            if key is None:
                raise SmgRuleRefused("no_writable_register")
            keys.append(key)
    else:
        keys = list(request.keys)
        if any(k not in catalogue for k in keys):
            raise SmgRuleRefused("no_writable_register")

    held = (await executor.read()).values
    if any(held.get(k) is None for k in keys):
        raise SmgRuleRefused("register_not_read")
    current = [float(held[k]) for k in keys]

    def body(values: list[float]) -> dict[str, float]:
        return dict(zip(keys, values, strict=True))

    def priors() -> dict[str, float]:
        return dict(zip(request.kind.priors, current, strict=True))

    if superseded(request, current):
        return {"skipped": "superseded", "settings": body(current)}

    now = list(current)
    first = first_index(request, current)
    order = [first] if len(keys) == 1 else [first, 1 - first]
    for i in order:
        setting = catalogue[keys[i]]
        write = await executor.apply(keys[i], request.values[i])
        if not write.ok:
            raise SmgRuleRefused(write.message or "write_failed")
        if write.read_back is None:
            raise SmgRuleRefused("readback_failed")
        # A battery row's current has no decimals but a 0.1 A scale.
        now[i] = (
            write.read_back
            if setting.decimals == 0 and setting.scale == 1
            else round(setting.to_display(write.read_back), 6)
        )
    return {"readBack": True, "settings": body(now), "prev": body(current), **priors()}
