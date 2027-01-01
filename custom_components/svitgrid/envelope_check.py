"""The signed-envelope check on a cloud command (svitgrid D-1939).

The admin signature covers ``signedEventData`` only, and the poller then runs
the UNSIGNED top-level ``command`` with its ``payload``. A cloud holding any
old signed envelope could therefore run any inverter command here. This check
asks the verified envelope three questions, as the S3 (``envelope_check.c``)
and the mobile harvester (``envelope_check.dart``) do:

- Is the command in its ``authorizedCommands``? An envelope with no such list
  but a string ``command`` (an owner's tap) authorizes exactly that command.
- Does its ``inverterId`` name the target, the command's
  ``payload.inverterId``?
- Is it still inside its ``validUntil``?

A ``planner_delegation`` envelope fails ``planner_delegation`` and nothing
else (svitgrid D-1714): the planner's delegation was removed on 2026-11-21,
and one valid delegation would otherwise pass any signed write on the
inverters it lists. Every level refuses it, ``off`` included, with the reason
``command_mismatch``. This check runs only after the signature verified
against a held trusted key.

What any other failure does depends on the enforcement level. ``off`` (the
poll's ``envelopeEnforce`` is false) runs the command and only reports the
failure in the ack's ``envelopeCheck``. ``switch`` (it is true) refuses on the board's
ENVELOPE_ENFORCE_MASK. ``always`` is the S3's always-enforce build; the add-on
has no such build, and the level is here so the shared cases pin all three.

The cloud's rules are ``envelopeFailures`` and ``envelopeVerdict`` in
``services/api/src/services/envelope-replay.ts``. Both are held to
``tests/fixtures/envelope_enforcement_cases.json``, vendored from
``packages/inverter_protocol/fixtures`` in the monorepo.
"""

from __future__ import annotations

import calendar
import datetime
import math
import re
from typing import Any

# Check names, in the board's fixed order.
CHECK_ORDER = (
    # D-1714: a removed planner delegation, refused at every level.
    "planner_delegation",
    "authorized_commands_missing",
    "command_not_authorized",
    "inverter_id_missing",
    "inverter_mismatch",
    "valid_until_missing",
    "envelope_no_clock",
    "envelope_expired",
)
_VALIDITY = frozenset({"valid_until_missing", "envelope_no_clock", "envelope_expired"})

# ENVELOPE_ENFORCE_OFF_MASK: refused even with the server's switch off (D-1714).
_ENFORCED_OFF = frozenset({"planner_delegation"})
# ENVELOPE_ENFORCE_MASK: what the server's switch refuses.
_ENFORCED_SWITCH = frozenset(
    {"planner_delegation", "command_not_authorized", "valid_until_missing", "envelope_no_clock"}
)
# ENVELOPE_ENFORCE_ALWAYS_MASK.
_ENFORCED_ALWAYS = frozenset(CHECK_ORDER)

LEVEL_OFF = "off"
LEVEL_SWITCH = "switch"
LEVEL_ALWAYS = "always"

ACTION_RUN = "run"
ACTION_REFUSE = "refuse"
ACTION_RETRY_LATER = "retry_later"

# What envelope_parse_iso8601_utc accepts: toIso8601String() and toISOString().
_ISO_UTC = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?"
    r"(?:Z|([+-])(\d{2}):(\d{2}))$"
)


def parse_iso8601_utc(value: Any) -> int | None:
    """Whole UTC epoch seconds of ``value``, or None for anything the board
    would not parse. The fraction is dropped, as on the board."""
    if not isinstance(value, str):
        return None
    m = _ISO_UTC.match(value)
    if m is None:
        return None
    y, mo, d, h, mi, se = (int(g) for g in m.groups()[:6])
    if not (1 <= mo <= 12 and 1 <= d <= 31 and h <= 23 and mi <= 59 and se <= 60):
        return None
    offset_s = 0
    if m.group(7):
        oh, om = int(m.group(8)), int(m.group(9))
        if oh > 23 or om > 59:
            return None
        offset_s = (-1 if m.group(7) == "-" else 1) * (oh * 3600 + om * 60)
    return calendar.timegm((y, mo, d, h, mi, se, 0, 0, 0)) - offset_s


