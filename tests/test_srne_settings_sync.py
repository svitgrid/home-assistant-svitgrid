"""The SRNE Anenji 12 kW settings snapshot over a Solarman logger (svitgrid D-2304).

The add-on reads the catalogue's identity and settings blocks, keeps the
body as the island settings snapshot, and posts it to the cloud's
``sync-settings`` route when cloud copy is on: the body an Edge board posts,
``{protocol: "srne", identity?, blocks}``.
"""

from __future__ import annotations

import pytest

from custom_components.svitgrid.api_client import SettingsSyncRejected
from custom_components.svitgrid.harvest import srne_settings as srne
from custom_components.svitgrid.harvest import transport
from custom_components.svitgrid.settings_read_plan import (
    onboarding_body,
    settings_read_plan_for,
    settings_snapshot_kind_for,
)
from custom_components.svitgrid.settings_sync import (
    missing_snapshot_error,
    settings_snapshot_response,
    settings_sync_tick,
)

from .harvest.test_srne_settings import IDENTITY, OPTIONAL_WORDS, SETTINGS_WORDS, _identity_words

MODEL = "srne_anenji_12k"


class _FakeHass:
    def __init__(self):
        self.data = {}

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _Api:
    def __init__(self, ok=True, rejected=None):
        self.ok = ok
        self.rejected = rejected
        self.calls: list[dict] = []

    async def sync_srne_settings(self, *, api_key, inverter_id, model_id, body):
        self.calls.append(
            {"api_key": api_key, "inverter_id": inverter_id, "model_id": model_id, "body": body}
        )
        if self.rejected:
            raise SettingsSyncRejected(self.rejected, "no")
        return self.ok


def _inv(protocol="solarman_v5"):
    return {
        "inverter_id": "inv-1",
        "model_id": MODEL,
        "harvest_config": {
            "ip": "10.0.0.9",
            "port": "8899",
            "logger_serial": "1700000000",
            "slave_id": "1",
            "protocol": protocol,
            "model_id": MODEL,
        },
    }


def _stub(monkeypatch, *, fail=(), words=None):
    calls: list[dict] = []
    every = {**_identity_words(), **SETTINGS_WORDS, **OPTIONAL_WORDS, **(words or {})}

    def fake_read(cfg, ranges, *, pause_s=0.0):
        calls.append({"ranges": list(ranges), "pause_s": pause_s})
        out: dict = {}
        for unit, start, count, fc in ranges:
            assert fc == "FC03"
            for a in range(start, start + count):
                if a in every and a not in fail:
                    out.setdefault(unit, {})[a] = every[a]
        return out

    monkeypatch.setattr(transport, "_read_solarman", fake_read)
    return calls


def test_the_12k_has_the_srne_snapshot_kind_and_plan():
    assert settings_snapshot_kind_for(MODEL) == "srne"
    plan = settings_read_plan_for(MODEL, _inv()["harvest_config"], False)
    assert plan is not None and plan.kind == "srne"
    assert plan.blocks == srne.CATALOGUE.read_blocks
    # An SRNE never sits on an EyBond collector.
    assert settings_read_plan_for(MODEL, {"protocol": "eybond_at"}, True) is None


async def test_the_read_asks_for_20_words_at_most_with_a_pause(monkeypatch):
    calls = _stub(monkeypatch)
    snapshots: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        _Api(),
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        snapshots=snapshots,
    )
    assert len(calls) == 1
    ranges = calls[0]["ranges"]
    assert calls[0]["pause_s"] == srne.PAUSE_S
    assert all(count <= 20 for _u, _s, count, _fc in ranges)
    read = {a for _u, s, c, _fc in ranges for a in range(s, s + c)}
    assert not read & {0x0211, 0xE206, 0xE207, *range(0xE041, 0xE047), 0xE04D}
    assert read >= {20, 53, 72, 57348, 57359, 57382, 57395, 57886, 57403, 57420}
    # The optional blocks come last, after every required block.
    assert [(s, c) for _u, s, c, _fc in ranges][-2:] == [(57403, 6), (57415, 6)]


async def test_a_read_is_kept_and_uploaded_when_cloud_copy_is_on(monkeypatch):
    _stub(monkeypatch)
    api = _Api()
    snapshots: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        snapshots=snapshots,
    )
    body = snapshots["inv-1"]["body"]
    assert snapshots["inv-1"]["kind"] == "srne"
    assert body["protocol"] == "srne"
    assert body["identity"] == IDENTITY
    assert [b["startRegister"] for b in body["blocks"]] == [
        s for s, _c in (*srne.CATALOGUE.read_blocks, *srne.CATALOGUE.optional_read_blocks)
    ]
    assert api.calls == [
        {"api_key": "key", "inverter_id": "inv-1", "model_id": MODEL, "body": body}
    ]
    served = settings_snapshot_response(snapshots["inv-1"])
    assert served["inverterId"] == "inv-1"
    assert served["modelId"] == MODEL
    assert served["protocol"] == "srne"
    assert served["identity"] == IDENTITY
    assert served["blocks"] == body["blocks"]
    assert "readAt" in served


