import json
from datetime import UTC, datetime

import pytest

from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.http_views import (
    SvitgridHealthView,
    SvitgridHistoryView,
    SvitgridLiveView,
    SvitgridSyncStatusView,
    _today,
)


class _FakeStore:
    def __init__(self):
        self.history_args = None
        self.hourly_args = None

    async def live_snapshot(self):
        return [{"inverterId": "inv-1", "ts": "2026-06-24T10:00:00Z", "payload": {"pvPower": 2.0}}]

    async def sync_status(self):
        return {"counts": {"sent": 3, "pending": 1}, "last_sent_ts": "2026-06-24T10:00:00Z"}

    async def today_summary(self, day, tz_name=None):
        return [{"inverterId": "inv-1", "sample_count": 3, "peaks": {}, "energy": {}}]

    async def history_range(self, inverter_id, start, end, tz_name=None):
        self.history_args = (inverter_id, start, end)
        return [{"day": "2026-06-23", "sample_count": 5, "avgs": {}, "peaks": {}, "energy": {}}]

    async def history_range_live(self, inverter_id, start, end, tz_name=None):
        # The daily branch now routes through the live path (sealed prior + today live).
        self.history_args = (inverter_id, start, end)
        return [{"day": "2026-06-23", "sample_count": 5, "avgs": {}, "peaks": {}, "energy": {}}]

    async def hourly_range(self, inverter_id, day, tz_name=None):
        self.hourly_args = (inverter_id, day)
        return [
            {
                "hour": "2026-06-20T09:00:00Z",
                "sample_count": 10,
                "avgs": {},
                "peaks": {},
                "energy": {},
            },
            {
                "hour": "2026-06-20T10:00:00Z",
                "sample_count": 12,
                "avgs": {},
                "peaks": {},
                "energy": {},
            },
        ]

    async def hourly_range_live(self, inverter_id, day, tz_name=None):
        # The history view's hourly branch now computes buckets live from raw.
        self.hourly_args = (inverter_id, day)
        return [
            {
                "hour": "2026-06-20T09:00:00Z",
                "sample_count": 10,
                "avgs": {},
                "peaks": {},
                "energy": {},
            },
            {
                "hour": "2026-06-20T10:00:00Z",
                "sample_count": 12,
                "avgs": {},
                "peaks": {},
                "energy": {},
            },
        ]

    async def five_min_range_live(self, inverter_id, day, tz_name=None):
        self.five_min_args = (inverter_id, day)
        return [
            {
                "hour": "2026-06-20T09:00:00Z",
                "sample_count": 3,
                "avgs": {},
                "peaks": {},
                "energy": {},
            },
            {
                "hour": "2026-06-20T09:05:00Z",
                "sample_count": 4,
                "avgs": {},
                "peaks": {},
                "energy": {},
            },
        ]


class _FakeRequest:
    def __init__(self, app, query=None):
        self.app = {"hass": app}
        self.query = query if query is not None else {}
        # Simulate an authenticated HA session so _authorize passes.
        self._data: dict = {"ha_authenticated": True}
        self.headers: dict = {}  # No X-Island-Key header

    def get(self, key, default=None):  # noqa: D102
        return self._data.get(key, default)

    def __getitem__(self, key):  # noqa: D105
        return self._data[key]


@pytest.mark.asyncio
async def test_live_view_returns_snapshot(hass):
    view = SvitgridLiveView(_FakeStore())
    resp = await view.get(_FakeRequest(hass))
    # HomeAssistantView.json returns an aiohttp Response with a JSON body.
    assert resp.status == 200
    assert b"inv-1" in resp.body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "stage", "progress"),
    [
        ({}, "starting", "delivered"),
        ({"status": "active"}, "running", "confirmed"),
        ({"dispatchFailures": 1, "lastCommandError": {"reason": "offline"}}, "failed", "failed"),
    ],
)
async def test_live_quick_override_uses_the_island_scheduler_state(hass, state, stage, progress):
    from unittest.mock import AsyncMock, patch

    store = _FakeStore()
    store.cloud_ingest_enabled = False
    event = {
        "id": "charge",
        "inverterId": "inv-1",
        "source": "quick_override",
        "mode": "battery_charge",
        "schedule": {
            "recurrence": "none",
            "startDate": "2026-06-23",
            "startTime": "23:30",
            "endTime": "02:00",
        },
        "config": {"targetSoc": 83},
        "executionState": state,
        "signing": {"signature": "private"},
    }
    others = [
        {**event, "id": "regular", "source": "calendar"},
        {**event, "id": "disabled", "enabled": False},
        {**event, "id": "deleted", "executionState": {"pendingRemoval": "delete"}},
        {**event, "id": "ended", "schedule": {**event["schedule"], "endTime": "00:30"}},
        {**event, "id": "bad", "schedule": {"recurrence": "none"}},
    ]
    events = AsyncMock()
    events.async_list_events.return_value = [*others, event]
    hass.data.setdefault(DOMAIN, {})["event_store"] = events
    await hass.config.async_set_time_zone("Europe/Kyiv")
    with patch("custom_components.svitgrid.http_views.datetime") as clock:
        clock.now.return_value = datetime(2026, 6, 23, 22, tzinfo=UTC)
        response = await SvitgridLiveView(store).get(_FakeRequest(hass))
    body = json.loads(response.body)
    journey = body["journey"]
    [card] = journey["events"]
    assert card["id"] == "charge"
    assert card["inverterId"] == "inv-1"
    assert card["source"] == "quick_override"
    assert (card["stage"], card["progress"]) == (stage, progress)
    assert card["driving"] == {"metric": "soc", "direction": "up", "target": 83}
    assert b"private" not in response.body
    if stage == "failed":
        assert card["result"]["error"] == "offline"
    if stage == "starting":
        assert journey["pollHint"] == {"pollEverySec": 15, "reason": "starting"}


