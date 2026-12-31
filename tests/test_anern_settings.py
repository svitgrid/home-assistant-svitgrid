"""Where the settings of an Anern go in and out (svitgrid D-3743).

The signed local command, the settings the app is served, the copy for the
cloud, an Anern on an adopted ED board, and that no rule reaches any of them.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.svitgrid import edge_api, settings_sync
from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.executors.edge_box import EdgeBoxExecutor
from custom_components.svitgrid.executors.pi30_stick_executor import SnapshotFailed
from custom_components.svitgrid.eybond_at import pi30_settings
from custom_components.svitgrid.harvest.brand_commands import (
    brand_kind,
    is_smg_priority_inverter,
    island_writes,
    priority_profile_protocol,
)
from custom_components.svitgrid.harvest.event_evaluator import evaluate_event
from custom_components.svitgrid.harvest.event_scheduler_loop import _dispatch_all
from custom_components.svitgrid.http_views import SvitgridCommandsView
from custom_components.svitgrid.island_lan import SvitgridIslandStatusView
from custom_components.svitgrid.settings_read_plan import (
    ANERN_MODELS,
    settings_read_plan_for,
    settings_snapshot_kind_for,
)
from custom_components.svitgrid.settings_sync import settings_sync_tick
from custom_components.svitgrid.signing import generate_keypair, sign_payload

from . import test_commands_endpoint as endpoint
from . import test_edge_api as edge
from . import test_island_lan as island
from .harvest import test_brand_commands as brand
from .test_executors import test_edge_box as board

PN = "E50000200000000001"
MODEL = "anern_evo_6200"
CONFIG = {"protocol": "eybond_at", "collector_pn": PN, "model_id": MODEL}
BODY = {
    "protocol": "pi30",
    "qpiri": "230.0 27.0 230.0 50.0 27.0 6200 6200 48.0 46.0 44.0 56.4 "
    "54.0 2 30 060 0 1 1 1 01 0 0 54.0 0 1 46.0 10 44.0",
    "qflag": "EakuvxyzDbj",
    "framing": "binary",
}
ON_A_BOARD = [
    {"modelId": MODEL, "transport": transport, "protocolId": protocol}
    for transport, protocol in (
        ("eybond_at", "eybond_at"),
        (None, "eybond_at"),
        ("pi30_serial", "pi30"),
        ("modbus_rtu", "smg"),
        (None, None),
    )
]


class Executor:
    """The Anern's, as far as its callers know it."""

    manual_only = True
    repeats_answer = True

    def __init__(self, answer=None, *, snapshot=BODY, error=None):
        self.answer = answer or {"ok": True, "settings": {"buzzer": 0}}
        self.snapshot, self.error = snapshot, error
        self.calls: list = []
        self.began = asyncio.Event()
        self.may_end = asyncio.Event()
        self.may_end.set()

    async def dispatch(self, command, payload):
        self.calls.append((command, payload))
        self.began.set()
        await self.may_end.wait()
        if self.error:
            raise self.error
        return self.answer

    async def read_snapshot(self):
        if isinstance(self.snapshot, Exception):
            raise self.snapshot
        return dict(self.snapshot)


# ── the signed local command ───────────────────────────────────────────────


@pytest.fixture
def command(hass):
    """Posts one signed write; every call sends the same body."""
    private_key, public_hex = generate_keypair()
    endpoint._install_keystore(hass, trusted_public_keys_hex={"admin": public_hex})
    body = endpoint._make_signed_body(
        private_key,
        "admin",
        "set_inverter_setting",
        {"inverterId": endpoint.INVERTER_ID, "setting": "buzzer", "value": 0},
        command_id="cmd-1",
    )
    other = endpoint._make_signed_body(
        private_key,
        "admin",
        "set_inverter_setting",
        {"inverterId": endpoint.INVERTER_ID, "setting": "backlight", "value": 0},
        command_id="cmd-1",
    )
    view = SvitgridCommandsView()

    async def post(executor, *, another=False):
        endpoint._install_executor(hass, endpoint.INVERTER_ID, executor)
        sent = other if another else body
        request = endpoint._FakeRequest(hass, island_key_header=endpoint.ISLAND_KEY, body=sent)
        response = await view.post(request)
        return response.status, json.loads(response.body)

    return post


UNKNOWN = {"ok": False, "error": "pi30_write_unconfirmed", "held": None, "settings": {}}