def envelope_failures(
    signed_event_data: Any,
    command: str,
    target_inverter_id: str | None,
    now_epoch_s: int | None,
    *,
    clock_set: bool = True,
) -> list[str]:
    """The checks ``command`` fails, in :data:`CHECK_ORDER`; empty when all
    hold. An empty ``target_inverter_id`` skips the inverter check. A
    ``now_epoch_s`` of None skips the validity checks."""
    sed = signed_event_data if isinstance(signed_event_data, dict) else {}
    # D-1714: whatever a planner delegation lists, it authorizes nothing.
    if sed.get("type") == "planner_delegation":
        return ["planner_delegation"]
    failed: set[str] = set()

    authorized = sed.get("authorizedCommands")
    own = sed.get("command")
    if not isinstance(authorized, list) and isinstance(own, str):
        if own != command:
            failed.add("command_not_authorized")
    elif not isinstance(authorized, list):
        failed.add("authorized_commands_missing")
    elif command not in authorized:
        failed.add("command_not_authorized")

    one = sed.get("inverterId")
    if not (isinstance(one, str) and one != ""):
        failed.add("inverter_id_missing")
    elif target_inverter_id and one != target_inverter_id:
        failed.add("inverter_mismatch")

    if now_epoch_s is not None:
        until = parse_iso8601_utc(sed.get("validUntil"))
        if until is None:
            failed.add("valid_until_missing")
        elif not clock_set:
            failed.add("envelope_no_clock")
        elif now_epoch_s >= until:
            failed.add("envelope_expired")

    return [n for n in CHECK_ORDER if n in failed]


def envelope_verdict(
    failed: list[str], command: str, signed_event_data: Any, level: str
) -> tuple[str, str | None]:
    """``(action, reason)`` for a verified command that fails ``failed``.

    ``reason`` is the refusal's ack reason, and None unless the action is
    :data:`ACTION_REFUSE`. A restore runs without a clock (and, at
    ``always``, on an expired envelope), so the inverter is always put back.
    Any other level than ``switch`` and ``always`` is ``off``, which refuses
    only a planner delegation (D-1714). ``signed_event_data`` is unused and
    kept for the callers.
    """
    if level == LEVEL_ALWAYS:
        mask = _ENFORCED_ALWAYS
    elif level == LEVEL_SWITCH:
        mask = _ENFORCED_SWITCH
    else:
        mask = _ENFORCED_OFF
    enforced = [n for n in CHECK_ORDER if n in failed and n in mask]
    if command.startswith("restore_"):
        exempt = (
            {"envelope_no_clock", "envelope_expired"}
            if level == LEVEL_ALWAYS
            else {"envelope_no_clock"}
        )
        enforced = [n for n in enforced if n not in exempt]
    if not enforced:
        return ACTION_RUN, None
    if enforced == ["envelope_no_clock"]:
        return ACTION_RETRY_LATER, None
    first = enforced[0]
    if first == "planner_delegation":
        # A reason the app already explains (board_refusal_text.dart).
        return ACTION_REFUSE, "command_mismatch"
    return ACTION_REFUSE, first if first.startswith("envelope_") else f"envelope_{first}"


def envelope_shape(signed_event_data: Any) -> str:
    """The envelope's ``type``, or ``untyped``."""
    t = signed_event_data.get("type") if isinstance(signed_event_data, dict) else None
    return t if isinstance(t, str) and t else "untyped"


def envelope_check_report(
    failed: list[str],
    signed_event_data: Any,
    command: str,
    signing_key_id: str | None,
    now_epoch_s: int | None,
) -> dict[str, Any] | None:
    """The ack's ``envelopeCheck``, or None when nothing failed: names, shape
    and key id, never key material or payload values. A validity failure adds
    ``eventId`` (the envelope's scenarioId) and, when expired, ``expiredAgoS``.
    """
    if not failed:
        return None
    sed = signed_event_data if isinstance(signed_event_data, dict) else {}
    report: dict[str, Any] = {
        "failed": list(failed),
        "command": command,
        "shape": envelope_shape(sed),
        "signingKeyId": signing_key_id or "",
    }
    if any(f in _VALIDITY for f in failed):
        sid = sed.get("scenarioId")
        report["eventId"] = sid if isinstance(sid, str) else ""
        until = parse_iso8601_utc(sed.get("validUntil"))
        if "envelope_expired" in failed and until is not None and now_epoch_s is not None:
            report["expiredAgoS"] = now_epoch_s - until
    return report