@pytest.mark.asyncio
async def test_live_does_not_depend_on_the_event_store(hass):
    from unittest.mock import AsyncMock

    events = AsyncMock()
    events.async_list_events.side_effect = OSError("busy")
    hass.data.setdefault(DOMAIN, {})["event_store"] = events
    store = _FakeStore()
    for cloud in (True, False):
        store.cloud_ingest_enabled = cloud
        response = await SvitgridLiveView(store).get(_FakeRequest(hass))
        assert json.loads(response.body) == {"inverters": await store.live_snapshot()}
    assert events.async_list_events.await_count == 1


@pytest.mark.asyncio
async def test_sync_status_view_returns_counts(hass):
    view = SvitgridSyncStatusView(_FakeStore())
    resp = await view.get(_FakeRequest(hass))
    assert resp.status == 200
    assert b"last_sent_ts" in resp.body


@pytest.mark.asyncio
async def test_history_view_passes_query_params(hass):
    store = _FakeStore()
    view = SvitgridHistoryView(store)
    request = _FakeRequest(
        hass,
        query={
            "inverter_id": "inv-9",
            "start": "2026-06-20",
            "end": "2026-06-22",
        },
    )
    resp = await view.get(request)
    assert resp.status == 200
    assert store.history_args == ("inv-9", "2026-06-20", "2026-06-22")
    assert b"2026-06-23" in resp.body


@pytest.mark.asyncio
async def test_history_view_defaults_to_today_when_params_missing(hass):
    store = _FakeStore()
    view = SvitgridHistoryView(store)
    request = _FakeRequest(hass, query={})
    resp = await view.get(request)
    assert resp.status == 200
    # The daily branch reads readings_daily, which is keyed by the HOUSEHOLD's
    # local day -- so an omitted start/end defaults to the household's today,
    # not UTC's. Asserting bare _today() here only passed while the fixture tz
    # (US/Pacific) and UTC happened to share a date; it broke the first time
    # the run straddled a local/UTC date boundary.
    today = _today(hass.config.time_zone)
    assert store.history_args[1] == store.history_args[2]
    assert store.history_args[1] == today


@pytest.mark.asyncio
async def test_health_view_returns_lifecycle(hass):
    class _S:
        async def get_lifecycle(self):
            return {"state": "deprovisioned", "reason": "revoked", "since": "2026-06-25T10:00:00Z"}

    view = SvitgridHealthView(_S())
    resp = await view.get(_FakeRequest(hass))
    assert resp.status == 200
    assert b"deprovisioned" in resp.body


@pytest.mark.asyncio
async def test_history_view_hourly_granularity_returns_hours(hass):
    store = _FakeStore()
    view = SvitgridHistoryView(store)
    request = _FakeRequest(
        hass,
        query={
            "inverter_id": "inv-9",
            "granularity": "hourly",
            "day": "2026-06-20",
        },
    )
    resp = await view.get(request)
    assert resp.status == 200
    assert store.hourly_args == ("inv-9", "2026-06-20")
    assert b"hours" in resp.body
    assert b"2026-06-20T09:00:00Z" in resp.body
    # Must NOT have called history_range
    assert store.history_args is None


@pytest.mark.asyncio
async def test_history_view_hourly_defaults_day_to_today(hass):
    store = _FakeStore()
    view = SvitgridHistoryView(store)
    request = _FakeRequest(hass, query={"granularity": "hourly", "inverter_id": "inv-1"})
    resp = await view.get(request)
    assert resp.status == 200
    today = _today()
    assert store.hourly_args == ("inv-1", today)
    assert b"hours" in resp.body


@pytest.mark.asyncio
async def test_history_view_5min_granularity_returns_fine_buckets(hass):
    store = _FakeStore()
    view = SvitgridHistoryView(store)
    request = _FakeRequest(
        hass,
        query={
            "inverter_id": "inv-9",
            "granularity": "5min",
            "day": "2026-06-20",
        },
    )
    resp = await view.get(request)
    assert resp.status == 200
    assert store.five_min_args == ("inv-9", "2026-06-20")
    # Same {hours: [...]} wire shape as the hourly path (mobile reuses it).
    assert b"hours" in resp.body
    assert b"2026-06-20T09:05:00Z" in resp.body
    # Did NOT fall through to the hourly or daily branch.
    assert store.hourly_args is None
    assert store.history_args is None