@pytest.mark.parametrize("answer", [None, UNKNOWN])
async def test_a_repeated_command_gets_the_first_answer(command, answer):
    executor = Executor(answer)
    first = await command(executor)
    assert first == (200, {"ok": True, "result": executor.answer})
    assert await command(executor) == (200, first[1] | {"deduped": True})
    assert len(executor.calls) == 1


async def test_the_app_hangs_up_and_asks_again(command):
    executor = Executor(UNKNOWN)
    executor.may_end.clear()
    lost = asyncio.create_task(command(executor))
    await asyncio.sleep(0.01)
    lost.cancel()
    await asyncio.gather(lost, return_exceptions=True)
    again = asyncio.create_task(command(executor))
    await asyncio.sleep(0.01)
    executor.may_end.set()
    assert (await again)[1]["result"] == UNKNOWN
    assert len(executor.calls) == 1


@pytest.mark.parametrize("running", [True, False])
async def test_another_write_under_the_same_id_is_refused(command, running):
    """The id is not signed. The first answer says nothing about the second."""
    executor = Executor()
    if running:
        executor.may_end.clear()
    first = asyncio.create_task(command(executor))
    await asyncio.sleep(0.01)
    assert await command(executor, another=True) == (409, {"error": "command_id_reused"})
    executor.may_end.set()
    assert (await first)[0] == 200
    assert len(executor.calls) == 1


@pytest.mark.parametrize(
    ("error", "status"), [(NotImplementedError("no"), 422), (RuntimeError("a bug"), 502)]
)
async def test_an_error_is_an_answer_too(command, error, status):
    executor = Executor(error=error)
    assert (await command(executor))[0] == status
    assert (await command(executor))[0] == status
    assert len(executor.calls) == 1


# ── the settings: what is read, served and copied to the cloud ─────────────


class Api:
    def __init__(self):
        self.sent = []

    async def sync_pi30_settings(self, **kw):
        self.sent.append(kw)
        return True


def station(executor=None, config=CONFIG, **data):
    inverters = [{"inverter_id": "i", "model_id": MODEL, "harvest_config": config}]
    data = {"api_key": "key", "cloud_ingest_enabled": True, "inverters": inverters} | data
    entry = SimpleNamespace(entry_id="e", data=data, options={})
    executors = {"i": executor} if executor else {}
    state = {"executors_by_inverter": executors, "settings_snapshots": {}, "eybond_hub": object()}
    return SimpleNamespace(data={DOMAIN: {"e": state}}), entry


async def tick(hass, entry, api, *, cloud=True, cache=None, inverters=None, backoff_until=None):
    snapshots = hass.data[DOMAIN]["e"]["settings_snapshots"]
    await settings_sync_tick(
        hass,
        api,
        "key" if cloud else None,
        inverters or entry.data["inverters"],
        {} if cache is None else cache,
        now_monotonic_fn=lambda: 1000,
        backoff_until=backoff_until,
        cloud_ingest_enabled=cloud,
        snapshots=snapshots,
        eybond_hub=hass.data[DOMAIN]["e"]["eybond_hub"],
        entry=entry,
    )
    return snapshots.get("i")


def test_the_models_are_those_of_the_catalogue():
    assert ANERN_MODELS == pi30_settings.ANERN_MODELS
    models = ANERN_MODELS | pi30_settings.READ_ONLY_MODELS
    cable = {"anern_fgi_du4200", "anern_fgi_du4200_12v"}
    assert models == {f"anern_evo_{n}" for n in (2000, 3200, 4200, 6200, 7200, 8200, 10200)} | cable
    assert {settings_snapshot_kind_for(m) for m in models} == {"pi30"}


@pytest.mark.parametrize(
    ("model", "config", "eybond", "read"),
    [
        (MODEL, CONFIG, True, True),
        (MODEL, {"protocol": "eybond_at"}, True, False),
        (MODEL, {"protocol": "solarman_v5"}, False, False),
        ("edecoa_em_624a", CONFIG, True, False),
        ("anenji_anj_6200", CONFIG, True, True),
    ],
)
def test_who_is_read(model, config, eybond, read):
    plan = settings_read_plan_for(model, config, eybond)
    assert (plan is not None) is read
    if read:
        assert plan.kind == ("pi30" if model == MODEL else "smg")