# ── svitgrid D-1714: the value check and the signed window ───────────────
#
# A port of services/api/src/signing/value-bounds.ts and of the board's
# envelope_check_value_bounds / envelope_check_signed_window. The vendored
# tests/fixtures/value-bounds-vectors.json (its ``_comment`` is the
# specification) holds the four twins to the same answers.

#: Names :func:`value_bounds_failures` reports, in the vectors' fixed order.
VALUE_BOUNDS_CHECK_ORDER = (
    "value_bounds_missing",
    "value_bounds_command_missing",
    "value_out_of_bounds",
    "envelope_outside_window",
)
#: Refused at every enforcement level; ``value_bounds_missing`` is report only.
VALUE_BOUNDS_REFUSED = frozenset(
    {"value_bounds_command_missing", "value_out_of_bounds", "envelope_outside_window"}
)

# Board-level commands: they sign no bounds (the board's
# envelope_command_is_device_scoped).
_DEVICE_SCOPED = frozenset(
    {
        "permit_join",
        "factory_reset",
        "zigbee_factory_reset",
        "set_island_endpoint",
        "clear_island_endpoint",
    }
)


def value_bounds_refusal(failed: list[str]) -> str | None:
    """``envelope_<first refusable check>`` for the ack's reason, or None.
    ``envelope_outside_window`` is not prefixed twice."""
    for name in VALUE_BOUNDS_CHECK_ORDER:
        if name in failed and name in VALUE_BOUNDS_REFUSED:
            return name if name.startswith("envelope_") else f"envelope_{name}"
    return None


def value_bounds_target_id(command: dict[str, Any], cmd_type: str) -> str | None:
    """The id a ``byTarget`` entry names: the command's smartDeviceId for
    ``set_state``, chargerId for ``evse_*``, else inverterId. Read from the
    command, then from its payload (where this poller reads inverterId)."""
    if cmd_type == "set_state":
        key = "smartDeviceId"
    elif cmd_type.startswith("evse_"):
        key = "chargerId"
    else:
        key = "inverterId"
    payload = command.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    # The inverter that runs the command is the payload's (the id the poller
    # looks the executor up by); the other ids are the command's own.
    sources = (payload, command) if key == "inverterId" else (command, payload)
    for source in sources:
        v = source.get(key)
        if isinstance(v, str):
            return v
    return None


def _scalar(v: Any) -> int | float | str | None:
    """true is 1 and false is 0; a string stays a string; else not comparable."""
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else None
    if isinstance(v, str):
        return v
    return None


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _scalar_eq(a: Any, b: Any) -> bool:
    # A string never equals a number; 50.0 equals 50.
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str) and a == b
    return a == b


def _satisfies(limit: Any, value: Any) -> bool:
    if not isinstance(limit, dict) or not limit:
        return False
    if any(n not in ("eq", "max", "min", "oneOf") for n in limit):
        return False
    # A limit with only min is invalid: a floor with no ceiling.
    if "min" in limit and "max" not in limit and "eq" not in limit and "oneOf" not in limit:
        return False
    v = _scalar(value)
    if v is None:
        return False
    if "eq" in limit:
        e = _scalar(limit["eq"])
        if e is None or not _scalar_eq(v, e):
            return False
    if "max" in limit and (isinstance(v, str) or not _is_num(limit["max"]) or v > limit["max"]):
        return False
    if "min" in limit and (isinstance(v, str) or not _is_num(limit["min"]) or v < limit["min"]):
        return False
    if "oneOf" in limit:
        members = limit["oneOf"]
        if not isinstance(members, list):
            return False
        scalars = [_scalar(m) for m in members]
        if any(m is None for m in scalars):
            return False
        if not any(_scalar_eq(v, m) for m in scalars):
            return False
    return True


def _read_key(payload: dict[str, Any], key: str) -> tuple[bool, bool, Any]:
    """``(valid, found, value)``: a plain key, or a one-level ``parent.child``."""
    parts = key.split(".")
    if len(parts) > 2 or any(x == "" for x in parts):
        return False, False, None
    if len(parts) == 1:
        return (True, True, payload[key]) if key in payload else (True, False, None)
    parent = payload.get(parts[0])
    if not isinstance(parent, dict) or parts[1] not in parent:
        return True, False, None
    return True, True, parent[parts[1]]