@pytest.mark.asyncio
async def test_history_view_daily_path_unchanged_with_granularity_absent(hass):
    """Plain ?start=&end= (no granularity) still returns {days: ...} unchanged."""
    store = _FakeStore()
    view = SvitgridHistoryView(store)
    request = _FakeRequest(
        hass,
        query={
            "inverter_id": "inv-9",
            "start": "2026-06-20",
            "end": "2026-06-22",
        },
    )
    resp = await view.get(request)
    assert resp.status == 200
    assert store.history_args == ("inv-9", "2026-06-20", "2026-06-22")
    assert b"days" in resp.body
    # hourly_range must not have been called
    assert store.hourly_args is None


class _RecordingExecutor:
    """Records the `signing` keyword each dispatch receives."""

    def __init__(self, relays_signature: bool):
        self.relays_signature = relays_signature
        self.calls: list[tuple[str, dict, dict | None]] = []

    async def dispatch(self, command_name, payload, *, signing=None):
        self.calls.append((command_name, payload, signing))
        return {"applied": True}


@pytest.mark.asyncio
async def test_commands_view_passes_signing_to_executor(hass):
    from custom_components.svitgrid.http_views import SvitgridCommandsView
    from custom_components.svitgrid.signing import generate_keypair
    from tests.test_commands_endpoint import (
        INVERTER_ID,
        ISLAND_KEY,
        _install_executor,
        _install_keystore,
        _make_signed_body,
    )
    from tests.test_commands_endpoint import _FakeRequest as _CommandRequest

    private_key, public_key_hex = generate_keypair()
    _install_keystore(hass, trusted_public_keys_hex={"key-1": public_key_hex})
    executor = _RecordingExecutor(relays_signature=True)
    _install_executor(hass, INVERTER_ID, executor)
    payload = {"inverterId": INVERTER_ID, "workMode": 1}
    body = _make_signed_body(private_key, "key-1", "set_work_mode", payload)

    resp = await SvitgridCommandsView().post(
        _CommandRequest(hass, island_key_header=ISLAND_KEY, body=body)
    )

    assert resp.status == 200
    assert executor.calls == [
        (
            "set_work_mode",
            payload,
            {
                "signedEventData": body["signedEventData"],
                "signature": body["signature"],
                "signingKeyId": "key-1",
            },
        )
    ]


class _LegacyExecutor:
    """A dispatch without the `signing` keyword, as at v0.25.0."""

    def __init__(self):
        self.calls: list[tuple] = []

    async def dispatch(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"applied": True}


@pytest.mark.asyncio
async def test_an_executor_that_does_not_relay_the_signature_is_called_without_signing(hass):
    from custom_components.svitgrid.http_views import SvitgridCommandsView
    from custom_components.svitgrid.signing import generate_keypair
    from tests.test_commands_endpoint import (
        INVERTER_ID,
        ISLAND_KEY,
        _install_executor,
        _install_keystore,
        _make_signed_body,
    )
    from tests.test_commands_endpoint import _FakeRequest as _CommandRequest

    private_key, public_key_hex = generate_keypair()
    _install_keystore(hass, trusted_public_keys_hex={"key-1": public_key_hex})
    executor = _LegacyExecutor()
    _install_executor(hass, INVERTER_ID, executor)
    payload = {"inverterId": INVERTER_ID, "workMode": 1}
    body = _make_signed_body(private_key, "key-1", "set_work_mode", payload)

    resp = await SvitgridCommandsView().post(
        _CommandRequest(hass, island_key_header=ISLAND_KEY, body=body)
    )

    assert resp.status == 200
    assert executor.calls == [(("set_work_mode", payload), {})]


@pytest.mark.asyncio
@pytest.mark.parametrize("granularity", ["hourly", "5min", None])
@pytest.mark.parametrize(
    ("model_id", "gaps"), [("anern_spi", True), ("anern_evo_6200", None), (None, None)]
)
async def test_history_says_when_the_charts_must_leave_gaps(hass, granularity, model_id, gaps):
    """An Anern SPI measures no grid power and no load (svitgrid D-3743). The
    answer says it, because the panel may have no live reading to tell it by."""
    inverter = {"inverter_id": "inv-9", "harvest_config": {"model_id": model_id}}
    hass.data[DOMAIN] = {"entry": {"entry_data": {"inverters": [inverter]}}}
    query = {"inverter_id": "inv-9"} | ({"granularity": granularity} if granularity else {})
    resp = await SvitgridHistoryView(_FakeStore()).get(_FakeRequest(hass, query=query))
    assert json.loads(resp.body).get("gaps") is gaps