async def test_a_read_is_served_and_sent():
    api, cache = Api(), {}
    hass, entry = station(Executor())
    snapshot = await tick(hass, entry, api, cache=cache)
    assert settings_sync.settings_snapshot_response(snapshot) == {
        "inverterId": "i",
        "modelId": MODEL,
        **BODY,
        "readAt": snapshot["read_at"],
    }
    sent = {"api_key": "key", "inverter_id": "i", "model_id": MODEL, "body": BODY}
    assert api.sent == [sent]
    await tick(hass, entry, api, cache=cache)
    assert len(api.sent) == 1, "unchanged"
    hass.data[DOMAIN]["e"]["executors_by_inverter"]["i"].snapshot = BODY | {"framing": "at"}
    await tick(hass, entry, api, cache=cache)
    assert api.sent[1]["body"]["framing"] == "at"


async def test_an_island_sends_nothing():
    api = Api()
    hass, entry = station(Executor())
    assert (await tick(hass, entry, api, cloud=False))["body"] == BODY
    assert api.sent == []


async def test_an_island_that_still_has_a_key_sends_nothing():
    api = Api()
    hass, entry = station(Executor())
    await settings_sync_tick(
        hass,
        api,
        "key",
        entry.data["inverters"],
        {},
        now_monotonic_fn=lambda: 1000,
        cloud_ingest_enabled=False,
        snapshots={},
        eybond_hub=object(),
    )
    assert api.sent == []


@pytest.mark.parametrize(
    "change",
    [
        {"cloud_ingest_enabled": False},
        {"api_key": "another"},
        {"inverters": []},
        {
            "inverters": [
                {"inverter_id": "i", "harvest_config": CONFIG | {"collector_pn": "E5000099"}}
            ]
        },
    ],
    ids=["opted out", "paired again", "removed", "another stick"],
)
async def test_a_station_that_changed_during_the_read_sends_nothing(change):
    api = Api()
    hass, entry = station(Executor())
    inverters = entry.data["inverters"]
    entry.data = entry.data | change
    await tick(hass, entry, api, inverters=inverters)
    assert api.sent == []


@pytest.mark.parametrize("executor", [None, Executor(snapshot=SnapshotFailed("no stick"))])
async def test_a_failed_read_keeps_the_last_one(executor):
    api = Api()
    hass, entry = station(executor)
    old = hass.data[DOMAIN]["e"]["settings_snapshots"]["i"] = {"read_at": "before"}
    assert await tick(hass, entry, api) is old
    assert api.sent == []


# ── an Anern on an adopted ED board ────────────────────────────────────────


@pytest.mark.parametrize("key", sorted(pi30_settings.WRITABLE))
@pytest.mark.parametrize("inverter", ON_A_BOARD[:3])
async def test_the_board_gets_every_setting(tmp_path, key, inverter):
    """`backlight` and `maxChargeCurrent` are SMG II names too."""
    queue = await board._queue(tmp_path)

    async def smg_settings(_inverter_id):
        raise AssertionError("no SMG II check has a say here")

    executor = EdgeBoxExecutor(queue, "EC-1", "i", inverter=inverter, settings_for=smg_settings)
    payload = {"inverterId": "i", "setting": key, "value": 1}
    result, row = await asyncio.gather(
        executor.dispatch("set_inverter_setting", payload, signing=board.SIGNING),
        board._box_acks(
            queue, "EC-1", success=True, result={"ok": True}, rejected=None, reason=None
        ),
    )
    assert result["ok"] and row["payload"] == payload and row["signing"] == board.SIGNING


async def test_the_settings_of_a_board_are_accepted_and_served():
    store = edge._FakeReadingStore()
    inverters = {"i": {"inverterId": "i", **ON_A_BOARD[0]}}
    hass = edge._hass_with_store(edge._keystore(edge._box(inverters=inverters)), store)
    body = {"inverterId": "i", "modelId": MODEL, **BODY}
    sent = await edge._call(
        edge_api.EdgeSyncSettingsView, "post", hass, api_key=edge.BOX_KEY, body=body
    )
    assert edge._json(sent) == {"ok": True}
    snapshot, error = await settings_sync.find_edge_settings_snapshot(hass, "i")
    assert error is None and snapshot["kind"] == "pi30" and snapshot["body"] == BODY


# ── no rule, calendar or priority profile ──────────────────────────────────