def _optional_match(
    sed: dict[str, Any], command: str, target_id: str | None, payload: dict[str, Any]
) -> bool:
    """A sale may omit the whole feed-in group. A partial group is invalid."""
    groups = sed.get("optionalBounds", {})
    if not isinstance(groups, dict):
        return False
    limits = groups.get(command, {})
    if not isinstance(limits, dict):
        return False
    if "byTarget" in limits:
        by = limits["byTarget"]
        if not isinstance(by, dict) or target_id is None:
            return False
        limits = by.get(target_id, {})
        if not isinstance(limits, dict):
            return False
    present = 0
    for key, limit in limits.items():
        valid, found, value = _read_key(payload, key)
        if not valid:
            return False
        if found:
            if not _satisfies(limit, value):
                return False
            present += 1
    return present in (0, len(limits))


def _integer(value: Any) -> bool:
    return _is_num(value) and int(value) == value


def _packed_time(value: Any, *, end: bool = False) -> int | None:
    if end and value == 2400:
        return 0
    if _integer(value) and 0 <= value <= 2359 and value % 100 < 60:
        return int(value)
    return None


def _contains_time(start: int, end: int, at: int) -> bool:
    return start <= at < end if start < end else start > end and (at >= start or at < end)


def _within_power(watts: Any, cap: Any) -> bool:
    return _integer(watts) and _is_num(cap) and 0 <= watts <= cap


def _slot_match(slot: Any, payload: dict[str, Any]) -> bool:
    """Check the exact selectors or every row overlapping this signed window."""
    if not isinstance(slot, dict):
        return False
    start = _packed_time(slot.get("slotStart"))
    end = _packed_time(slot.get("slotEnd"), end=True)
    grid = _scalar(slot.get("gridChargeEnabled"))
    soc = slot.get("gridChargeSoc")
    index = slot.get("slotIndex")
    if (
        start is None
        or end is None
        or grid not in (0, 1)
        or not _integer(index)
        or not 0 <= index <= 5
        or not isinstance(slot.get("disableOtherSlots"), bool)
        or not _integer(soc)
        or not _is_num(payload.get("gridChargeSoc"))
        or payload["gridChargeSoc"] != soc
        or _scalar(payload.get("gridChargeEnabled")) != grid
        or (
            "powerLimit" in slot
            and not _within_power(payload.get("powerLimit"), slot["powerLimit"])
        )
    ):
        return False
    if "prevSlots" not in payload:
        return payload.get("disableOtherSlots") is slot["disableOtherSlots"] and all(
            _is_num(payload.get(k)) and payload[k] == slot[k]
            for k in ("slotIndex", "slotStart", "slotEnd")
        )
    rows = payload["prevSlots"]
    if (
        not isinstance(rows, list)
        or len(rows) != 6
        or start == end
        or any(k in payload for k in ("slotIndex", "slotStart", "slotEnd", "disableOtherSlots"))
        or not all(isinstance(r, dict) for r in rows)
    ):
        return False
    matched = False
    for i, row in enumerate(rows):
        a = _packed_time(row.get("start"))
        b = _packed_time(row.get("end"), end=True)
        # Equal starts mean an unused row. Check its recorded interval too,
        # but only a row of positive duration can cover the signed window.
        next_start = rows[(i + 1) % 6].get("start")
        if a is None or b is None or next_start not in (a, b):
            return False
        if a == b or not (_contains_time(a, b, start) or _contains_time(start, end, a)):
            continue
        enable = row.get("enable")
        if (
            not _is_num(row.get("soc"))
            or row["soc"] != soc
            or not _integer(enable)
            or not 0 <= enable <= 65535
            or int(enable) & 1 != grid
            or ("powerLimit" in slot and not _within_power(row.get("power"), slot["powerLimit"]))
        ):
            return False
        if a != next_start:
            matched = True
    return matched


def _value_bounds_expected(sed: dict[str, Any], command: str) -> bool:
    """Whether a missing ``valueBounds`` counts: only a rule or event envelope
    signs bounds (the board's vb_expected)."""
    if command in _DEVICE_SCOPED:
        return False
    t = sed.get("type")
    if isinstance(t, str):
        return t == "scenario"
    return isinstance(sed.get("authorizedCommands"), list) and "command" not in sed