async def test_an_unchanged_read_is_not_uploaded_again_before_the_heartbeat(monkeypatch):
    _stub(monkeypatch)
    api = _Api()
    cache: dict = {}
    for now in (1.0, 61.0):
        await settings_sync_tick(
            _FakeHass(), api, "key", [_inv()], cache, now_monotonic_fn=lambda n=now: n
        )
    assert len(api.calls) == 1


async def test_cloud_copy_off_keeps_the_read_on_the_lan(monkeypatch):
    _stub(monkeypatch)
    api = _Api()
    snapshots: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        cloud_ingest_enabled=False,
        snapshots=snapshots,
    )
    assert api.calls == []
    assert snapshots["inv-1"]["body"]["protocol"] == "srne"


async def test_a_unit_that_refuses_the_identity_still_mirrors(monkeypatch):
    _stub(monkeypatch, fail=set(range(53, 73)))
    api = _Api()
    snapshots: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        snapshots=snapshots,
    )
    assert "identity" not in snapshots["inv-1"]["body"]
    assert "identity" not in api.calls[0]["body"]


async def test_an_optional_block_the_unit_refuses_is_left_out_not_fatal(monkeypatch):
    _stub(monkeypatch, fail={57404})
    api = _Api()
    snapshots: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        snapshots=snapshots,
    )
    starts = [b["startRegister"] for b in snapshots["inv-1"]["body"]["blocks"]]
    assert starts == [*(s for s, _c in srne.CATALOGUE.read_blocks), 57415]
    assert api.calls[0]["body"] == snapshots["inv-1"]["body"]


async def test_a_unit_without_either_optional_block_still_mirrors(monkeypatch):
    _stub(monkeypatch, fail=set(OPTIONAL_WORDS))
    api = _Api()
    snapshots: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        snapshots=snapshots,
    )
    starts = [b["startRegister"] for b in snapshots["inv-1"]["body"]["blocks"]]
    assert starts == [s for s, _c in srne.CATALOGUE.read_blocks]
    assert len(api.calls) == 1


async def test_a_missing_settings_word_keeps_nothing_and_uploads_nothing(monkeypatch):
    _stub(monkeypatch, fail={57870})
    api = _Api()
    snapshots: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        snapshots=snapshots,
    )
    assert snapshots == {}
    assert api.calls == []


async def test_a_rejected_upload_backs_off(monkeypatch):
    _stub(monkeypatch)
    api = _Api(rejected=403)
    backoff: dict = {}
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 1.0,
        backoff_until=backoff,
    )
    assert backoff["inv-1"] > 1.0
    await settings_sync_tick(
        _FakeHass(),
        api,
        "key",
        [_inv()],
        {},
        now_monotonic_fn=lambda: 2.0,
        backoff_until=backoff,
    )
    assert len(api.calls) == 1


def test_an_unread_12k_is_not_read_yet():
    hass = _FakeHass()
    hass.data = {"svitgrid": {"e1": {"entry_data": {"inverters": [_inv()]}}}}
    assert missing_snapshot_error(hass, "inv-1") == "not_read_yet"


def _good_body():
    return srne.snapshot_body({**_identity_words(), **SETTINGS_WORDS, **OPTIONAL_WORDS})


def test_an_onboarding_body_in_the_contract_shape_is_accepted():
    body, error = onboarding_body("srne", _good_body())
    assert error is None
    assert body == _good_body()
    no_identity = {k: v for k, v in _good_body().items() if k != "identity"}
    assert onboarding_body("srne", no_identity) == (no_identity, None)


@pytest.mark.parametrize("keep", [(), (57403,), (57415,)])
def test_an_onboarding_body_may_leave_out_an_optional_block(keep):
    body = _good_body()
    required = len(srne.CATALOGUE.read_blocks)
    body["blocks"] = body["blocks"][:required] + [
        b for b in body["blocks"][required:] if b["startRegister"] in keep
    ]
    assert onboarding_body("srne", body) == (body, None)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda b: b.update(protocol="smg"), "bad_body"),
        (lambda b: b.update(identity={"versions": [1, 2], "serial": "x"}), "bad_body"),
        (lambda b: b["blocks"].pop(-3), "bad_range"),
        (lambda b: b["blocks"][0].update(startRegister=57349), "bad_range"),
        (lambda b: b["blocks"][1]["registers"].__setitem__(0, 70000), "bad_registers"),
        (lambda b: b["blocks"].pop(1), "bad_range"),
        (lambda b: b["blocks"].append(b["blocks"][-1]), "bad_range"),
        (lambda b: b["blocks"].__setitem__(slice(-2, None), b["blocks"][-2:][::-1]), "bad_range"),
        (lambda b: b["blocks"][-1]["registers"].pop(), "bad_range"),
        (lambda b: b["blocks"][-1]["registers"].__setitem__(0, -1), "bad_registers"),
    ],
)
def test_an_onboarding_body_off_the_contract_is_refused(change, error):
    body = _good_body()
    change(body)
    assert onboarding_body("srne", body) == (None, error)
