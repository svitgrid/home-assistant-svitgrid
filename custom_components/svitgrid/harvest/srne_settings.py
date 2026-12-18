"""Settings of the SRNE-based Anenji 12 kW over a Solarman logger (svitgrid D-2304).

One catalogue, ``srne_settings.json``, vendored from the monorepo's
``packages/inverter_protocol/srne-anenji-settings.json`` by
``scripts/sync-edge-command-fixtures.sh``. The firmware, the phone, the API
and this add-on plan from the same file. The rules are the "Svitgrid
contract" section of the monorepo's
``docs/inverter-research/2026-12-18-srne-anenji-settings-open-evidence.md``.

Reads ask for 20 words or fewer and pause ``PAUSE_S`` between requests, as
the vendor tool does. They never touch the words in ``neverRead`` (0x0211,
0xE206 and 0xE207 time out inside a longer read; 0xE041-0xE046 and 0xE04D
are disputed). The ``optionalReadBlocks`` are read after the required
blocks; one the unit does not answer in full is left out of the snapshot.

A ``clock`` setting is written as ``"HH:MM"`` and stored as
``hour * 256 + minute``. A setting with ``writeGuard: highByteZero`` holds
its value in the low byte: the write is refused unless the live word's high
byte is 0, and writes the high byte as 0.

A write checks, in order: the setting is writable, the value is inside the
catalogue's bounds, the client's identity matches the live identity, a
priority setting is not held by a priority profile, and the constraint holds
against the live words. It writes one word with function code 6, pauses, and
reads the word back. A value the register already holds is not written.

The answer is ``{"ok", "readBack", "message"}``, the shape the Deye and SMG
writers answer. A refusal adds ``reason``, one of ``REASONS``, and carries the
same code in ``message``. ``readBack`` is in display units.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

CATALOGUE_PATH = Path(__file__).parent / "srne_settings.json"

# Seconds between two requests to the inverter. The vendor tool waits 50 ms
# after each reply.
PAUSE_S = 0.05

# How long a write waits for the logger's connection before it answers
# ``bus_busy``.
LOCK_TIMEOUT_S = 30.0

# The write guard of a value held in a word's low byte (0xE00F).
HIGH_BYTE_ZERO = "highByteZero"

_CLOCK = re.compile(r"([0-9]{2}):([0-9]{2})")

REASONS = (
    "setting_not_writable",
    "setting_out_of_range",
    "inverter_unidentified",
    "constraint_failed",
    "priority_profile_active",
    "bus_busy",
    "read_failed",
    "write_failed",
    "readback_mismatch",
)


@dataclass(frozen=True)
class SrneSetting:
    key: str
    address: int
    encoding: str
    scale: float | None
    raw_min: int | None
    raw_max: int | None
    values: tuple[int, ...]
    writable_values: tuple[int, ...] | None
    writable: bool
    priority: str | None
    write_guard: str | None = None
    group: str | None = None

    def to_display(self, raw: int) -> int | float | str:
        if self.encoding == "clock":
            return f"{raw >> 8:02d}:{raw & 0xFF:02d}"
        if self.write_guard == HIGH_BYTE_ZERO:
            raw &= 0xFF
        if self.scale is None:
            return raw
        value = round(raw * self.scale, 6)
        return int(value) if float(value).is_integer() else value


@dataclass(frozen=True)
class SrneConstraint:
    key: str
    above: str


class SrneCatalogue:
    def __init__(self, data: dict[str, Any]) -> None:
        self.models = tuple(data["models"])
        self.max_per_read = int(data["maxRegistersPerRead"])
        self.identity_blocks = tuple(
            (int(b["start"]), int(b["count"])) for b in data["identityBlocks"]
        )
        self.read_blocks = tuple((int(b["start"]), int(b["count"])) for b in data["readBlocks"])
        self.optional_read_blocks = tuple(
            (int(b["start"]), int(b["count"])) for b in data.get("optionalReadBlocks", ())
        )
        self.never_read = tuple((int(lo), int(hi)) for lo, hi in data["neverRead"])
        self.never_write = frozenset(int(a) for a in data["neverWrite"])
        self.settings = [
            SrneSetting(
                key=s["key"],
                address=int(s["address"]),
                encoding=s["encoding"],
                scale=s.get("scale"),
                raw_min=s.get("rawMin"),
                raw_max=s.get("rawMax"),
                values=tuple(int(k) for k in (s.get("values") or {})),
                writable_values=(
                    tuple(int(v) for v in s["writableValues"]) if "writableValues" in s else None
                ),
                writable=bool(s["writable"]),
                priority=s.get("priority"),
                write_guard=s.get("writeGuard"),
                group=s.get("group"),
            )
            for s in data["settings"]
        ]
        self.constraints = [SrneConstraint(c["key"], c["above"]) for c in data["constraints"]]

    def by_key(self, key: str) -> SrneSetting | None:
        return next((s for s in self.settings if s.key == key), None)

    def never_reads(self, address: int) -> bool:
        return any(lo <= address <= hi for lo, hi in self.never_read)


def load_catalogue() -> SrneCatalogue:
    return SrneCatalogue(json.loads(CATALOGUE_PATH.read_text()))


# Read once at import, like the other bundled tables: imports run off the
# event loop.
CATALOGUE = load_catalogue()

SRNE_MODELS = frozenset(CATALOGUE.models)
PRIORITY_KEYS = frozenset(s.key for s in CATALOGUE.settings if s.priority)


def is_srne_model(model_id: str | None) -> bool:
    return model_id in SRNE_MODELS


def _chunks(blocks, limit: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for start, count in blocks:
        offset = 0
        while offset < count:
            n = min(limit, count - offset)
            out.append((start + offset, n))
            offset += n
    return out


def snapshot_ranges(catalogue: SrneCatalogue = CATALOGUE) -> list[tuple[int, int]]:
    """Every ``(start, count)`` request of a snapshot: identity, settings, optional."""
    return _chunks(
        catalogue.identity_blocks + catalogue.read_blocks + catalogue.optional_read_blocks,
        catalogue.max_per_read,
    )


def identity_from_words(
    words: dict[int, int], catalogue: SrneCatalogue = CATALOGUE
) -> dict[str, Any] | None:
    """``{"versions": [4 words], "serial": "..."}``, or None unless every word answered.

    The serial is one ASCII byte in the low byte of each word. It ends at the
    first NUL, keeps printable ASCII only and drops surrounding spaces: the
    same rule as the S3 and the phone, so the identity check agrees.
    """
    (v_start, v_count), (s_start, s_count) = catalogue.identity_blocks
    addresses = [*range(v_start, v_start + v_count), *range(s_start, s_start + s_count)]
    if any(a not in words for a in addresses):
        return None
    versions = [words[a] for a in range(v_start, v_start + v_count)]
    raw = bytes(words[a] & 0xFF for a in range(s_start, s_start + s_count))
    head = raw.split(b"\0", 1)[0]
    serial = bytes(b for b in head if 0x20 <= b <= 0x7E).decode("ascii").strip(" ")
    return {"versions": versions, "serial": serial}


def snapshot_body(
    words: dict[int, int], catalogue: SrneCatalogue = CATALOGUE
) -> dict[str, Any] | None:
    """The ``sync-settings`` body, or None unless every settings word answered.

    The identity is optional: a unit that refuses it still mirrors. The
    optional blocks follow the required ones, in catalogue order, each only
    when every one of its words answered.
    """
    for start, count in catalogue.read_blocks:
        if any(a not in words for a in range(start, start + count)):
            return None
    body: dict[str, Any] = {"protocol": "srne"}
    identity = identity_from_words(words, catalogue)
    if identity is not None:
        body["identity"] = identity
    present = [
        (start, count)
        for start, count in catalogue.optional_read_blocks
        if all(a in words for a in range(start, start + count))
    ]
    body["blocks"] = [
        {"startRegister": start, "registers": [words[a] for a in range(start, start + count)]}
        for start, count in (*catalogue.read_blocks, *present)
    ]
    return body


def valid_identity(identity: Any) -> bool:
    if not isinstance(identity, dict):
        return False
    versions = identity.get("versions")
    serial = identity.get("serial")
    return (
        isinstance(versions, list)
        and len(versions) == 4
        and all(type(v) is int and 0 <= v <= 0xFFFF for v in versions)
        and isinstance(serial, str)
    )


def plan_raw(setting: SrneSetting | None, value: Any, catalogue: SrneCatalogue = CATALOGUE):
    """``(reason, raw)``: the word to write, or why there is none."""
    if setting is None or not setting.writable or setting.address in catalogue.never_write:
        return "setting_not_writable", None
    if setting.encoding == "clock":
        match = _CLOCK.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            return "setting_out_of_range", None
        hour, minute = int(match[1]), int(match[2])
        if hour > 23 or minute > 59:
            return "setting_out_of_range", None
        return None, hour * 256 + minute
    if isinstance(value, bool) or not isinstance(value, int | float) or value != value:
        return "setting_out_of_range", None
    if setting.encoding == "switch":
        if value not in (0, 1):
            return "setting_out_of_range", None
        return None, int(value)
    # A value between two raw steps is refused, as on the S3 and the phone.
    exact = value / setting.scale if setting.scale else value
    raw = round(exact)
    if abs(exact - raw) > 1e-6:
        return "setting_out_of_range", None
    if setting.encoding == "enum":
        allowed = setting.writable_values if setting.writable_values is not None else setting.values
        if raw not in allowed:
            return "setting_out_of_range", None
        return None, raw
    if (setting.raw_min is not None and raw < setting.raw_min) or (
        setting.raw_max is not None and raw > setting.raw_max
    ):
        return "setting_out_of_range", None
    return None, raw


ReadRanges = Callable[[list[tuple[int, int]]], Awaitable[dict[int, int]]]
WriteWord = Callable[[int, int], Awaitable[None]]


async def apply_srne_setting(
    *,
    payload: dict[str, Any],
    read_ranges: ReadRanges,
    write_word: WriteWord,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    lock: asyncio.Lock | None = None,
    lock_timeout_s: float = LOCK_TIMEOUT_S,
    priority_held: Callable[[], Awaitable[bool | None]] | None = None,
    record_manual: Callable[[str], Awaitable[None]] | None = None,
    catalogue: SrneCatalogue = CATALOGUE,
) -> dict[str, Any]:
    """Run one ``set_inverter_setting`` on an SRNE.

    *read_ranges* reads ``(start, count)`` requests and returns the words that
    answered; it never raises. *write_word* writes one word with function
    code 6 and raises on failure. *lock* is held from the first read to the
    read-back, so no other caller talks to the logger in between.
    *priority_held* says whether a priority profile holds this inverter
    (None: its state could not be read). *record_manual* receives the
    receipt id after a confirmed priority edit.
    """
    key = str(payload.get("setting") or "")
    setting = catalogue.by_key(key)
    reason, raw = plan_raw(setting, payload.get("value"), catalogue)
    if reason is not None:
        return _refused(reason)
    assert setting is not None and raw is not None
    expected = payload.get("identity")
    if not valid_identity(expected):
        return _refused("inverter_unidentified")

    if lock is None:
        return await _locked(
            setting,
            raw,
            expected,
            read_ranges,
            write_word,
            sleep,
            priority_held,
            record_manual,
            catalogue,
        )
    try:
        await asyncio.wait_for(lock.acquire(), lock_timeout_s)
    except TimeoutError:
        return _refused("bus_busy")
    try:
        return await _locked(
            setting,
            raw,
            expected,
            read_ranges,
            write_word,
            sleep,
            priority_held,
            record_manual,
            catalogue,
        )
    finally:
        lock.release()


async def _locked(
    setting, raw, expected, read_ranges, write_word, sleep, priority_held, record_manual, catalogue
) -> dict[str, Any]:
    priority = setting.key in PRIORITY_KEYS
    if priority and priority_held is not None:
        held = await priority_held()
        if held is None:
            return _refused("bus_busy")
        if held:
            return _refused("priority_profile_active")

    identity_words = await read_ranges(_chunks(catalogue.identity_blocks, catalogue.max_per_read))
    live = identity_from_words(identity_words, catalogue)
    if live is None or live != {
        "versions": list(expected["versions"]),
        "serial": expected["serial"],
    }:
        return _refused("inverter_unidentified")

    partner = _partner(setting.key, catalogue)
    targets = [setting.address] + ([partner[0].address] if partner else [])
    if any(catalogue.never_reads(a) for a in targets):  # pragma: no cover - catalogue guard
        return _refused("read_failed")
    await sleep(PAUSE_S)
    words = await read_ranges([(a, 1) for a in targets])
    if any(a not in words for a in targets):
        return _refused("read_failed")
    current = words[setting.address]
    if setting.write_guard == HIGH_BYTE_ZERO and current >> 8 != 0:
        return _refused("constraint_failed")

    if partner is not None:
        other, setting_is_above = partner
        other_word = words[other.address]
        above, below = (raw, other_word) if setting_is_above else (other_word, raw)
        if not above > below:
            return _refused("constraint_failed")

    if current == raw:
        return _answer(True, setting.to_display(current))

    _LOGGER.info("srne setting %s: writing register 0x%04X = %s", setting.key, setting.address, raw)
    await sleep(PAUSE_S)
    try:
        await write_word(setting.address, raw)
    except Exception as err:  # noqa: BLE001 -- the answer carries it
        _LOGGER.warning("srne setting %s: write failed: %s", setting.key, err)
        return _refused("write_failed")

    await sleep(PAUSE_S)
    back = await read_ranges([(setting.address, 1)])
    if setting.address not in back:
        return _refused("read_failed")
    if back[setting.address] != raw:
        return _refused("readback_mismatch", setting.to_display(back[setting.address]))
    if priority and record_manual is not None:
        # Imported here: priority_profile imports brand_commands, which
        # imports settings_read_plan, which imports this module.
        from .priority_profile import MANUAL_RECEIPT_PREFIX

        await record_manual(f"{MANUAL_RECEIPT_PREFIX}{int(time.time() * 1000)}")
    return _answer(True, setting.to_display(raw))


def _partner(key: str, catalogue: SrneCatalogue) -> tuple[SrneSetting, bool] | None:
    """The setting *key* is checked against, and whether *key* is the upper one."""
    for c in catalogue.constraints:
        if c.key == key:
            other = catalogue.by_key(c.above)
            return (other, True) if other else None
        if c.above == key:
            other = catalogue.by_key(c.key)
            return (other, False) if other else None
    return None


def _answer(ok: bool, read_back: int | float | None) -> dict[str, Any]:
    return {"ok": ok, "readBack": read_back, "message": None}


def _refused(reason: str, read_back: int | float | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "reason": reason, "message": reason}
    if read_back is not None:
        out["readBack"] = read_back
    return out


# ── The schedule action (svitgrid D-4094) ──────────────────────────────
#
# The Rules/Events action «Розклад заряду/розряду SRNE» sends
# ``set_srne_schedule {inverterId, identity, values}`` when its event starts
# and ``restore_srne_schedule {inverterId, identity, values: prev, expected:
# applied}`` when it ends. Only the 26 rows of the catalogue's ``schedule``
# group can be named, so a signed rule can never reach another setting. The
# whole command is refused before any read when one key or value is off the
# catalogue. It then checks the live identity, reads every named word, and
# writes one FC06 per word whose live value differs, reading each back. A
# restore writes the owner's value only while the word still holds what the
# action wrote: a word changed by hand since is ``superseded`` and kept. It
# stops at the first failed write or read back.
#
# The island scheduler does not run this action: the island capability
# vocabulary lists it unavailable, so the add-on runs these commands only when
# the cloud or a signed LAN request sends them.

SET_SCHEDULE_COMMAND = "set_srne_schedule"
RESTORE_SCHEDULE_COMMAND = "restore_srne_schedule"
SCHEDULE_COMMANDS = frozenset({SET_SCHEDULE_COMMAND, RESTORE_SCHEDULE_COMMAND})
SCHEDULE_GROUP = "schedule"
SCHEDULE_BOUND_FIELDS = ("identity", "values", "expected", "deadline")


SCHEDULE_KEYS = frozenset(s.key for s in CATALOGUE.settings if s.group == SCHEDULE_GROUP)


def _same(a: Any, b: Any) -> bool:
    """Equal values of the same JSON type, all the way down (1 is not 1.0 or True)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def schedule_binding_failure(command: str, signed_event_data: Any, payload: Any) -> str | None:
    """``schedule_binding`` when a schedule command's payload differs from what was signed.

    An owner's tap signs the command's ``identity``, ``values`` and
    ``expected``; each one the signed data carries must be in the payload and
    equal to it as a whole. A rule's envelope signs none of them, and its
    ``authorizedCommands`` and value bounds decide. The S3's ``setting_binding``
    works the same way for ``set_inverter_setting``.
    """
    if command not in SCHEDULE_COMMANDS or not isinstance(signed_event_data, dict):
        return None
    signed = signed_event_data.get("payload")
    signed = signed if isinstance(signed, dict) else signed_event_data
    payload = payload if isinstance(payload, dict) else {}
    for field in SCHEDULE_BOUND_FIELDS:
        if field in signed and (field not in payload or not _same(signed[field], payload[field])):
            return "schedule_binding"
    return None