def _check_value_bounds(
    sed: dict[str, Any], command: str, target_id: str | None, payload: dict[str, Any]
) -> list[str]:
    if command.startswith("restore_"):
        return []
    vb = sed.get("valueBounds")
    if vb is None:
        return ["value_bounds_missing"] if _value_bounds_expected(sed, command) else []
    if not isinstance(vb, dict) or not isinstance(vb.get(command), dict):
        return ["value_bounds_command_missing"]
    entry = vb[command]
    if "byTarget" in entry:
        by = entry["byTarget"]
        if not isinstance(by, dict) or target_id is None or not isinstance(by.get(target_id), dict):
            return ["value_bounds_command_missing"]
        limits = by[target_id]
    else:
        limits = entry
    p = payload if isinstance(payload, dict) else {}
    for key, limit in limits.items():
        valid, found, value = _read_key(p, key)
        if not valid or not found or not _satisfies(limit, value):
            return ["value_out_of_bounds"]
    if not _optional_match(sed, command, target_id, p):
        return ["value_out_of_bounds"]
    if command == "set_battery_charge" and "signedSlots" in sed:
        slots = sed["signedSlots"]
        if not isinstance(slots, list) or not any(_slot_match(s, p) for s in slots):
            return ["value_out_of_bounds"]
    return []


# POSIX TZ, M rules only, in pure code: no TZ environment change.

_TZ_NAME = r"(?:<[^>]+>|[A-Za-z]{3,})"
_TZ_OFFSET = r"[+-]?\d{1,2}(?::\d{2}(?::\d{2})?)?"
_TZ_RE = re.compile(
    rf"^({_TZ_NAME})({_TZ_OFFSET})(?:({_TZ_NAME})({_TZ_OFFSET})?,([^,]+),([^,]+))?$"
)
_HMS_RE = re.compile(r"^([+-]?)(\d{1,3})(?::(\d{2})(?::(\d{2}))?)?$")
_RULE_RE = re.compile(r"^M(\d{1,2})\.(\d)\.(\d)(?:/([+-]?\d{1,3}(?::\d{2}(?::\d{2})?)?))?$")


def _hms(s: str) -> int | None:
    m = _HMS_RE.match(s)
    if m is None:
        return None
    secs = int(m.group(2)) * 3600 + int(m.group(3) or 0) * 60 + int(m.group(4) or 0)
    return -secs if m.group(1) == "-" else secs


def _tz_rule(s: str) -> tuple[int, int, int, int] | None:
    m = _RULE_RE.match(s)
    if m is None:
        return None
    month, week, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if month < 1 or month > 12 or week < 1 or week > 5 or day > 6:
        return None
    time_s = 7200 if m.group(4) is None else _hms(m.group(4))
    if time_s is None:
        return None
    return month, week, day, time_s


def _days_from_civil(y: int, m: int, d: int) -> int:
    return datetime.date(y, m, d).toordinal() - _EPOCH_ORDINAL


_EPOCH_ORDINAL = datetime.date(1970, 1, 1).toordinal()


def _rule_s(year: int, rule: tuple[int, int, int, int]) -> int:
    month, week, day, time_s = rule
    dow1 = (_days_from_civil(year, month, 1) + 4) % 7
    d = 1 + ((day - dow1 + 7) % 7) + 7 * (week - 1)
    dim = calendar.monthrange(year, month)[1]
    while d > dim:
        d -= 7
    return _days_from_civil(year, month, d) * 86400 + time_s


def _utc_offset_s(tz: str, now_s: int) -> int | None:
    m = _TZ_RE.match(tz)
    if m is None:
        return None
    std_off = _hms(m.group(2))
    if std_off is None:
        return None
    std = -std_off  # POSIX offsets count west of UTC: EET-2 is UTC+2.
    if m.group(3) is None:
        return std
    dst = std + 3600
    if m.group(4) is not None:
        o = _hms(m.group(4))
        if o is None:
            return None
        dst = -o
    start, end = _tz_rule(m.group(5)), _tz_rule(m.group(6))
    if start is None or end is None:
        return None
    year = datetime.datetime.fromtimestamp(now_s + std, datetime.UTC).year
    # The start time is in standard time, the end time in daylight time.
    start_utc = _rule_s(year, start) - std
    end_utc = _rule_s(year, end) - dst
    if start_utc < end_utc:
        in_dst = start_utc <= now_s < end_utc
    else:
        in_dst = not (end_utc <= now_s < start_utc)
    return dst if in_dst else std