@pytest.mark.parametrize("inverter", ON_A_BOARD)
def test_an_anern_on_a_board_has_no_profile(inverter):
    protocol = priority_profile_protocol(MODEL, inverter["transport"], inverter["protocolId"])
    assert protocol is None
    assert not is_smg_priority_inverter(inverter)
    assert brand_kind(inverter) == brand_kind(inverter, {"kind": "pi30", "body": BODY}) == "none"
    # What is left switches the board's sockets.
    assert island_writes(inverter) == {
        "writableActions": ["smart_device", "smart_device_except"],
        "modes": ["lower_consumption", "consume_from_sun"],
    }


@pytest.mark.parametrize("inverter", ON_A_BOARD)
@pytest.mark.parametrize("mode", ["battery_charge", "use_battery", "sell_to_grid", "gen_force"])
def test_a_calendar_event_sends_nothing(inverter, mode):
    event = {
        "id": "evt",
        "inverterId": "i",
        "enabled": True,
        "mode": mode,
        "schedule": brand._ALL_DAY,
        "config": {"targetSoc": 100, "chargeSource": "grid"},
        "executionState": {"status": "idle"},
    }
    decision = evaluate_event(
        event, brand._READING, {"status": "idle"}, brand._NOW, brand.TZ, inverter=inverter
    )
    assert decision.commands == []
    assert decision.skip_reason == "unsupported_field"


@pytest.mark.parametrize("inverter", ON_A_BOARD)
def test_a_threshold_rule_sends_nothing(inverter):
    decision = evaluate_event(
        brand._custom_event(brand._PI30_ACTION),
        brand._READING,
        {"status": "pending_condition"},
        brand._NOW,
        brand.TZ,
        inverter=inverter,
        settings={"inverter_id": "i", "model_id": MODEL, "kind": "pi30", "body": BODY},
    )
    assert decision.commands == []


@pytest.mark.parametrize("on_board", [True, False])
@pytest.mark.parametrize(
    "name",
    ["set_inverter_setting", "set_battery_charge", "apply_priority_profile", "set_pi30_thresholds"],
)
async def test_a_rule_that_reaches_the_executor_is_refused(on_board, name):
    executor = EdgeBoxExecutor(None, "EC-1", "i", inverter=ON_A_BOARD[0]) if on_board else None
    executor = executor or Executor()
    executor.dispatch = AsyncMock()
    payload = {"inverterId": "i", "setting": "outputPriority", "value": 2}
    failure, results = await _dispatch_all(executor, [(name, payload)], board.SIGNING)
    executor.dispatch.assert_not_awaited()
    assert failure.reason == "unsupported_field" and results == []


async def test_a_command_from_the_cloud_is_refused():
    admin, admin_public = generate_keypair()
    ours, _ = generate_keypair()
    payload = {"inverterId": "i", "setting": "outputPriority", "value": 2}
    event = {
        "command": "set_inverter_setting",
        "commandId": "c",
        "inverterId": "i",
        "payload": payload,
    }
    executor, api = Executor(), AsyncMock()
    await process_command(
        command={
            "commandId": "c",
            "command": "set_inverter_setting",
            "payload": payload,
            "signature": sign_payload(event, admin),
            "signingKeyId": "admin",
            "signedEventData": event,
        },
        api_client=api,
        api_key="k",
        trusted_public_keys_hex={"admin": admin_public},
        our_private_key=ours,
        our_signing_key_id="ours",
        executor_version="0.40.0",
        keystore=AsyncMock(),
        executors_by_inverter={"i": executor},
        envelope_enforce=False,
    )
    assert executor.calls == []
    assert api.ack_command.call_args.kwargs["body"]["rejected"]


async def test_the_status_of_the_island_offers_no_rule(hass):
    await island._keystore(hass, island._Admin())
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            "api_key": "k",
            "edge_device_id": "ed-1",
            "cloud_ingest_enabled": False,
            "inverters": [{"inverter_id": "i", "harvest_config": CONFIG}],
        },
    )
    entry.add_to_hass(hass)
    island._entry_state(hass, entry)
    status = island._body(await SvitgridIslandStatusView().get(island._Req(hass)))
    assert status["inverters"]["i"] == {
        "host": "ha",
        "readSource": "native",
        "writableActions": [],
        "modes": [],
        "strings": [],
    }