def _plan_schedule(
    values: Any, catalogue: SrneCatalogue
) -> tuple[str | None, str | None, list[tuple[SrneSetting, int]]]:
    """``(reason, failedKey, [(setting, raw)])`` in catalogue order."""
    if not isinstance(values, dict) or not values:
        return "setting_out_of_range", None, []
    planned: dict[str, tuple[SrneSetting, int]] = {}
    for key, value in values.items():
        setting = catalogue.by_key(key) if isinstance(key, str) else None
        if setting is None or key not in SCHEDULE_KEYS:
            return "setting_not_writable", str(key), []
        reason, raw = plan_raw(setting, value, catalogue)
        if reason is not None:
            return reason, key, []
        planned[key] = (setting, raw)
    order = [s.key for s in catalogue.settings]
    return None, None, [planned[k] for k in sorted(planned, key=order.index)]


def _runs(addresses: list[int], limit: int) -> list[tuple[int, int]]:
    """Contiguous ``(start, count)`` reads of exactly *addresses*, at most *limit* each."""
    out: list[tuple[int, int]] = []
    for a in sorted(set(addresses)):
        if out and out[-1][0] + out[-1][1] == a and out[-1][1] < limit:
            out[-1] = (out[-1][0], out[-1][1] + 1)
        else:
            out.append((a, 1))
    return out


