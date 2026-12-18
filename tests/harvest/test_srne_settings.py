"""`set_inverter_setting` for the SRNE-based Anenji 12 kW (svitgrid D-2304).

The catalogue is the monorepo's
`packages/inverter_protocol/srne-anenji-settings.json`; the rules are the
"Svitgrid contract" section of
`docs/inverter-research/2026-12-18-srne-anenji-settings-open-evidence.md`.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.harvest import priority_profile as pp
from custom_components.svitgrid.harvest import srne_settings as srne
from custom_components.svitgrid.harvest import transport
from custom_components.svitgrid.harvest.write_executor import WriteExecutor

SERIAL = "AJ2412000123"
VERSIONS = [0x0102, 0x0304, 0x0506, 0x0708]
IDENTITY = {"versions": VERSIONS, "serial": SERIAL}

# The words a 12 kW in SBU might hold.
SETTINGS_WORDS = {
    57348: 6,  # batteryType, LFP16
    57359: 5,  # dischargeCutoffSoc, high byte 0
    57373: 100,  # stopChargeSoc
    57374: 15,  # lowSocAlarm
    57375: 20,  # mainsSwitchSoc
    57376: 50,  # batterySwitchSoc
    # Charge slots 1-3 (22:00-06:00, off, off), timed charge on, discharge
    # slots 1-3 (17:30-21:45, off, off), timed discharge off.
    57382: 22 * 256,
    57383: 6 * 256,
    57384: 0,
    57385: 0,
    57386: 0,
    57387: 0,
    57388: 1,
    57389: 17 * 256 + 30,
    57390: 21 * 256 + 45,
    57391: 0,
    57392: 0,
    57393: 0,
    57394: 0,
    57395: 0,
    57860: 2,  # outputPriority SBU
    57861: 600,  # mainsChargeCurrent 60.0 A
    57864: 1200,  # outputVoltage 120.0 V
    57865: 6000,  # outputFrequency 60 Hz
    57866: 800,  # maxChargeCurrent 80.0 A
    57867: 0,
    57868: 0,
    57869: 1,
    57870: 1,
    57871: 2,  # chargerPriority hybrid
    57872: 1,
    57873: 1,
    57874: 0,
    57886: 2,
}

# The optional blocks: per-slot stop SOC (0xE03B-0xE040) and per-slot max
# power (0xE047-0xE04C). Never read on a real 12 kW yet.
OPTIONAL_WORDS = {
    **{57403 + i: 90 for i in range(6)},
    **{57415 + i: 6000 for i in range(6)},
}


def _identity_words(serial: str = SERIAL, versions=VERSIONS) -> dict[int, int]:
    words = {20 + i: v for i, v in enumerate(versions)}
    padded = serial.ljust(20, "\0")
    # One ASCII byte in the low byte of each word; the high byte is noise.
    words.update({53 + i: 0x3000 | ord(c) for i, c in enumerate(padded)})
    return words


class FakeSrne:
    """An SRNE behind a logger: reads by range, FC06 writes recorded."""

    def __init__(self, *, fail=(), keep_old=False, write_error=None, words=None):
        self.words = {**_identity_words(), **SETTINGS_WORDS, **OPTIONAL_WORDS, **(words or {})}
        self.fail = set(fail)
        self.keep_old = keep_old
        self.write_error = write_error
        self.reads: list[list[tuple[int, int]]] = []
        self.writes: list[tuple[int, int]] = []

    async def read_ranges(self, ranges):
        self.reads.append(list(ranges))
        out = {}
        for start, count in ranges:
            for a in range(start, start + count):
                if a not in self.fail and a in self.words:
                    out[a] = self.words[a]
        return out

    async def write_word(self, address, word):
        self.writes.append((address, word))
        if self.write_error is not None:
            raise self.write_error
        if not self.keep_old:
            self.words[address] = word

    def read_addresses(self) -> set[int]:
        return {a for call in self.reads for s, c in call for a in range(s, s + c)}


class Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, s):
        self.calls.append(s)


async def _apply(inv: FakeSrne, setting, value, *, identity=IDENTITY, held=False, **kw):
    receipts: list[str] = []

    async def priority_held():
        return held

    async def record_manual(cmd_id):
        receipts.append(cmd_id)

    payload = {"inverterId": "inv-1", "setting": setting, "value": value}
    if identity is not None:
        payload["identity"] = identity
    result = await srne.apply_srne_setting(
        payload=payload,
        read_ranges=inv.read_ranges,
        write_word=inv.write_word,
        sleep=kw.pop("sleep", Sleeps()),
        priority_held=kw.pop("priority_held", priority_held),
        record_manual=record_manual,
        **kw,
    )
    return result, receipts


# ── The catalogue ──────────────────────────────────────────────────────


def test_the_bundled_catalogue_matches_the_svitgrid_file():
    """Byte for byte equal in content, when a Svitgrid checkout is at hand
    (SVITGRID_REPO, or ~/git/svitgrid). Skipped otherwise."""
    root = Path(os.environ.get("SVITGRID_REPO", Path.home() / "git" / "svitgrid"))
    source = root / "packages" / "inverter_protocol" / "srne-anenji-settings.json"
    if not source.exists():
        pytest.skip(f"no Svitgrid catalogue at {source} (set SVITGRID_REPO)")
    assert json.loads(srne.CATALOGUE_PATH.read_text()) == json.loads(source.read_text()), (
        "harvest/srne_settings.json differs from the Svitgrid catalogue; "
        "run scripts/sync-edge-command-fixtures.sh"
    )


def test_the_catalogue_names_the_12k_and_its_priority_keys():
    assert frozenset({"srne_anenji_12k"}) == srne.SRNE_MODELS
    assert frozenset({"outputPriority", "chargerPriority"}) == srne.PRIORITY_KEYS


def test_the_snapshot_reads_never_touch_the_forbidden_words_and_stay_at_20():
    ranges = srne.snapshot_ranges()
    assert all(count <= 20 for _s, count in ranges)
    read = {a for s, c in ranges for a in range(s, s + c)}
    assert not read & {0x0211, 0xE206, 0xE207}
    assert {s for s, _c in srne.CATALOGUE.read_blocks} <= read


def test_the_optional_blocks_are_read_after_the_required_ones():
    assert srne.CATALOGUE.optional_read_blocks == ((57403, 6), (57415, 6))
    ranges = srne.snapshot_ranges()
    required = srne.CATALOGUE.identity_blocks + srne.CATALOGUE.read_blocks
    assert ranges[: len(required)] == list(required)
    assert ranges[len(required) :] == [(57403, 6), (57415, 6)]


def test_the_snapshot_never_reads_the_disputed_slot_words():
    read = {a for s, c in srne.snapshot_ranges() for a in range(s, s + c)}
    assert not read & {*range(0xE041, 0xE047), 0xE04D}
    for address in (0x0211, 0xE041, 0xE046, 0xE04D):
        assert srne.CATALOGUE.never_reads(address)


def test_no_writable_setting_sits_on_a_never_write_word():
    for s in srne.CATALOGUE.settings:
        if s.writable:
            assert s.address not in srne.CATALOGUE.never_write


# ── Identity and snapshot body ─────────────────────────────────────────


def test_identity_decodes_versions_and_the_low_byte_serial():
    assert srne.identity_from_words(_identity_words()) == IDENTITY


def test_identity_serial_keeps_printable_ascii_and_trims_like_the_s3_and_phone():
    words = _identity_words(serial="  AB\x0112 \xe9")
    assert srne.identity_from_words(words)["serial"] == "AB12"


def test_identity_is_none_when_a_word_is_missing():
    words = _identity_words()
    del words[60]
    assert srne.identity_from_words(words) is None


def test_snapshot_body_holds_the_blocks_in_catalogue_order_and_the_identity():
    words = {**_identity_words(), **SETTINGS_WORDS}
    body = srne.snapshot_body(words)
    assert body["protocol"] == "srne"
    assert body["identity"] == IDENTITY
    assert [(b["startRegister"], len(b["registers"])) for b in body["blocks"]] == [
        (57348, 1),
        (57359, 1),
        (57373, 4),
        (57382, 14),
        (57860, 2),
        (57864, 3),
        (57867, 8),
        (57886, 1),
    ]
    assert body["blocks"][2]["registers"] == [100, 15, 20, 50]
    # The snapshot carries the raw clock words.
    assert body["blocks"][3]["registers"][0] == 22 * 256


def test_snapshot_body_without_identity_still_mirrors():
    body = srne.snapshot_body(dict(SETTINGS_WORDS))
    assert "identity" not in body
    assert len(body["blocks"]) == 8


def test_snapshot_body_adds_the_optional_blocks_that_answered_in_full():
    words = {**_identity_words(), **SETTINGS_WORDS, **OPTIONAL_WORDS}
    body = srne.snapshot_body(words)
    assert [b["startRegister"] for b in body["blocks"]][-3:] == [57886, 57403, 57415]
    assert body["blocks"][-2]["registers"] == [90] * 6
    assert body["blocks"][-1]["registers"] == [6000] * 6


def test_snapshot_body_omits_an_optional_block_with_a_missing_word():
    words = {**_identity_words(), **SETTINGS_WORDS, **OPTIONAL_WORDS}
    del words[57405]
    body = srne.snapshot_body(words)
    assert [b["startRegister"] for b in body["blocks"]][-2:] == [57886, 57415]


def test_snapshot_body_is_none_when_a_new_required_word_is_missing():
    for address in (57359, 57395):
        words = {**SETTINGS_WORDS, **OPTIONAL_WORDS}
        del words[address]
        assert srne.snapshot_body(words) is None


def test_snapshot_body_is_none_when_a_settings_word_is_missing():
    words = dict(SETTINGS_WORDS)
    del words[57870]
    assert srne.snapshot_body(words) is None


# ── Writes ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_writes_a_soc_threshold_once_and_reads_it_back():
    inv = FakeSrne()
    sleeps = Sleeps()
    result, receipts = await _apply(inv, "stopChargeSoc", 90, sleep=sleeps)
    assert result == {"ok": True, "readBack": 90, "message": None}
    assert inv.writes == [(57373, 90)]
    assert srne.PAUSE_S in sleeps.calls
    assert receipts == []
    assert all(c <= 20 for call in inv.reads for _s, c in call)
    assert not inv.read_addresses() & {0x0211, 0xE206, 0xE207}


@pytest.mark.asyncio
async def test_scaled_current_and_frequency_go_out_as_raw_words():
    inv = FakeSrne()
    result, _ = await _apply(inv, "mainsChargeCurrent", 45.5)
    assert result["ok"] is True and result["readBack"] == 45.5
    result, _ = await _apply(inv, "outputFrequency", 50)
    assert result["ok"] is True and result["readBack"] == 50
    assert inv.writes == [(57861, 455), (57865, 5000)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("stopChargeSoc", 101),
        ("batterySwitchSoc", 0),
        ("mainsChargeCurrent", 100.1),
        ("buzzer", 2),
        ("buzzer", True),
        ("lowSocAlarm", "20"),
        ("outputFrequency", 55),
        ("outputPriority", 3),
        ("chargerPriority", 0),
        ("chargerPriority", 2),
    ],
)
async def test_refuses_a_value_outside_the_catalogue_unread(setting, value):
    inv = FakeSrne()
    result, _ = await _apply(inv, setting, value)
    assert result["ok"] is False
    assert result["reason"] == "setting_out_of_range"
    assert inv.reads == [] and inv.writes == []


# ── Batch 4: cut-off SOC, time-of-use slots ────────────────────────────


@pytest.mark.asyncio
async def test_discharge_cutoff_writes_the_low_byte_with_the_high_byte_zero():
    inv = FakeSrne()
    result, _ = await _apply(inv, "dischargeCutoffSoc", 12)
    assert result == {"ok": True, "readBack": 12, "message": None}
    assert inv.writes == [(57359, 12)]


@pytest.mark.asyncio
async def test_discharge_cutoff_refuses_when_the_live_high_byte_is_not_zero():
    inv = FakeSrne(words={57359: (100 << 8) | 5})
    result, _ = await _apply(inv, "dischargeCutoffSoc", 12)
    assert result["ok"] is False
    assert result["reason"] == "constraint_failed"
    assert inv.writes == []
    # The same low byte is no shortcut past the guard.
    result, _ = await _apply(inv, "dischargeCutoffSoc", 5)
    assert result["reason"] == "constraint_failed"
    assert inv.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [101, -1, 12.5, "12"])
async def test_discharge_cutoff_refuses_a_value_off_0_to_100_unread(value):
    inv = FakeSrne()
    result, _ = await _apply(inv, "dischargeCutoffSoc", value)
    assert result["reason"] == "setting_out_of_range"
    assert inv.reads == [] and inv.writes == []


@pytest.mark.asyncio
async def test_discharge_cutoff_already_held_is_not_written():
    inv = FakeSrne()
    result, _ = await _apply(inv, "dischargeCutoffSoc", 5)
    assert result == {"ok": True, "readBack": 5, "message": None}
    assert inv.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "value", "address", "raw"),
    [
        ("chargeSlot1Start", "06:30", 57382, 6 * 256 + 30),
        ("chargeSlot3End", "23:59", 57387, 5947),
        ("dischargeSlot1Start", "00:00", 57389, 0),
        ("dischargeSlot3End", "18:05", 57394, 18 * 256 + 5),
    ],
)
async def test_a_slot_clock_goes_out_as_hour_times_256_plus_minute(setting, value, address, raw):
    inv = FakeSrne()
    result, _ = await _apply(inv, setting, value)
    assert result == {"ok": True, "readBack": value, "message": None}
    assert inv.writes == [(address, raw)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    ["24:00", "23:60", "6:30", "06:5", "0630", "06:30:00", " 06:30", "ab:cd", "", 630, 1566, None],
)
async def test_a_slot_clock_off_hh_mm_is_refused_unread(value):
    inv = FakeSrne()
    result, _ = await _apply(inv, "chargeSlot1Start", value)
    assert result["reason"] == "setting_out_of_range"
    assert inv.reads == [] and inv.writes == []


@pytest.mark.asyncio
async def test_a_slot_clock_already_held_is_not_written():
    inv = FakeSrne()
    result, _ = await _apply(inv, "dischargeSlot1Start", "17:30")
    assert result == {"ok": True, "readBack": "17:30", "message": None}
    assert inv.writes == []


@pytest.mark.asyncio
async def test_a_slot_clock_the_inverter_ignored_reads_back_as_hh_mm():
    inv = FakeSrne(keep_old=True)
    result, _ = await _apply(inv, "chargeSlot1Start", "21:00")
    assert result["reason"] == "readback_mismatch"
    assert result["readBack"] == "22:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "address", "value"),
    [("timedChargeEnable", 57388, 0), ("timedDischargeEnable", 57395, 1)],
)
async def test_the_timed_charge_and_discharge_switches_write_0_or_1(setting, address, value):
    inv = FakeSrne()
    result, _ = await _apply(inv, setting, value)
    assert result == {"ok": True, "readBack": value, "message": None}
    assert inv.writes == [(address, value)]
    result, _ = await _apply(inv, setting, 2)
    assert result["reason"] == "setting_out_of_range"


@pytest.mark.asyncio
async def test_an_optional_slot_setting_is_written_after_its_own_pre_read():
    inv = FakeSrne()
    result, _ = await _apply(inv, "chargeSlot2StopSoc", 80)
    assert result["ok"] is True
    assert inv.writes == [(57404, 80)]
    result, _ = await _apply(inv, "dischargeSlot3MaxPower", 12001)
    assert result["reason"] == "setting_out_of_range"


@pytest.mark.asyncio
async def test_an_optional_slot_setting_the_unit_does_not_answer_is_read_failed():
    inv = FakeSrne(fail={57415})
    result, _ = await _apply(inv, "dischargeSlot1MaxPower", 3000)
    assert result["reason"] == "read_failed"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_charger_priority_takes_only_mains_or_pv_only():
    inv = FakeSrne()
    result, _ = await _apply(inv, "chargerPriority", 3)
    assert result["ok"] is True
    assert inv.writes == [(57871, 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["batteryType", "outputVoltage", "outputPhaseMode", "nope"])
async def test_refuses_a_setting_that_is_not_writable(setting):
    inv = FakeSrne()
    result, _ = await _apply(inv, setting, 1)
    assert result["reason"] == "setting_not_writable"
    assert inv.reads == [] and inv.writes == []


@pytest.mark.asyncio
async def test_refuses_without_a_client_identity():
    inv = FakeSrne()
    result, _ = await _apply(inv, "buzzer", 0, identity=None)
    assert result["reason"] == "inverter_unidentified"
    assert inv.reads == [] and inv.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        {"versions": VERSIONS, "serial": "AJ2412000999"},
        {"versions": [1, 2, 3, 4], "serial": SERIAL},
    ],
)
async def test_refuses_an_identity_other_than_the_live_one(identity):
    inv = FakeSrne()
    result, _ = await _apply(inv, "buzzer", 0, identity=identity)
    assert result["reason"] == "inverter_unidentified"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_refuses_when_the_identity_cannot_be_read():
    inv = FakeSrne(fail={55})
    result, _ = await _apply(inv, "buzzer", 0)
    assert result["reason"] == "inverter_unidentified"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_refuses_when_the_target_cannot_be_read():
    inv = FakeSrne(fail={57872})
    result, _ = await _apply(inv, "buzzer", 0)
    assert result["reason"] == "read_failed"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_battery_switch_must_stay_above_mains_switch():
    inv = FakeSrne()
    result, _ = await _apply(inv, "batterySwitchSoc", 20)
    assert result["reason"] == "constraint_failed"
    result, _ = await _apply(inv, "mainsSwitchSoc", 50)
    assert result["reason"] == "constraint_failed"
    assert inv.writes == []
    result, _ = await _apply(inv, "mainsSwitchSoc", 49)
    assert result["ok"] is True
    assert inv.writes == [(57375, 49)]


@pytest.mark.asyncio
async def test_a_constraint_partner_that_cannot_be_read_refuses():
    inv = FakeSrne(fail={57375})
    result, _ = await _apply(inv, "batterySwitchSoc", 60)
    assert result["reason"] == "read_failed"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_a_value_the_register_holds_is_not_written():
    inv = FakeSrne()
    result, _ = await _apply(inv, "stopChargeSoc", 100)
    assert result == {"ok": True, "readBack": 100, "message": None}
    assert inv.writes == []


@pytest.mark.asyncio
async def test_a_failed_write_is_write_failed():
    inv = FakeSrne(write_error=OSError("exception 0x0B"))
    result, _ = await _apply(inv, "buzzer", 0)
    assert result["reason"] == "write_failed"
    assert inv.writes == [(57872, 0)]


@pytest.mark.asyncio
async def test_a_write_the_inverter_ignored_is_readback_mismatch():
    inv = FakeSrne(keep_old=True)
    result, _ = await _apply(inv, "buzzer", 0)
    assert result["reason"] == "readback_mismatch"
    assert result["readBack"] == 1


@pytest.mark.asyncio
async def test_a_readback_that_cannot_be_read_is_read_failed():
    inv = FakeSrne()
    original = inv.read_ranges

    async def reads(ranges):
        if inv.writes:
            return {}
        return await original(ranges)

    inv.read_ranges = reads
    result, _ = await _apply(inv, "buzzer", 0)
    assert result["reason"] == "read_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["outputPriority", "chargerPriority"])
async def test_a_priority_held_by_a_profile_is_refused_unread(setting):
    inv = FakeSrne()
    result, receipts = await _apply(inv, setting, 1, held=True)
    assert result["reason"] == "priority_profile_active"
    assert inv.reads == [] and inv.writes == [] and receipts == []


@pytest.mark.asyncio
async def test_an_unreadable_profile_state_is_bus_busy():
    inv = FakeSrne()
    result, _ = await _apply(inv, "outputPriority", 1, held=None)
    assert result["reason"] == "bus_busy"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_other_settings_ignore_the_profile_state():
    inv = FakeSrne()
    result, _ = await _apply(inv, "buzzer", 0, held=True)
    assert result["ok"] is True


@pytest.mark.asyncio
async def test_a_confirmed_priority_edit_leaves_a_manual_receipt():
    inv = FakeSrne()
    result, receipts = await _apply(inv, "outputPriority", 1)
    assert result["ok"] is True
    assert len(receipts) == 1 and receipts[0].startswith(pp.MANUAL_RECEIPT_PREFIX)


@pytest.mark.asyncio
async def test_an_unconfirmed_priority_edit_leaves_no_receipt():
    inv = FakeSrne(keep_old=True)
    result, receipts = await _apply(inv, "outputPriority", 1)
    assert result["reason"] == "readback_mismatch"
    assert receipts == []


@pytest.mark.asyncio
async def test_a_busy_logger_is_bus_busy():
    inv = FakeSrne()
    lock = asyncio.Lock()
    await lock.acquire()
    result, _ = await _apply(inv, "buzzer", 0, lock=lock, lock_timeout_s=0.01)
    assert result["reason"] == "bus_busy"
    assert inv.reads == []


# ── The add-on's own priority-profile state ────────────────────────────


def test_a_profile_holds_an_inverter_while_its_prev_is_kept():
    prev = {"protocol": "srne", "outputPriority": 2, "chargerPriority": 2}
    events = [
        {"inverterId": "inv-2", "executionState": {pp.PREV_KEY: prev}},
        {"inverterId": "inv-1", "executionState": {"status": "idle"}},
    ]
    assert pp.profile_holds(events, "inv-1") is False
    assert pp.profile_holds(events, "inv-2") is True


def test_a_tagged_restore_skips_after_a_manual_receipt_and_an_untagged_one_does_not():
    receipts: dict = {}
    pp.record_manual_receipt(receipts, "inv-1", "m:1")
    prev = {"protocol": "srne", "outputPriority": 2, "chargerPriority": 2}
    assert pp.restore_skips_for_manual(receipts, "inv-1", {"prev": prev, "cmdId": "c-1"})
    assert not pp.restore_skips_for_manual(receipts, "inv-1", {"prev": prev})
    assert not pp.restore_skips_for_manual(receipts, "inv-2", {"prev": prev, "cmdId": "c-1"})


# ── WriteExecutor wiring ───────────────────────────────────────────────


class _Hass:
    def __init__(self, event_store=None):
        self.data = {DOMAIN: {"event_store": event_store} if event_store else {}}

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _Events:
    def __init__(self, events):
        self.events = events

    async def async_list_events(self):
        return self.events


def _executor(hass, model_id="srne_anenji_12k"):
    spec = SimpleNamespace(default_slave_id=1, writes=[], protocol="solarman_v5")
    cfg = {
        "ip": "10.0.0.9",
        "port": 8899,
        "logger_serial": "1700000000",
        "protocol": "solarman_v5",
        "model_id": model_id,
    }

    async def no_sleep(_s):
        return None

    return WriteExecutor(
        hass, SimpleNamespace(spec=spec), cfg, inverter_id="inv-1", sleep_fn=no_sleep
    )


def _patch_transport(monkeypatch, inv: FakeSrne):
    pauses: list[float] = []
    fc06: list[tuple[int, int]] = []

    def fake_read(cfg, ranges, *, pause_s=0.0):
        pauses.append(pause_s)
        out = {}
        for unit, start, count, fc in ranges:
            assert fc == "FC03" and count <= 20
            for a in range(start, start + count):
                if a in inv.words and a not in inv.fail:
                    out.setdefault(unit, {})[a] = inv.words[a]
        return out

    def fake_write_single(cfg, unit, address, value):
        fc06.append((address, value))
        inv.words[address] = value

    def no_fc16(*_a, **_k):
        raise AssertionError("an SRNE setting is written with FC06")

    monkeypatch.setattr(transport, "_read_solarman", fake_read)
    monkeypatch.setattr(transport, "_write_single_solarman", fake_write_single)
    monkeypatch.setattr(transport, "_write_solarman", no_fc16)
    return pauses, fc06


@pytest.mark.asyncio
async def test_write_executor_runs_an_srne_setting_with_fc06(monkeypatch):
    inv = FakeSrne()
    pauses, fc06 = _patch_transport(monkeypatch, inv)
    ex = _executor(_Hass())
    result = await ex.dispatch(
        "set_inverter_setting",
        {"inverterId": "inv-1", "setting": "lowSocAlarm", "value": 25, "identity": IDENTITY},
    )
    assert result == {"ok": True, "readBack": 25, "message": None}
    assert fc06 == [(57374, 25)]
    assert pauses and all(p == srne.PAUSE_S for p in pauses)


@pytest.mark.asyncio
async def test_write_executor_refuses_a_priority_held_by_an_island_event(monkeypatch):
    inv = FakeSrne()
    _pauses, fc06 = _patch_transport(monkeypatch, inv)
    prev = {"protocol": "srne", "outputPriority": 2, "chargerPriority": 2}
    hass = _Hass(_Events([{"inverterId": "inv-1", "executionState": {pp.PREV_KEY: prev}}]))
    result = await _executor(hass).dispatch(
        "set_inverter_setting",
        {"inverterId": "inv-1", "setting": "outputPriority", "value": 1, "identity": IDENTITY},
    )
    assert result["reason"] == "priority_profile_active"
    assert fc06 == []


@pytest.mark.asyncio
async def test_a_manual_priority_edit_makes_a_later_tagged_restore_skip(monkeypatch):
    inv = FakeSrne()
    _patch_transport(monkeypatch, inv)
    hass = _Hass(_Events([]))
    ex = _executor(hass)
    result = await ex.dispatch(
        "set_inverter_setting",
        {"inverterId": "inv-1", "setting": "outputPriority", "value": 1, "identity": IDENTITY},
    )
    assert result["ok"] is True
    prev = {"protocol": "srne", "outputPriority": 2, "chargerPriority": 2}
    skipped = await ex.dispatch("restore_priority_profile", {"prev": prev, "cmdId": "c-1"})
    assert skipped == {"skipped": True}
    assert inv.words[57860] == 1
    # An untagged restore still goes to its recovery path, which this
    # executor does not have: it stays unsupported, as before.
    with pytest.raises(NotImplementedError):
        await ex.dispatch("restore_priority_profile", {"prev": prev})


@pytest.mark.asyncio
async def test_write_executor_keeps_deye_settings_off_srne(monkeypatch):
    ex = _executor(_Hass(), model_id="victron_multiplus_ii_gx_6k5")
    with pytest.raises(NotImplementedError):
        await ex.dispatch("set_inverter_setting", {"setting": "buzzer", "value": 0})


# ── From the add-on's command entry point ──────────────────────────────
#
# The app sends an SRNE write to the add-on as a signed LAN command
# (POST /api/svitgrid/commands). It must reach the native WriteExecutor's
# SRNE writer, not stop at the command list or the view.


async def _post_srne_command(hass, monkeypatch, inv: FakeSrne, payload: dict):
    from custom_components.svitgrid.http_views import SvitgridCommandsView
    from custom_components.svitgrid.signing import generate_keypair
    from tests.test_commands_endpoint import (
        ISLAND_KEY,
        _FakeRequest,
        _install_executor,
        _install_keystore,
        _make_signed_body,
    )

    _patch_transport(monkeypatch, inv)
    private_key, pub_hex = generate_keypair()
    _install_keystore(hass, trusted_public_keys_hex={"phone-1": pub_hex})
    _install_executor(hass, "inv-1", _executor(hass))
    body = _make_signed_body(private_key, "phone-1", "set_inverter_setting", payload)
    resp = await SvitgridCommandsView().post(
        _FakeRequest(hass, island_key_header=ISLAND_KEY, body=body)
    )
    return resp.status, json.loads(resp.body)


@pytest.mark.asyncio
async def test_a_signed_lan_command_reaches_the_srne_writer(hass, monkeypatch):
    inv = FakeSrne()
    status, data = await _post_srne_command(
        hass,
        monkeypatch,
        inv,
        {"inverterId": "inv-1", "setting": "lowSocAlarm", "value": 25, "identity": IDENTITY},
    )
    assert status == 200, data
    assert data["result"] == {"ok": True, "readBack": 25, "message": None}
    assert inv.words[57374] == 25


@pytest.mark.asyncio
async def test_a_signed_lan_command_keeps_the_high_byte_guard(hass, monkeypatch):
    # 0xE00F holds a second value in its high byte: the writer refuses.
    inv = FakeSrne(words={57359: (3 << 8) | 5})
    status, data = await _post_srne_command(
        hass,
        monkeypatch,
        inv,
        {"inverterId": "inv-1", "setting": "dischargeCutoffSoc", "value": 10, "identity": IDENTITY},
    )
    assert status == 200, data
    assert data["result"]["ok"] is False
    assert inv.words[57359] == (3 << 8) | 5


# ── The schedule action: set_srne_schedule and restore_srne_schedule ───
#
# svitgrid D-4094: the Rules/Events action «Розклад заряду/розряду SRNE»
# writes the schedule words it names, one FC06 per changed word with a read
# back, and its restore writes the owner's values back only to the words that
# still hold what the action wrote.

SCHEDULE_KEYS = [
    *(f"chargeSlot{n}{e}" for n in (1, 2, 3) for e in ("Start", "End")),
    "timedChargeEnable",
    *(f"dischargeSlot{n}{e}" for n in (1, 2, 3) for e in ("Start", "End")),
    "timedDischargeEnable",
    *(f"chargeSlot{n}StopSoc" for n in (1, 2, 3)),
    *(f"dischargeSlot{n}StopSoc" for n in (1, 2, 3)),
    *(f"dischargeSlot{n}MaxPower" for n in (1, 2, 3)),
    *(f"chargeSlot{n}MaxPower" for n in (1, 2, 3)),
]


async def _schedule(inv: FakeSrne, command, values, *, expected=None, identity=IDENTITY, **kw):
    payload = {"inverterId": "inv-1", "values": values}
    if identity is not None:
        payload["identity"] = identity
    if expected is not None:
        payload["expected"] = expected
    if "deadline" in kw:
        payload["deadline"] = kw.pop("deadline")
    return await srne.apply_srne_schedule(
        command=command,
        payload=payload,
        read_ranges=inv.read_ranges,
        write_word=inv.write_word,
        sleep=kw.pop("sleep", Sleeps()),
        **kw,
    )


def test_the_schedule_keys_are_the_26_schedule_rows_of_the_catalogue():
    assert sorted(srne.SCHEDULE_KEYS) == sorted(SCHEDULE_KEYS)
    assert not any(
        c.key in srne.SCHEDULE_KEYS or c.above in srne.SCHEDULE_KEYS
        for c in srne.CATALOGUE.constraints
    )


@pytest.mark.asyncio
async def test_set_writes_one_word_per_changed_key_and_reads_each_back():
    inv = FakeSrne()
    result = await _schedule(
        inv,
        "set_srne_schedule",
        # chargeSlot1Start already holds 22:00: not written.
        {"chargeSlot1Start": "22:00", "chargeSlot1End": "05:30", "timedDischargeEnable": 1},
    )
    assert result == {
        "ok": True,
        "written": ["chargeSlot1End", "timedDischargeEnable"],
        # The live values before the write, for the island's restore (D-4094).
        "prev": {"chargeSlot1Start": "22:00", "chargeSlot1End": "06:00", "timedDischargeEnable": 0},
        "readBack": {
            "chargeSlot1Start": "22:00",
            "chargeSlot1End": "05:30",
            "timedDischargeEnable": 1,
        },
        "message": None,
    }
    assert inv.writes == [(57383, 5 * 256 + 30), (57395, 1)]
    # Every written word is read back on its own.
    assert [(57383, 1)] in inv.reads and [(57395, 1)] in inv.reads


@pytest.mark.asyncio
async def test_set_writes_the_optional_rows_when_the_unit_answers_them():
    inv = FakeSrne()
    result = await _schedule(
        inv, "set_srne_schedule", {"chargeSlot1StopSoc": 80, "chargeSlot1MaxPower": 3000}
    )
    assert result["ok"] is True
    assert inv.writes == [(57403, 80), (57418, 3000)]
    assert result["readBack"] == {"chargeSlot1StopSoc": 80, "chargeSlot1MaxPower": 3000}


@pytest.mark.asyncio
async def test_set_never_reads_outside_the_named_words_or_past_20():
    inv = FakeSrne()
    await _schedule(inv, "set_srne_schedule", {k: 0 for k in ("timedChargeEnable",)})
    read = inv.read_addresses()
    assert not any(srne.CATALOGUE.never_reads(a) for a in read)
    assert all(c <= 20 for call in inv.reads for _s, c in call)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["lowSocAlarm", "outputPriority", "dischargeCutoffSoc", "nonsuch"])
async def test_set_refuses_a_key_outside_the_schedule_unread(key):
    inv = FakeSrne()
    result = await _schedule(inv, "set_srne_schedule", {"chargeSlot1End": "05:00", key: 1})
    assert result["ok"] is False and result["reason"] == "setting_not_writable"
    assert result["failedKey"] == key
    assert inv.reads == [] and inv.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        {"chargeSlot1End": "24:00"},
        {"chargeSlot1End": "5:00"},
        {"timedChargeEnable": 2},
        {"chargeSlot1StopSoc": 101},
        {"chargeSlot1MaxPower": 12001},
        {},
        "chargeSlot1End",
    ],
)
async def test_set_refuses_a_value_off_the_catalogue_unread(values):
    inv = FakeSrne()
    result = await _schedule(inv, "set_srne_schedule", values)
    assert result["ok"] is False and result["reason"] == "setting_out_of_range"
    assert inv.reads == [] and inv.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [None, {"versions": VERSIONS, "serial": "OTHER"}])
async def test_set_refuses_another_or_no_identity_before_any_write(identity):
    inv = FakeSrne()
    result = await _schedule(
        inv, "set_srne_schedule", {"chargeSlot1End": "05:00"}, identity=identity
    )
    assert result["ok"] is False and result["reason"] == "inverter_unidentified"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_set_refuses_when_a_named_word_cannot_be_read():
    inv = FakeSrne(fail={57403})
    result = await _schedule(
        inv, "set_srne_schedule", {"chargeSlot1End": "05:00", "chargeSlot1StopSoc": 80}
    )
    assert result["ok"] is False and result["reason"] == "read_failed"
    assert inv.writes == []


@pytest.mark.asyncio
async def test_set_stops_at_the_first_failed_write():
    inv = FakeSrne()

    async def write_word(address, word):
        inv.writes.append((address, word))
        if address == 57394:
            raise OSError("logger closed")
        inv.words[address] = word

    result = await srne.apply_srne_schedule(
        command="set_srne_schedule",
        payload={
            "inverterId": "inv-1",
            "identity": IDENTITY,
            "values": {
                "chargeSlot1End": "05:00",
                "timedDischargeEnable": 1,
                "dischargeSlot3End": "01:00",
            },
        },
        read_ranges=inv.read_ranges,
        write_word=write_word,
        sleep=Sleeps(),
    )
    assert result["ok"] is False and result["reason"] == "write_failed"
    assert result["failedKey"] == "dischargeSlot3End"
    assert result["written"] == ["chargeSlot1End"]
    # Words go out in catalogue order; the switch after the failed word is
    # never written.
    assert [a for a, _w in inv.writes] == [57383, 57394]


@pytest.mark.asyncio
async def test_set_a_word_the_inverter_ignored_is_readback_mismatch():
    inv = FakeSrne(keep_old=True)
    result = await _schedule(inv, "set_srne_schedule", {"chargeSlot1End": "05:00"})
    assert result["ok"] is False and result["reason"] == "readback_mismatch"
    assert result["failedKey"] == "chargeSlot1End"
    assert result["written"] == []
    assert result["readBack"]["chargeSlot1End"] == "06:00"


@pytest.mark.asyncio
async def test_set_a_busy_logger_is_bus_busy():
    inv = FakeSrne()
    lock = asyncio.Lock()
    await lock.acquire()
    result = await _schedule(
        inv, "set_srne_schedule", {"chargeSlot1End": "05:00"}, lock=lock, lock_timeout_s=0.01
    )
    assert result["ok"] is False and result["reason"] == "bus_busy"
    assert inv.reads == [] and inv.writes == []


@pytest.mark.asyncio
async def test_restore_writes_back_only_the_words_still_holding_what_the_action_wrote():
    # The action wrote charge 1 23:00-07:00 and the switch off. The owner then
    # moved the end to 08:00 by hand: that word is superseded and kept.
    inv = FakeSrne(words={57382: 23 * 256, 57383: 8 * 256, 57388: 0})
    result = await _schedule(
        inv,
        "restore_srne_schedule",
        {"chargeSlot1Start": "22:00", "chargeSlot1End": "06:00", "timedChargeEnable": 1},
        expected={"chargeSlot1Start": "23:00", "chargeSlot1End": "07:00", "timedChargeEnable": 0},
    )
    assert result == {
        "ok": True,
        "written": ["chargeSlot1Start", "timedChargeEnable"],
        "superseded": ["chargeSlot1End"],
        "readBack": {
            "chargeSlot1Start": "22:00",
            "chargeSlot1End": "08:00",
            "timedChargeEnable": 1,
        },
        "message": None,
    }
    assert inv.writes == [(57382, 22 * 256), (57388, 1)]


@pytest.mark.asyncio
async def test_restore_with_every_word_changed_by_hand_writes_nothing():
    inv = FakeSrne()
    result = await _schedule(
        inv,
        "restore_srne_schedule",
        {"chargeSlot1End": "06:00"},
        expected={"chargeSlot1End": "07:00"},
    )
    assert result["ok"] is True
    assert result["written"] == [] and result["superseded"] == ["chargeSlot1End"]
    assert inv.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expected",
    [None, {}, {"chargeSlot1End": "25:00"}, {"chargeSlot1End": "07:00", "lowSocAlarm": 10}],
)
async def test_restore_needs_an_expected_value_for_every_key_unread(expected):
    inv = FakeSrne()
    result = await _schedule(
        inv, "restore_srne_schedule", {"chargeSlot1End": "06:00"}, expected=expected
    )
    assert result["ok"] is False
    assert result["reason"] in ("setting_out_of_range", "setting_not_writable")
    assert inv.reads == [] and inv.writes == []


def test_the_signed_binding_holds_identity_values_and_expected_whole():
    payload = {
        "inverterId": "inv-1",
        "identity": IDENTITY,
        "values": {"chargeSlot1End": "06:00", "timedChargeEnable": 1},
        "expected": {"chargeSlot1End": "07:00", "timedChargeEnable": 0},
    }
    bind = srne.schedule_binding_failure
    assert bind("restore_srne_schedule", {**payload}, payload) is None
    # A rule's envelope signs none of them: nothing to bind.
    assert bind("set_srne_schedule", {"authorizedCommands": ["set_srne_schedule"]}, payload) is None
    # Another command is not this check's business.
    assert bind("set_inverter_setting", {"values": {}}, payload) is None
    for field, other in (
        ("identity", {"versions": VERSIONS, "serial": "OTHER"}),
        ("values", {"chargeSlot1End": "06:00", "timedChargeEnable": True}),
        ("values", {"chargeSlot1End": "06:00"}),
        ("expected", {"chargeSlot1End": "07:00", "timedChargeEnable": 0.0}),
    ):
        assert (
            bind("restore_srne_schedule", {**payload, field: other}, payload) == "schedule_binding"
        )
    # A signed field the payload drops is refused too.
    short = {k: v for k, v in payload.items() if k != "expected"}
    assert bind("restore_srne_schedule", payload, short) == "schedule_binding"


# ── WriteExecutor and the command entry points ─────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["set_srne_schedule", "restore_srne_schedule"])
async def test_both_schedule_commands_are_dispatchable(command):
    from custom_components.svitgrid.const import DISPATCHABLE_COMMANDS
    from custom_components.svitgrid.executors.edge_box import EDGE_SIGNED_COMMANDS

    assert command in DISPATCHABLE_COMMANDS
    assert command in EDGE_SIGNED_COMMANDS


@pytest.mark.asyncio
async def test_write_executor_runs_the_schedule_with_fc06(monkeypatch):
    inv = FakeSrne()
    _pauses, fc06 = _patch_transport(monkeypatch, inv)
    ex = _executor(_Hass())
    result = await ex.dispatch(
        "set_srne_schedule",
        {"inverterId": "inv-1", "identity": IDENTITY, "values": {"dischargeSlot2Start": "12:15"}},
    )
    assert result["ok"] is True and result["written"] == ["dischargeSlot2Start"]
    assert fc06 == [(57391, 12 * 256 + 15)]
    restored = await ex.dispatch(
        "restore_srne_schedule",
        {
            "inverterId": "inv-1",
            "identity": IDENTITY,
            "values": {"dischargeSlot2Start": "00:00"},
            "expected": {"dischargeSlot2Start": "12:15"},
        },
    )
    assert restored["ok"] is True and restored["written"] == ["dischargeSlot2Start"]
    assert fc06[-1] == (57391, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["set_srne_schedule", "restore_srne_schedule"])
async def test_write_executor_keeps_the_schedule_off_other_models(command):
    ex = _executor(_Hass(), model_id="victron_multiplus_ii_gx_6k5")
    with pytest.raises(NotImplementedError):
        await ex.dispatch(command, {"inverterId": "inv-1", "values": {}})


async def _post_signed(hass, monkeypatch, inv: FakeSrne, command, payload, signed_payload=None):
    from custom_components.svitgrid.http_views import SvitgridCommandsView
    from custom_components.svitgrid.signing import generate_keypair
    from tests.test_commands_endpoint import (
        ISLAND_KEY,
        _FakeRequest,
        _install_executor,
        _install_keystore,
        _make_signed_body,
    )

    _patch_transport(monkeypatch, inv)
    private_key, pub_hex = generate_keypair()
    _install_keystore(hass, trusted_public_keys_hex={"phone-1": pub_hex})
    _install_executor(hass, "inv-1", _executor(hass))
    body = _make_signed_body(private_key, "phone-1", command, signed_payload or payload)
    body["payload"] = payload
    resp = await SvitgridCommandsView().post(
        _FakeRequest(hass, island_key_header=ISLAND_KEY, body=body)
    )
    return resp.status, json.loads(resp.body)


SIGNED_RESTORE = {
    "inverterId": "inv-1",
    "identity": IDENTITY,
    "values": {"chargeSlot1End": "06:00"},
    "expected": {"chargeSlot1End": "07:00"},
}


@pytest.mark.asyncio
async def test_a_signed_lan_restore_reaches_the_schedule_writer(hass, monkeypatch):
    inv = FakeSrne(words={57383: 7 * 256})
    status, data = await _post_signed(
        hass, monkeypatch, inv, "restore_srne_schedule", SIGNED_RESTORE
    )
    assert status == 200, data
    assert data["result"]["ok"] is True and data["result"]["written"] == ["chargeSlot1End"]
    assert inv.words[57383] == 6 * 256


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,other",
    [
        ("identity", {"versions": VERSIONS, "serial": "OTHER"}),
        ("values", {"chargeSlot1End": "03:00"}),
        ("expected", {"chargeSlot1End": "06:00"}),
    ],
)
async def test_a_lan_schedule_command_off_its_signature_is_refused(hass, monkeypatch, field, other):
    inv = FakeSrne(words={57383: 7 * 256})
    status, data = await _post_signed(
        hass,
        monkeypatch,
        inv,
        "restore_srne_schedule",
        {**SIGNED_RESTORE, field: other},
        signed_payload=SIGNED_RESTORE,
    )
    assert status == 403 and data["error"] == "command_mismatch"
    assert inv.writes == [] and inv.words[57383] == 7 * 256


@pytest.mark.asyncio
async def test_a_failed_set_still_reports_the_prev_of_every_word_it_read():
    inv = FakeSrne(keep_old=True)
    result = await _schedule(inv, "set_srne_schedule", {"chargeSlot1End": "05:00"})
    assert result["ok"] is False and result["prev"] == {"chargeSlot1End": "06:00"}
    refused = await _schedule(FakeSrne(), "set_srne_schedule", {"chargeSlot1End": "25:00"})
    assert refused["prev"] == {}


@pytest.mark.asyncio
async def test_a_set_takes_a_deadline_the_add_on_has_no_use_for():
    # The S3 keeps a restore receipt until the deadline; the add-on's own
    # island scheduler restores, so it only checks the field's type.
    ok = await _schedule(
        FakeSrne(), "set_srne_schedule", {"chargeSlot1End": "05:00"}, deadline=1_800_000_000
    )
    assert ok["ok"] is True
    for bad in ("soon", -1, 1.5, True):
        result = await _schedule(
            FakeSrne(), "set_srne_schedule", {"chargeSlot1End": "05:00"}, deadline=bad
        )
        assert result["reason"] == "setting_out_of_range"


@pytest.mark.asyncio
async def test_a_repeated_restore_after_a_verified_one_writes_nothing():
    inv = FakeSrne(words={57383: 7 * 256})
    restore = {"expected": {"chargeSlot1End": "07:00"}}
    first = await _schedule(inv, "restore_srne_schedule", {"chargeSlot1End": "06:00"}, **restore)
    assert first["written"] == ["chargeSlot1End"]
    second = await _schedule(inv, "restore_srne_schedule", {"chargeSlot1End": "06:00"}, **restore)
    assert second["ok"] is True and second["written"] == []
    assert second["superseded"] == ["chargeSlot1End"]
    assert inv.writes == [(57383, 6 * 256)]


def test_the_signed_binding_holds_the_deadline_too():
    payload = {"identity": IDENTITY, "values": {"chargeSlot1End": "06:00"}, "deadline": 100}
    bind = srne.schedule_binding_failure
    assert bind("set_srne_schedule", payload, payload) is None
    assert bind("set_srne_schedule", {**payload, "deadline": 200}, payload) == "schedule_binding"


# ── The window checks (the same rules as the API and the phone) ────────


def _words(**clocks) -> dict:
    """Schedule words by key: every window not set and both switches on, then *clocks*."""
    words = {k: 0 for k in srne.SCHEDULE_KEYS if k.endswith(("Start", "End"))}
    words.update(timedChargeEnable=1, timedDischargeEnable=1)
    for key, value in clocks.items():
        if isinstance(value, str):
            h, m = value.split(":")
            value = int(h) * 256 + int(m)
        words[key] = value
    return words


_C1 = {"chargeSlot1Start": "23:00", "chargeSlot1End": "06:00"}


@pytest.mark.parametrize(
    "clocks,reason",
    [
        ({}, None),
        # 00:00-00:00 is a window not set; 23:00-06:00 crosses midnight.
        (_C1, None),
        ({"chargeSlot1Start": "05:00", "chargeSlot1End": "05:00"}, "window_start_equals_end"),
        ({**_C1, "chargeSlot2Start": "05:00", "chargeSlot2End": "07:00"}, "window_overlap"),
        # Touching ends do not overlap.
        ({**_C1, "chargeSlot2Start": "06:00", "chargeSlot2End": "07:00"}, None),
        (
            {**_C1, "dischargeSlot1Start": "03:00", "dischargeSlot1End": "08:00"},
            "charge_discharge_overlap",
        ),
        # A group switched off never acts, so it cannot clash with the other.
        (
            {
                **_C1,
                "dischargeSlot1Start": "03:00",
                "dischargeSlot1End": "08:00",
                "timedDischargeEnable": 0,
            },
            None,
        ),
    ],
)
def test_the_window_checks(clocks, reason):
    assert srne.schedule_window_refusal(_words(**clocks)) == reason


@pytest.mark.parametrize(
    "values,reason",
    [
        (_C1, None),
        ({"chargeSlot1Start": "23:00"}, "window_incomplete"),
        ({"dischargeSlot2End": "01:00"}, "window_incomplete"),
        ({"timedChargeEnable": 1, "chargeSlot1StopSoc": 80}, None),
    ],
)
def test_a_window_is_set_whole(values, reason):
    assert srne.schedule_incomplete_window(values) == reason