_DAY_S = 86400
_MARGIN_S = 5 * 60
_HM_RE = re.compile(r"^(\d{2}):(\d{2})$")


def _parse_hm(s: Any, allow24: bool = False) -> int | None:
    if not isinstance(s, str):
        return None
    if allow24 and s == "24:00":
        return _DAY_S
    m = _HM_RE.match(s)
    if m is None:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return (h * 60 + mi) * 60


def _day_allowed(w: dict[str, Any], day_no: int) -> bool:
    ymd = (datetime.date(1970, 1, 1) + datetime.timedelta(days=day_no)).isoformat()
    sd, ed = w.get("startDate"), w.get("endDate")
    start_date = sd if isinstance(sd, str) and sd != "" else None
    end_date = ed if isinstance(ed, str) and ed != "" else None
    if start_date and ymd < start_date:
        return False
    if end_date and ymd > end_date:
        return False
    rec = w.get("recurrence")
    if rec == "daily":
        return True
    if rec == "none":
        return start_date is None or ymd == start_date
    if rec in ("weekly", "custom"):
        raw = w.get("weekdays")
        days = raw if isinstance(raw, list) else []
        if not days:
            return True
        dow = (day_no + 4) % 7  # 1970-01-01 was a Thursday
        # math.fmod truncates toward zero, as JavaScript's % does.
        return any(_is_num(d) and math.fmod(d, 7) == dow for d in days)
    return False


def _window_exempt(command: str, payload: dict[str, Any]) -> bool:
    if command.startswith("restore_") or command == "evse_stop":
        return True
    if command == "set_state":
        on = payload.get("on") if isinstance(payload, dict) else None
        return on is False or (_is_num(on) and on == 0)
    return False


def _check_signed_window(
    sed: dict[str, Any], command: str, payload: dict[str, Any], now_s: int
) -> list[str]:
    w = sed.get("signedWindow")
    if not isinstance(w, dict):
        return []
    if _window_exempt(command, payload):
        return []
    if w.get("recurrence") == "always":
        return []
    tz = w.get("tz")
    if not isinstance(tz, str):
        return []
    offset = _utc_offset_s(tz, now_s)
    if offset is None:
        return []
    if w.get("recurrence") not in ("none", "daily", "weekly", "custom"):
        return []
    start_s = _parse_hm(w.get("startTime"))
    end_s = _parse_hm(w.get("endTime"), True)
    if start_s is None or end_s is None:
        return []
    wall = now_s + offset
    today = wall // _DAY_S
    length = _DAY_S + end_s if end_s <= start_s else end_s
    # Existing windows use the day they start. Calendar filters follow the
    # station's current date after midnight. Early starts can belong to tomorrow.
    days = w.get("calendarDays")
    if "calendarDays" in w and (
        not isinstance(days, dict) or days.get("recurrence") not in ("daily", "weekly", "custom")
    ):
        return ["envelope_outside_window"]
    for start_day in (today - 1, today, today + 1):
        rel = wall - start_day * _DAY_S
        if (
            start_s - _MARGIN_S <= rel < length
            and _day_allowed(w, start_day)
            and (days is None or _day_allowed(days, max(today, start_day)))
        ):
            return []
    return ["envelope_outside_window"]


def value_bounds_failures(
    sed: Any,
    command: str,
    target_id: str | None,
    payload: Any,
    now: datetime.datetime,
) -> list[str]:
    """The value check and the signed-window check of a verified envelope, in
    :data:`VALUE_BOUNDS_CHECK_ORDER`; empty when both hold. ``target_id`` is
    the command's smartDeviceId, chargerId or inverterId (None when it has
    none), ``payload`` its top-level payload, ``now`` an aware or UTC
    datetime. A caller whose clock is not known to be set drops
    ``envelope_outside_window``."""
    s = sed if isinstance(sed, dict) else {}
    p = payload if isinstance(payload, dict) else {}
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.UTC)
    now_s = calendar.timegm(now.utctimetuple())
    return _check_value_bounds(s, command, target_id, p) + _check_signed_window(
        s, command, p, now_s
    )