async def apply_srne_schedule(
    *,
    command: str,
    payload: dict[str, Any],
    read_ranges: ReadRanges,
    write_word: WriteWord,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    lock: asyncio.Lock | None = None,
    lock_timeout_s: float = LOCK_TIMEOUT_S,
    catalogue: SrneCatalogue = CATALOGUE,
) -> dict[str, Any]:
    """Run one ``set_srne_schedule`` or ``restore_srne_schedule`` on an SRNE.

    Answers ``{ok, written, readBack, message}``, plus ``superseded`` on a
    restore, and ``reason`` and ``failedKey`` on a refusal or failure.
    ``readBack`` holds every named key's value as last read, in display units
    (``"HH:MM"`` for a clock).
    """
    restore = command == RESTORE_SCHEDULE_COMMAND
    if command not in SCHEDULE_COMMANDS:
        raise NotImplementedError(command)
    reason, failed, plan = _plan_schedule(payload.get("values"), catalogue)
    if reason is not None:
        return _schedule_refused(reason, failed, restore)
    expected_raw: dict[str, int] = {}
    if restore:
        reason, failed, expected_plan = _plan_schedule(payload.get("expected"), catalogue)
        if reason is not None:
            return _schedule_refused(reason, failed, restore)
        expected_raw = {s.key: raw for s, raw in expected_plan}
        missing = next((s.key for s, _raw in plan if s.key not in expected_raw), None)
        if missing is not None or len(expected_raw) != len(plan):
            return _schedule_refused("setting_out_of_range", missing, restore)
    # The S3 keeps a restore receipt until ``deadline`` (epoch seconds). This
    # add-on's own island scheduler restores, so it only checks the type.
    deadline = payload.get("deadline")
    if deadline is not None and (type(deadline) is not int or deadline < 0):
        return _schedule_refused("setting_out_of_range", None, restore)
    identity = payload.get("identity")
    if not valid_identity(identity):
        return _schedule_refused("inverter_unidentified", None, restore)

    if lock is not None:
        try:
            await asyncio.wait_for(lock.acquire(), lock_timeout_s)
        except TimeoutError:
            return _schedule_refused("bus_busy", None, restore)
    try:
        return await _schedule_locked(
            plan, expected_raw, identity, restore, read_ranges, write_word, sleep, catalogue
        )
    finally:
        if lock is not None:
            lock.release()


