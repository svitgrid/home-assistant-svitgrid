"""Tuya Wi-Fi sockets over the LAN for the app on an island (svitgrid D-4127).

Home Assistant serves the sockets it controls; the app reads them and
switches them with the same signed `set_state` it sends the cloud
(`smart_device_signing.dart`, `buildSmartDeviceSignedEventData`). The paths,
fields, status codes and error codes are the contract the app is built
against (tuya-island-contract.md, 2026-12-22). The keys are fakes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.keystore import SvitgridKeystore
from custom_components.svitgrid.signing import compute_key_id, generate_keypair, sign_payload
from custom_components.svitgrid.tuya_lan import (
    TuyaDeviceCommandView,
    TuyaDeviceReadingsView,
    TuyaDevicesView,
    TuyaDeviceView,
)
from tests.tuya.test_host import ENTRY, FAKE_KEY, TUYA_ID, FakeLink, FakeNet, MemStore, make

ISLAND_KEY = "p" * 43
NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


class _Req:
    def __init__(self, hass, body=None, *, island_key: str | None = ISLAND_KEY, query=None):
        self.app = {"hass": hass}
        self.headers = {"X-Island-Key": island_key} if island_key else {}
        self.query = query or {}
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _body(resp) -> dict:
    return json.loads(resp.body)


class _Admin:
    def __init__(self) -> None:
        self.priv, self.pub = generate_keypair()
        self.key_id = compute_key_id(self.pub)

    def set_state(self, sid: str, on: bool, *, event=None, payload_on=None, command_id="c-1"):
        """The body the app posts: the cloud path's signed event."""
        signed = event or {
            "command": "set_state",
            "smartDeviceId": sid,
            "on": on,
            "validUntil": (NOW + timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
        }
        body = {
            "command": "set_state",
            "payload": {"on": on if payload_on is None else payload_on},
            "signingKeyId": self.key_id,
            "signedEventData": signed,
            "signature": sign_payload(signed, self.priv),
        }
        if command_id is not None:
            body["commandId"] = command_id
        return body


@pytest.fixture(autouse=True)
def _pinned_clock():
    with patch("custom_components.svitgrid.island_lan._now_ms", return_value=NOW_MS):
        yield


async def _setup(hass, *, served=True, admin: _Admin | None = None, edge_device_id="ha-ed-1"):
    ks = SvitgridKeystore(hass)
    await ks.save(
        api_key="k",
        public_key_hex="04" + "b" * 128,
        private_key_pem="pem",
        signing_key_id="ha-1",
        trusted_key_ids=[admin.key_id] if admin else [],
        trusted_public_keys_hex={admin.key_id: admin.pub} if admin else {},
    )
    await ks.async_add_island_key("phone-1", ISLAND_KEY, label="Pixel 8")
    hass.data.setdefault(DOMAIN, {})["keystore"] = ks
    net = FakeNet()
    link = FakeLink({"1": True, "18": 520, "19": 1250, "20": 2301})
    net.by_ip["192.168.1.47"] = lambda _k: link
    host, posted, _, clock, _ = make(net, history_store=MemStore(), tz="Europe/Kyiv")
    clock["t"] = NOW
    if served:
        await host.apply_config([{**ENTRY, "name": "Бойлер"}])
        await host.tick()
    hass.data[DOMAIN]["e-1"] = {
        "tuya_host": host,
        "entry_data": {"edge_device_id": edge_device_id, "household_id": "hh-1"},
    }
    return host, link, clock


# ── reads ────────────────────────────────────────────────────────────────────


async def test_lists_the_sockets_in_the_clouds_smart_device_shape(hass: HomeAssistant):
    await _setup(hass)
    resp = await TuyaDevicesView().get(_Req(hass))
    assert resp.status == 200
    assert _body(resp) == {
        "devices": [
            {
                "id": "sd1",
                "householdId": "hh-1",
                "name": "Бойлер",
                "type": "switch",
                "protocol": "tuya_wifi",
                "tuyaDeviceId": TUYA_ID,
                "ip": "192.168.1.47",
                "tuyaProtocolVersion": "3.5",
                "reachable": True,
                "status": "online",
                "lastSeen": "2026-12-22T12:00:00.000Z",
                "state": {
                    "on": True,
                    "power": 125.0,
                    "voltage": 230.1,
                    "current": 0.52,
                    "powerAt": "2026-12-22T12:00:00.000Z",
                    "todayEnergyKwh": 0.0,
                },
                "controller": {"kind": "home_assistant", "deviceId": "ha-ed-1"},
            }
        ]
    }
    assert FAKE_KEY not in resp.text


async def test_a_power_clamp_is_a_meter_with_its_values(hass: HomeAssistant):
    host, link, _ = await _setup(hass, served=False)
    link.dps = {"101": 2310, "103": -400, "131": 5}
    await host.apply_config([{**ENTRY, "kind": "meter", "name": "Щиток"}])
    await host.tick()
    (body,) = _body(await TuyaDevicesView().get(_Req(hass)))["devices"]
    assert body["type"] == "meter"
    assert body["capabilities"] == 2
    assert "on" not in body["state"]
    meter = body["state"]["meter"]
    assert meter["powerW"] == -400
    assert meter["phases"] == {"a": {"powerW": -400, "voltageV": 231.0}}
    assert meter["at"] == "2026-12-22T12:00:00.000Z"
    assert "exportedTodayWh" not in meter


async def test_one_socket_and_an_unknown_one(hass: HomeAssistant):
    await _setup(hass)
    resp = await TuyaDeviceView().get(_Req(hass), "sd1")
    assert resp.status == 200
    assert _body(resp)["id"] == "sd1"
    assert FAKE_KEY not in resp.text

    resp = await TuyaDeviceView().get(_Req(hass), "nope")
    assert resp.status == 404
    assert _body(resp) == {"error": "not_found"}


async def test_an_unreachable_socket_is_offline_and_leaves_out_what_is_unknown(
    hass: HomeAssistant,
):
    host, link, clock = await _setup(hass, served=False, edge_device_id=None)
    await host.apply_config([ENTRY])
    resp = await TuyaDeviceView().get(_Req(hass), "sd1")
    body = _body(resp)
    assert body["status"] == "offline"
    assert "name" not in body and "reachable" not in body and "lastSeen" not in body
    assert body["state"] == {}
    assert body["controller"] == {"kind": "home_assistant", "deviceId": None}


async def test_without_a_tuya_host_the_list_is_empty(hass: HomeAssistant):
    await _setup(hass)
    hass.data[DOMAIN]["e-1"]["tuya_host"] = None
    resp = await TuyaDevicesView().get(_Req(hass))
    assert resp.status == 200
    assert _body(resp) == {"devices": []}
    assert (await TuyaDeviceView().get(_Req(hass), "sd1")).status == 404


async def test_every_route_needs_the_island_key(hass: HomeAssistant):
    admin = _Admin()
    await _setup(hass, admin=admin)
    for key in (None, "x" * 43):
        assert (await TuyaDevicesView().get(_Req(hass, island_key=key))).status == 401
        assert (await TuyaDeviceView().get(_Req(hass, island_key=key), "sd1")).status == 401
        resp = await TuyaDeviceReadingsView().get(_Req(hass, island_key=key), "sd1")
        assert resp.status == 401
        resp = await TuyaDeviceCommandView().post(
            _Req(hass, admin.set_state("sd1", True), island_key=key), "sd1"
        )
        assert resp.status == 401
        assert _body(resp) == {"error": "unauthorized"}


async def test_readings_serve_the_five_minute_points_of_the_window(hass: HomeAssistant):
    host, link, clock = await _setup(hass)
    clock["t"] = NOW + timedelta(minutes=5)
    link.dps = {"1": True, "18": 1000, "19": 2000, "20": 2300}
    await host.tick()

    resp = await TuyaDeviceReadingsView().get(
        _Req(hass, query={"from": "2026-12-22T11:00:00Z", "to": "2026-12-22T13:00:00.000Z"}),
        "sd1",
    )
    assert resp.status == 200
    assert _body(resp) == {
        "from": "2026-12-22T11:00:00.000Z",
        "to": "2026-12-22T13:00:00.000Z",
        "hours": 2,
        "bucketMinutes": 5,
        "points": [
            {"at": "2026-12-22T12:00:00.000Z", "power": 125.0, "voltage": 230.1, "current": 0.52},
            {"at": "2026-12-22T12:05:00.000Z", "power": 200.0, "voltage": 230.0, "current": 1.0},
        ],
    }


async def test_readings_default_to_the_last_24_hours_and_clamp_to_7_days(hass: HomeAssistant):
    await _setup(hass)
    with patch("custom_components.svitgrid.tuya_lan._utcnow", return_value=NOW):
        resp = await TuyaDeviceReadingsView().get(_Req(hass), "sd1")
        body = _body(resp)
        assert (body["from"], body["to"]) == (
            "2026-12-21T12:00:00.000Z",
            "2026-12-22T12:00:00.000Z",
        )
        resp = await TuyaDeviceReadingsView().get(
            _Req(hass, query={"from": "2026-11-01T00:00:00Z", "to": "2026-12-22T12:00:00Z"}),
            "sd1",
        )
        assert _body(resp)["from"] == "2026-12-15T12:00:00.000Z"


async def test_readings_refuse_a_bad_window_and_an_unknown_socket(hass: HomeAssistant):
    await _setup(hass)
    for query in (
        {"from": "yesterday"},
        {"to": "2026-13-01"},
        {"from": "2026-12-22T12:00:00Z", "to": "2026-12-22T11:00:00Z"},
    ):
        resp = await TuyaDeviceReadingsView().get(_Req(hass, query=query), "sd1")
        assert resp.status == 400, query
        assert _body(resp)["error"] == "bad_request"
    resp = await TuyaDeviceReadingsView().get(_Req(hass), "nope")
    assert resp.status == 404
    assert _body(resp) == {"error": "not_found"}


# ── the signed switch ────────────────────────────────────────────────────────


async def test_a_signed_set_state_switches_the_socket(hass: HomeAssistant):
    admin = _Admin()
    _, link, _ = await _setup(hass, admin=admin)
    resp = await TuyaDeviceCommandView().post(_Req(hass, admin.set_state("sd1", False)), "sd1")
    assert resp.status == 200, _body(resp)
    assert _body(resp) == {"on": False}
    assert link.switches == [False]


async def test_the_island_shaped_event_is_taken_too(hass: HomeAssistant):
    """`buildIslandSmartDeviceSignedEventData` carries `payload: {on}`."""
    admin = _Admin()
    _, link, _ = await _setup(hass, admin=admin)
    event = {
        "command": "set_state",
        "payload": {"on": True},
        "smartDeviceId": "sd1",
        "validUntil": "2026-12-22T12:02:00.000Z",
    }
    resp = await TuyaDeviceCommandView().post(
        _Req(hass, admin.set_state("sd1", True, event=event)), "sd1"
    )
    assert resp.status == 200, _body(resp)
    assert link.switches == [True]


async def test_a_signature_by_an_untrusted_key_is_refused(hass: HomeAssistant):
    admin, stranger = _Admin(), _Admin()
    _, link, _ = await _setup(hass, admin=admin)
    resp = await TuyaDeviceCommandView().post(_Req(hass, stranger.set_state("sd1", True)), "sd1")
    assert resp.status == 403
    assert _body(resp) == {"error": "signature_invalid"}
    body = admin.set_state("sd1", True)
    body["signature"] = stranger.set_state("sd1", True)["signature"]
    resp = await TuyaDeviceCommandView().post(_Req(hass, body), "sd1")
    assert resp.status == 403
    assert link.switches == []


async def test_the_signed_event_is_bound_to_the_route_and_the_payload(hass: HomeAssistant):
    admin = _Admin()
    host, link, _ = await _setup(hass, admin=admin)
    await host.apply_config([ENTRY, {**ENTRY, "id": "sd2", "tuyaDeviceId": "bf2"}])

    # Signed for sd1, posted to sd2.
    resp = await TuyaDeviceCommandView().post(_Req(hass, admin.set_state("sd1", True)), "sd2")
    assert resp.status == 403
    assert _body(resp) == {"error": "command_mismatch"}
    # Signed "on", posted "off".
    resp = await TuyaDeviceCommandView().post(
        _Req(hass, admin.set_state("sd1", True, payload_on=False)), "sd1"
    )
    assert resp.status == 403
    assert _body(resp) == {"error": "command_mismatch"}
    # Another command signed.
    event = {
        "command": "set_inverter_setting",
        "smartDeviceId": "sd1",
        "on": True,
        "validUntil": "2026-12-22T12:02:00.000Z",
    }
    resp = await TuyaDeviceCommandView().post(
        _Req(hass, admin.set_state("sd1", True, event=event)), "sd1"
    )
    assert resp.status == 403
    assert link.switches == []


async def test_an_expired_or_undated_event_is_refused(hass: HomeAssistant):
    admin = _Admin()
    _, link, _ = await _setup(hass, admin=admin)
    base = {"command": "set_state", "smartDeviceId": "sd1", "on": True}
    for valid_until, status, error in (
        ("2026-12-22T11:59:59.000Z", 403, "expired"),
        (None, 400, "bad_request"),
        ("soon", 400, "bad_request"),
        ("2026-12-22T13:00:00.000Z", 400, "bad_request"),
    ):
        event = dict(base)
        if valid_until is not None:
            event["validUntil"] = valid_until
        resp = await TuyaDeviceCommandView().post(
            _Req(hass, admin.set_state("sd1", True, event=event)), "sd1"
        )
        assert resp.status == status, valid_until
        assert _body(resp)["error"] == error
    assert link.switches == []


async def test_a_replay_is_refused_and_a_retry_of_the_same_command_is_answered(
    hass: HomeAssistant,
):
    admin = _Admin()
    _, link, _ = await _setup(hass, admin=admin)
    view = TuyaDeviceCommandView()
    body = admin.set_state("sd1", True, command_id="c-1")
    assert (await view.post(_Req(hass, body), "sd1")).status == 200

    # The app's retry of the same command: answered, not run again.
    resp = await view.post(_Req(hass, body), "sd1")
    assert resp.status == 200
    assert _body(resp)["on"] is True
    # The same signature under another command id is a replay.
    resp = await view.post(_Req(hass, {**body, "commandId": "c-2"}), "sd1")
    assert resp.status == 403
    assert _body(resp) == {"error": "replayed"}
    resp = await view.post(_Req(hass, {k: v for k, v in body.items() if k != "commandId"}), "sd1")
    assert resp.status == 403
    assert link.switches == [True]


async def test_a_signed_nonce_and_ts_are_checked_when_present(hass: HomeAssistant):
    admin = _Admin()
    _, link, _ = await _setup(hass, admin=admin)
    view = TuyaDeviceCommandView()
    event = {
        "command": "set_state",
        "smartDeviceId": "sd1",
        "on": True,
        "validUntil": "2026-12-22T12:02:00.000Z",
        "nonce": "n-1",
        "ts": NOW_MS - 10 * 60 * 1000,
    }
    resp = await view.post(_Req(hass, admin.set_state("sd1", True, event=event)), "sd1")
    assert resp.status == 403
    assert _body(resp) == {"error": "stale_request"}
    event = {**event, "ts": NOW_MS}
    ok = await view.post(
        _Req(hass, admin.set_state("sd1", True, event=event, command_id="a")), "sd1"
    )
    assert ok.status == 200
    again = {**event, "validUntil": "2026-12-22T12:01:59.000Z"}
    resp = await view.post(
        _Req(hass, admin.set_state("sd1", True, event=again, command_id="b")), "sd1"
    )
    assert resp.status == 403
    assert _body(resp) == {"error": "replayed"}
    assert link.switches == [True]


async def test_a_malformed_body_is_a_bad_request(hass: HomeAssistant):
    admin = _Admin()
    await _setup(hass, admin=admin)
    good = admin.set_state("sd1", True)
    for body in (
        ValueError("not json"),
        [],
        {**good, "command": "identify"},
        {**good, "payload": {"on": "yes"}},
        {**good, "payload": None},
        {k: v for k, v in good.items() if k != "signature"},
        {**good, "signedEventData": "x"},
    ):
        resp = await TuyaDeviceCommandView().post(_Req(hass, body), "sd1")
        assert resp.status == 400, body
        assert _body(resp)["error"] == "bad_request"


@pytest.mark.parametrize(
    ("reason", "status"),
    [("socket_not_found", 503), ("key_refused", 502), ("socket_timeout", 504)],
)
async def test_a_socket_failure_answers_the_acks_reason(hass: HomeAssistant, reason, status):
    from custom_components.svitgrid.tuya.host import TuyaCommandFailure

    admin = _Admin()
    host, _, _ = await _setup(hass, admin=admin)
    host.execute_set_state = MagicMock(side_effect=TuyaCommandFailure(reason))
    resp = await TuyaDeviceCommandView().post(_Req(hass, admin.set_state("sd1", True)), "sd1")
    assert resp.status == status
    assert _body(resp) == {"error": reason}


async def test_a_socket_this_host_does_not_serve_is_unknown(hass: HomeAssistant):
    admin = _Admin()
    await _setup(hass, admin=admin)
    resp = await TuyaDeviceCommandView().post(_Req(hass, admin.set_state("sd9", True)), "sd9")
    assert resp.status == 404
    assert _body(resp) == {"error": "unknown_socket"}
    hass.data[DOMAIN]["e-1"]["tuya_host"] = None
    resp = await TuyaDeviceCommandView().post(
        _Req(hass, admin.set_state("sd1", True, command_id="c-9")), "sd1"
    )
    assert resp.status == 404
    assert _body(resp) == {"error": "unknown_socket"}


async def test_a_failed_switch_can_be_retried_with_the_same_signature(hass: HomeAssistant):
    from custom_components.svitgrid.tuya.host import TuyaCommandFailure

    admin = _Admin()
    host, _, _ = await _setup(hass, admin=admin)
    real = host.execute_set_state
    host.execute_set_state = MagicMock(side_effect=TuyaCommandFailure("socket_timeout"))
    body = admin.set_state("sd1", True)
    view = TuyaDeviceCommandView()
    assert (await view.post(_Req(hass, body), "sd1")).status == 504
    host.execute_set_state = real
    assert (await view.post(_Req(hass, body), "sd1")).status == 200


async def test_the_tuya_views_are_registered(hass: HomeAssistant):
    from custom_components.svitgrid.http_views import register_views

    hass.http = MagicMock()
    register_views(hass, store=MagicMock())
    urls = {call.args[0].url for call in hass.http.register_view.call_args_list}
    assert {
        "/api/svitgrid/tuya/devices",
        "/api/svitgrid/tuya/devices/{device_id}",
        "/api/svitgrid/tuya/devices/{device_id}/readings",
        "/api/svitgrid/tuya/devices/{device_id}/command",
    } <= urls