async def _schedule_locked(
    plan, expected_raw, identity, restore, read_ranges, write_word, sleep, catalogue
) -> dict[str, Any]:
    identity_words = await read_ranges(_chunks(catalogue.identity_blocks, catalogue.max_per_read))
    live = identity_from_words(identity_words, catalogue)
    if live is None or live != {
        "versions": list(identity["versions"]),
        "serial": identity["serial"],
    }:
        return _schedule_refused("inverter_unidentified", None, restore)

    addresses = [s.address for s, _raw in plan]
    if any(catalogue.never_reads(a) for a in addresses):  # pragma: no cover - catalogue guard
        return _schedule_refused("read_failed", None, restore)
    await sleep(PAUSE_S)
    words = await read_ranges(_runs(addresses, catalogue.max_per_read))
    unread = next((s.key for s, _raw in plan if s.address not in words), None)
    if unread is not None:
        return _schedule_refused("read_failed", unread, restore)
    for s, _raw in plan:
        if s.write_guard == HIGH_BYTE_ZERO and words[s.address] >> 8 != 0:
            return _schedule_refused("constraint_failed", s.key, restore)

    prev = {s.key: s.to_display(words[s.address]) for s, _raw in plan}
    read_back = dict(prev)
    written: list[str] = []
    superseded: list[str] = []

    def answer(ok: bool, reason: str | None = None, key: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": ok, "written": list(written)}
        if restore:
            out["superseded"] = list(superseded)
        else:
            # The live values before this set: the island scheduler keeps
            # them for its restore (svitgrid D-4094).
            out["prev"] = dict(prev)
        out["readBack"] = dict(read_back)
        out["message"] = reason
        if reason is not None:
            out["reason"] = reason
        if key is not None:
            out["failedKey"] = key
        return out

    for s, raw in plan:
        current = words[s.address]
        if restore and current != expected_raw[s.key]:
            superseded.append(s.key)
            continue
        if current == raw:
            continue
        _LOGGER.info("srne schedule %s: writing register 0x%04X = %s", s.key, s.address, raw)
        await sleep(PAUSE_S)
        try:
            await write_word(s.address, raw)
        except Exception as err:  # noqa: BLE001 -- the answer carries it
            _LOGGER.warning("srne schedule %s: write failed: %s", s.key, err)
            return answer(False, "write_failed", s.key)
        await sleep(PAUSE_S)
        back = await read_ranges([(s.address, 1)])
        if s.address not in back:
            return answer(False, "read_failed", s.key)
        read_back[s.key] = s.to_display(back[s.address])
        if back[s.address] != raw:
            return answer(False, "readback_mismatch", s.key)
        written.append(s.key)
    return answer(True)


def _schedule_refused(reason: str, key: str | None, restore: bool) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "written": []}
    if restore:
        out["superseded"] = []
    else:
        out["prev"] = {}
    out.update({"readBack": {}, "message": reason, "reason": reason})
    if key is not None:
        out["failedKey"] = key
    return out


# ── The window checks (svitgrid D-4094) ────────────────────────────────
#
# The same rules as the API's ``srneScheduleValueRefusal`` and the phone's
# schedule page. A window whose start and end are both 00:00 is not set and
# never clashes. Any other window with its start equal to its end is empty.
# A window whose end is before its start crosses midnight; overlap is judged
# on the 24-hour circle, and windows that only touch do not overlap. Charge
# and discharge windows clash only while both switches are on.

_GROUPS = {
    "charge": ("timedChargeEnable", tuple(f"chargeSlot{n}" for n in (1, 2, 3))),
    "discharge": ("timedDischargeEnable", tuple(f"dischargeSlot{n}" for n in (1, 2, 3))),
}
_DAY_MIN = 24 * 60


def schedule_incomplete_window(values: dict[str, Any]) -> str | None:
    """``window_incomplete`` when *values* names one end of a window only."""
    for _enable, slots in _GROUPS.values():
        for slot in slots:
            if (f"{slot}Start" in values) != (f"{slot}End" in values):
                return "window_incomplete"
    return None


def _spans(start: int, end: int) -> list[tuple[int, int]]:
    if end > start:
        return [(start, end)]
    return [(start, _DAY_MIN), (0, end)]


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return any(max(s1, s2) < min(e1, e2) for s1, e1 in _spans(*a) for s2, e2 in _spans(*b))


def _minutes(raw: int) -> int:
    return (raw >> 8) * 60 + (raw & 0xFF)


def schedule_window_refusal(words: dict[str, int]) -> str | None:
    """The first window check *words* (raw words by key) fails, or None.

    ``window_start_equals_end``, then ``window_overlap`` inside a group, then
    ``charge_discharge_overlap``.
    """
    windows: dict[str, list[tuple[int, int]]] = {}
    for group, (_enable, slots) in _GROUPS.items():
        windows[group] = []
        for slot in slots:
            start, end = words[f"{slot}Start"], words[f"{slot}End"]
            if start == end == 0:
                continue
            if start == end:
                return "window_start_equals_end"
            windows[group].append((_minutes(start), _minutes(end)))
    for spans in windows.values():
        for i, a in enumerate(spans):
            if any(_overlap(a, b) for b in spans[i + 1 :]):
                return "window_overlap"
    both_on = words.get("timedChargeEnable") == 1 and words.get("timedDischargeEnable") == 1
    if both_on and any(_overlap(a, b) for a in windows["charge"] for b in windows["discharge"]):
        return "charge_discharge_overlap"
    return None
