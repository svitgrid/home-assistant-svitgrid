"""Unit tests for the aiohttp wrapper. Uses aiohttp's built-in ClientSession
mocking via aioresponses pattern — here we directly mock the session."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# The real manifest version, so version bumps don't break these tests
# (0.17.1 shipped with two hardcoded "0.17.0" assertions — never again).
_REPO_ROOT = Path(__file__).parent.parent
_MANIFEST_PATH = _REPO_ROOT / "custom_components" / "svitgrid" / "manifest.json"
_MANIFEST_VERSION = json.loads(_MANIFEST_PATH.read_text())["version"]

from custom_components.svitgrid.api_client import (
    AddInverterRefused,
    BootstrapFailed,
    BootstrapWindowExpired,
    CommandAckFailed,
    DeviceEvicted,
    DeviceNotFound,
    DeviceStopped,
    IslandLogsRefused,
    PublicKeyMismatch,
    RateLimited,
    ReadingRejected,
    SettingsSyncRejected,
    SvitgridApiClient,
    SvitgridApiError,
)


def _mock_session_with_response(status: int, json_body: dict):
    """Build a mocked aiohttp session that returns the given status + JSON
    for the next POST/GET call."""
    session = MagicMock()
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_body)
    resp.__aenter__.return_value = resp
    resp.__aexit__.return_value = None
    session.post = MagicMock(return_value=resp)
    session.get = MagicMock(return_value=resp)
    return session, resp


@pytest.mark.asyncio
class TestBootstrap:
    async def test_happy_path_returns_parsed_response(self):
        session, _ = _mock_session_with_response(
            200,
            {
                "apiKey": "a" * 64,
                "cloudEndpoint": "https://api.example",
                "inverters": [{"inverterId": "inv-1"}],
                "pollingInterval": 5,
                "reportingInterval": 60,
                "trustedKeyIds": ["key-a"],
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")

        resp = await client.bootstrap(
            device_id="dev-1",
            public_key_hex="04" + "aa" * 64,
            signing_key_id="key-a",
        )

        assert resp["apiKey"] == "a" * 64
        assert resp["trustedKeyIds"] == ["key-a"]
        assert resp["inverters"][0]["inverterId"] == "inv-1"

    async def test_404_maps_to_device_not_found(self):
        session, _ = _mock_session_with_response(404, {"error": "Device not found"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(DeviceNotFound):
            await client.bootstrap(
                device_id="dev-missing", public_key_hex="04" + "aa" * 64, signing_key_id="k"
            )

    async def test_409_maps_to_public_key_mismatch(self):
        session, _ = _mock_session_with_response(409, {"error": "..."})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(PublicKeyMismatch):
            await client.bootstrap(
                device_id="dev-1", public_key_hex="04" + "bb" * 64, signing_key_id="k"
            )

    async def test_410_maps_to_bootstrap_window_expired(self):
        session, _ = _mock_session_with_response(410, {"error": "..."})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(BootstrapWindowExpired):
            await client.bootstrap(
                device_id="dev-1", public_key_hex="04" + "aa" * 64, signing_key_id="k"
            )

    async def test_429_maps_to_rate_limited(self):
        session, _ = _mock_session_with_response(429, {"error": "..."})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(RateLimited):
            await client.bootstrap(
                device_id="dev-1", public_key_hex="04" + "aa" * 64, signing_key_id="k"
            )

    async def test_500_maps_to_generic_bootstrap_failed(self):
        session, _ = _mock_session_with_response(500, {"error": "oops"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(BootstrapFailed):
            await client.bootstrap(
                device_id="dev-1", public_key_hex="04" + "aa" * 64, signing_key_id="k"
            )


@pytest.mark.asyncio
class TestReadingsPush:
    async def test_posts_reading_with_api_key_header(self):
        session, resp = _mock_session_with_response(200, {"ok": True})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.push_reading(
            api_key="secret-key",
            reading={
                "inverterId": "inv-1",
                "timestamp": "2026-04-19T12:00:00Z",
                "batterySoc": 80,
                "batteryPower": -1000,
                "pvPower": 2500,
                "gridPower": -500,
                "loadPower": 3000,
                "source": "edge",
            },
        )
        call_args = session.post.call_args
        assert call_args.args[0].endswith("/api/v1/ingest/reading")
        assert call_args.kwargs["headers"]["x-api-key"] == "secret-key"
        body = call_args.kwargs["json"]
        assert body["inverterId"] == "inv-1"
        assert body["source"] == "edge"

    async def test_4xx_raises_reading_rejected_with_status(self):
        """A 400 (e.g. validation error — missing required sensors) is a hard
        client error: raise ReadingRejected so the caller backs off instead of
        re-POSTing the same bad payload every cadence tick."""
        session, _ = _mock_session_with_response(400, {"error": "Validation error", "details": []})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(ReadingRejected) as exc_info:
            await client.push_reading(api_key="k", reading={"inverterId": "i"})
        assert exc_info.value.status == 400

    async def test_5xx_returns_none_for_normal_cadence_retry(self):
        """A 5xx is transient — return None (caller retries at normal cadence),
        NOT ReadingRejected (which would park the publisher at its ceiling)."""
        session, _ = _mock_session_with_response(503, {"error": "unavailable"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        result = await client.push_reading(api_key="k", reading={"inverterId": "i"})
        assert result is None


@pytest.mark.asyncio
class TestPollCommands:
    async def test_returns_commands_list(self):
        session, _ = _mock_session_with_response(
            200,
            {
                "commands": [
                    {
                        "commandId": "c1",
                        "command": "set_battery_charge",
                        "signature": "sig",
                        "signingKeyId": "k",
                    }
                ],
                "serverTime": "2026-04-19T12:00:00Z",
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        resp = await client.poll_commands(api_key="secret")
        assert len(resp["commands"]) == 1
        assert resp["commands"][0]["commandId"] == "c1"

    async def test_empty_list_ok(self):
        session, _ = _mock_session_with_response(200, {"commands": [], "serverTime": "t"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        resp = await client.poll_commands(api_key="secret")
        assert resp["commands"] == []

    async def test_aliases_server_id_field_to_commandId(self):
        # Server response uses `id` as the doc ID (per
        # services/api/src/routes/v3/executor-commands.ts:284). Downstream
        # command_poller.process_command expects `commandId`. The client
        # normalizes the wire format at the boundary.
        session, _ = _mock_session_with_response(
            200,
            {
                "commands": [
                    {"id": "cmd-abc", "command": "set_battery_charge"},
                ],
                "serverTime": "t",
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        resp = await client.poll_commands(api_key="secret")
        assert resp["commands"][0]["commandId"] == "cmd-abc"
        # Original `id` still preserved for anyone who needs the raw wire form.
        assert resp["commands"][0]["id"] == "cmd-abc"

    @pytest.mark.asyncio
    async def test_410_raises_device_evicted(self):
        session, _ = _mock_session_with_response(410, {"error": "Device key revoked"})
        client = SvitgridApiClient(session, "https://api.example")
        with pytest.raises(DeviceEvicted):
            await client.poll_commands(api_key="revoked-key")

    @pytest.mark.asyncio
    async def test_401_returns_empty_not_evicted(self):
        session, _ = _mock_session_with_response(401, {"error": "Invalid API key"})
        client = SvitgridApiClient(session, "https://api.example")
        resp = await client.poll_commands(api_key="maybe-stale")
        assert resp == {"commands": [], "serverTime": None}

    @pytest.mark.asyncio
    async def test_500_returns_empty_not_evicted(self):
        session, _ = _mock_session_with_response(500, {"error": "oops"})
        client = SvitgridApiClient(session, "https://api.example")
        resp = await client.poll_commands(api_key="k")
        assert resp == {"commands": [], "serverTime": None}


@pytest.mark.asyncio
class TestAckCommand:
    async def test_posts_signed_ack_body(self):
        session, _ = _mock_session_with_response(200, {"ok": True})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.ack_command(
            api_key="secret",
            command_id="c1",
            body={
                "success": False,
                "rejected": True,
                "reason": "unsupported",
                "executorTime": "2026-04-19T12:00:00Z",
                "executorVersion": "0.1.0",
                "signature": "sigbase64",
                "signingKeyId": "our-key",
            },
        )
        call_args = session.post.call_args
        assert call_args.args[0].endswith("/api/v3/executors/commands/c1/ack")
        assert call_args.kwargs["headers"]["x-api-key"] == "secret"
        assert call_args.kwargs["json"]["signature"] == "sigbase64"

    async def test_401_raises_command_ack_failed(self):
        session, _ = _mock_session_with_response(401, {"error": "invalid signature"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(CommandAckFailed):
            await client.ack_command(
                api_key="secret",
                command_id="c1",
                body={"success": False, "signature": "bad", "signingKeyId": "k"},
            )


# ── Phase 2 T10c: MQTT command-wake token mint ────────────────────────


@pytest.mark.asyncio
class TestGetMqttToken:
    async def test_returns_parsed_response(self):
        session, _ = _mock_session_with_response(
            200,
            {
                "token": "eyJhbGc...jwt",
                "expiresAt": "2026-05-23T12:00:00Z",
                "broker": {
                    "host": "mqtt.svitgrid.app",
                    "port": 8883,
                    "topic": "devices/abc123/wake",
                },
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        result = await client.get_mqtt_token(api_key="secret-key")
        assert result["token"].startswith("eyJ")
        assert result["broker"]["topic"] == "devices/abc123/wake"
        assert result["broker"]["port"] == 8883

    async def test_includes_api_key_header(self):
        session, _ = _mock_session_with_response(
            200,
            {
                "token": "t",
                "expiresAt": "x",
                "broker": {"host": "h", "port": 8883, "topic": "devices/x/wake"},
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.get_mqtt_token(api_key="secret-key")
        call_args = session.post.call_args
        assert call_args.kwargs["headers"]["x-api-key"] == "secret-key"
        assert "/api/v3/edge-devices/" in call_args.args[0]
        assert call_args.args[0].endswith("/mqtt-token")

    async def test_names_the_version(self):
        """svitgrid P-159: the server still has the old version after an update."""
        session, _ = _mock_session_with_response(200, {"token": "t"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.get_mqtt_token(api_key="k")
        assert session.post.call_args.kwargs["json"] == {"version": _MANIFEST_VERSION}

    @pytest.mark.parametrize(
        ("base", "hops", "last", "kept"),
        [
            ("https://api.example", [], "https://api.example/x", True),
            ("http://api.example", [], "http://api.example/x", False),
            ("https://api.example", ["http://api.example/x"], "https://api.example/x", False),
            ("https://api.example", ["https://api.example/x"], "http://api.example/x", False),
        ],
    )
    async def test_direct_command_keys_come_only_over_https(self, base, hops, last, kept):
        session, resp = _mock_session_with_response(200, {"token": "t", "directCommands": {}})
        resp.url = last
        resp.history = tuple(MagicMock(url=hop) for hop in hops)
        data = await SvitgridApiClient(session, api_base=base).get_mqtt_token(api_key="k")
        assert data["token"] == "t"
        assert ("directCommands" in data) is kept

    async def test_a_refused_ack_carries_its_status(self):
        session, _ = _mock_session_with_response(503, {"error": "x"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(CommandAckFailed) as err:
            await client.ack_command(api_key="k", command_id="c", body={})
        assert err.value.status == 503

    async def test_503_when_broker_unconfigured_raises(self):
        from custom_components.svitgrid.api_client import SvitgridApiError

        session, _ = _mock_session_with_response(503, {"error": "mqtt_broker_not_configured"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError):
            await client.get_mqtt_token(api_key="secret-key")

    async def test_401_raises(self):
        from custom_components.svitgrid.api_client import SvitgridApiError

        session, _ = _mock_session_with_response(401, {"error": "Unauthorized"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError):
            await client.get_mqtt_token(api_key="bad-key")


# ── Graceful stop signal: stopped:true in response body ───────────────────


@pytest.mark.asyncio
class TestDeviceStopped:
    async def test_get_trusted_keys_returns_the_approved_set(self):
        keys = [{"keyId": "phone-1", "publicKeyHex": "04" + "aa" * 64}]
        session, _ = _mock_session_with_response(200, {"trustedKeys": keys})
        client = SvitgridApiClient(session, api_base="https://api.example")
        assert await client.get_trusted_keys(api_key="secret") == keys

    async def test_get_trusted_keys_raises_on_404_from_an_older_api(self):
        """MUST raise, not return []. The caller replaces its trusted-key cache
        with the result, so a silent empty on an API that predates the route
        would disarm every signed command on a working install."""
        session, _ = _mock_session_with_response(404, {"error": "Not Found"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError):
            await client.get_trusted_keys(api_key="secret")

    async def test_get_trusted_keys_raises_on_a_malformed_body(self):
        """Same reasoning: a body with no `trustedKeys` list is not evidence
        that the household has no approved keys."""
        session, _ = _mock_session_with_response(200, {"unexpected": True})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError):
            await client.get_trusted_keys(api_key="secret")

    async def test_poll_commands_raises_device_stopped_on_signal(self):
        """`poll_commands` raises DeviceStopped when server body has stopped: true."""
        session, _ = _mock_session_with_response(
            200,
            {
                "commands": [],
                "stopped": True,
                "stoppedReason": "manual eviction",
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(DeviceStopped) as exc_info:
            await client.poll_commands(api_key="secret")
        assert exc_info.value.reason == "manual eviction"

    async def test_push_reading_raises_device_stopped_on_signal(self):
        """`push_reading` raises DeviceStopped when server body has stopped: true."""
        session, _ = _mock_session_with_response(
            200,
            {
                "stopped": True,
                "stoppedReason": "zombie poll cost",
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(DeviceStopped) as exc_info:
            await client.push_reading(
                api_key="secret",
                reading={"inverterId": "inv-1", "timestamp": "t", "source": "edge"},
            )
        assert exc_info.value.reason == "zombie poll cost"

    async def test_poll_commands_does_not_stop_when_stopped_falsey(self):
        """`stopped` must be exactly `True` — `false`/missing/truthy do not stop.

        Locks in the `is True` semantics so a future refactor to a truthy
        check (`if data.get("stopped")`) is caught by tests.
        """
        for stopped_value in (False, 0, 1, "true", None):
            body = {"commands": [], "serverTime": None}
            if stopped_value is not None:
                body["stopped"] = stopped_value
            session, _ = _mock_session_with_response(200, body)
            client = SvitgridApiClient(session, api_base="https://api.example")
            # Must NOT raise; returns the normal body.
            data = await client.poll_commands(api_key="secret")
            assert data["commands"] == []


# ── Multi-inverter: add_inverter() ───────────────────────────────────────────


@pytest.mark.asyncio
class TestAddInverter:
    async def test_preset_posts_to_correct_url_and_returns_body(self):
        session, _ = _mock_session_with_response(
            200,
            {
                "inverterId": "ha-abc123",
                "brand": "Deye",
                "entityMap": {"batterySoc": "sensor.soc"},
                "commands": [],
            },
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        body = await client.add_inverter(api_key="my-api-key", preset_id="deye-sg04lp3")

        assert body["inverterId"] == "ha-abc123"
        call_args = session.post.call_args
        assert call_args.args[0].endswith("/api/v1/ha/inverters")
        assert call_args.kwargs["headers"]["x-api-key"] == "my-api-key"
        assert call_args.kwargs["json"] == {"presetId": "deye-sg04lp3"}

    async def test_manual_spec_posts_inverter_key(self):
        spec = {
            "brand": "Foo",
            "model": "Bar",
            "phases": 1,
            "hasBattery": False,
            "pvStrings": 1,
            "entityMap": {"pv1Power": "sensor.pv"},
            "commands": [],
        }
        session, _ = _mock_session_with_response(200, {"inverterId": "ha-x"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.add_inverter(api_key="my-api-key", inverter=spec)

        call_args = session.post.call_args
        assert call_args.args[0].endswith("/api/v1/ha/inverters")
        assert call_args.kwargs["headers"]["x-api-key"] == "my-api-key"
        assert call_args.kwargs["json"] == {"inverter": spec}

    async def test_error_response_raises_svitgrid_api_error(self):
        session, _ = _mock_session_with_response(409, {"error": "cap"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError):
            await client.add_inverter(api_key="k", preset_id="p")

    async def test_a_model_goes_beside_the_preset(self):
        session, _ = _mock_session_with_response(200, {"inverterId": "ha-x"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.add_inverter(api_key="k", preset_id="p", model_id="anenji_new")
        assert session.post.call_args.kwargs["json"] == {"presetId": "p", "modelId": "anenji_new"}

    @pytest.mark.parametrize("stick", [{"collectorPn": "E50000200000000001"}, {}, None])
    async def test_the_stick_goes_beside_the_preset(self, stick):
        session, _ = _mock_session_with_response(200, {"inverterId": "old"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.add_inverter(api_key="k", preset_id="p", stick=stick)
        assert session.post.call_args.kwargs["json"] == {"presetId": "p", **(stick or {})}

    async def test_it_says_which_build_this_is(self):
        session, _ = _mock_session_with_response(200, {"inverterId": "ha-x"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.add_inverter(api_key="k", preset_id="p", integration_version="0.40.0")
        assert session.post.call_args.kwargs["headers"]["x-integration-version"] == "0.40.0"

    async def test_a_refusal_carries_its_reason(self):
        body = {"code": "ADDON_TOO_OLD", "error": "too old", "minAddonVersion": "0.40.0"}
        session, _ = _mock_session_with_response(422, body)
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(AddInverterRefused) as err:
            await client.add_inverter(api_key="k", preset_id="p")
        assert (err.value.code, err.value.message) == ("ADDON_TOO_OLD", "too old")
        assert err.value.detail["minAddonVersion"] == "0.40.0"

    async def test_neither_preset_nor_inverter_raises_before_request(self):
        session, _ = _mock_session_with_response(200, {})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError):
            await client.add_inverter(api_key="k")
        session.post.assert_not_called()

    async def test_both_preset_and_inverter_raises_before_request(self):
        session, _ = _mock_session_with_response(200, {})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError):
            await client.add_inverter(
                api_key="k",
                preset_id="deye-sg04lp3",
                inverter={"brand": "Foo"},
            )
        session.post.assert_not_called()


@pytest.mark.asyncio
class TestGetPreset:
    async def test_200_returns_parsed_dict(self):
        payload = {
            "id": "deye-sg04lp3-solarman-v1",
            "version": "6",
            "entityMap": {"pv1Power": "sensor.x"},
        }
        session, _ = _mock_session_with_response(200, payload)
        client = SvitgridApiClient(session, api_base="https://api.example")
        result = await client.get_preset("deye-sg04lp3-solarman-v1")
        assert result == payload
        call_args = session.get.call_args
        assert call_args.args[0].endswith("/api/v1/ha-presets/deye-sg04lp3-solarman-v1")

    async def test_404_returns_none(self):
        session, _ = _mock_session_with_response(404, {"error": "Not found"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        result = await client.get_preset("unknown-preset")
        assert result is None


@pytest.mark.asyncio
class TestPushReadingsBatch:
    async def test_posts_readings_array_and_returns_body(self):
        session, _ = _mock_session_with_response(
            200, {"results": [{"ok": True, "inverterId": "inv-1"}], "ingestIntervalMs": 60000}
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        body = await client.push_readings_batch(
            api_key="k" * 64,
            readings=[{"inverterId": "inv-1", "timestamp": "2026-06-24T10:00:00Z"}],
        )
        assert body["ingestIntervalMs"] == 60000
        call = session.post.call_args
        assert call.args[0].endswith("/api/v1/ingest/readings")
        assert call.kwargs["json"] == {
            "readings": [{"inverterId": "inv-1", "timestamp": "2026-06-24T10:00:00Z"}],
            # tracks manifest.json version; census rides every batch
            "haVersion": _MANIFEST_VERSION,
        }

    async def test_5xx_returns_none(self):
        session, _ = _mock_session_with_response(503, {})
        client = SvitgridApiClient(session, api_base="https://api.example")
        assert await client.push_readings_batch(api_key="k" * 64, readings=[]) is None

    async def test_4xx_raises_reading_rejected(self):
        session, _ = _mock_session_with_response(400, {"error": "bad"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(ReadingRejected):
            await client.push_readings_batch(api_key="k" * 64, readings=[{"x": 1}])

    async def test_push_readings_batch_410_raises_device_evicted(self):
        session, _ = _mock_session_with_response(
            410, {"error": "Device key revoked (owner household removed)"}
        )
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(DeviceEvicted):
            await client.push_readings_batch(
                api_key="k" * 64,
                readings=[{"inverterId": "i", "timestamp": "2026-06-25T10:00:00Z"}],
            )


@pytest.mark.asyncio
class TestSyncSettings:
    """Item 4, 2026-07-25 final review: distinguish 4xx (permanent —
    settings_sync must back off this inverter) from 5xx/transport
    (transient — retry next cycle, unchanged)."""

    @pytest.mark.parametrize("status", [200, 403, 503])
    async def test_smg_sync_posts_identity_and_disjoint_blocks(self, status):
        session, _ = _mock_session_with_response(status, {})
        client = SvitgridApiClient(session, api_base="https://api.example")
        body = {
            "protocolNumber": 4,
            "deviceType": 0x8401,
            "firmware": "bench",
            "blocks": [
                {"startRegister": 600, "registers": [0, 1]},
                {"startRegister": 677, "registers": [1, 0]},
            ],
        }
        request = client.sync_smg_settings(
            api_key="key", inverter_id="inv-smg", model_id="anenji_anj_11kw", body=body
        )
        if status == 403:
            with pytest.raises(SettingsSyncRejected):
                await request
        else:
            assert await request is (status == 200)
        session.post.assert_called_once_with(
            "https://api.example/api/v1/edge-devices/sync-settings",
            headers={"x-api-key": "key"},
            json={"inverterId": "inv-smg", "modelId": "anenji_anj_11kw", **body},
        )

    async def test_2xx_returns_true(self):
        session, _ = _mock_session_with_response(200, {})
        client = SvitgridApiClient(session, api_base="https://api.example")
        ok = await client.sync_settings(
            api_key="k" * 64,
            inverter_id="inv-1",
            model_id="deye_sg04lp3",
            start_register=115,
            registers=[1, 2, 3],
        )
        assert ok is True

    async def test_battery_mode_register_is_sent_only_when_given(self):
        session, _ = _mock_session_with_response(200, {})
        client = SvitgridApiClient(session, api_base="https://api.example")
        common = dict(
            api_key="k" * 64,
            inverter_id="inv-1",
            model_id="deye_sg04lp3",
            start_register=115,
            registers=[1, 2, 3],
        )
        await client.sync_settings(**common, battery_mode_register=0)
        assert session.post.call_args.kwargs["json"]["batteryModeRegister"] == 0
        await client.sync_settings(**common)
        assert "batteryModeRegister" not in session.post.call_args.kwargs["json"]
        assert "readAt" not in session.post.call_args.kwargs["json"]
        assert "readChunks" not in session.post.call_args.kwargs["json"]
        chunks = [[116, 1798410000123], [117, 1798410000126]]
        await client.sync_settings(**common, read_at="2026-12-27T22:20:00.126Z", read_chunks=chunks)
        body = session.post.call_args.kwargs["json"]
        assert body["readAt"] == "2026-12-27T22:20:00.126Z"
        assert body["readChunks"] == chunks

    async def test_5xx_returns_false(self):
        session, _ = _mock_session_with_response(503, {"error": "overloaded"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        ok = await client.sync_settings(
            api_key="k" * 64,
            inverter_id="inv-1",
            model_id="deye_sg04lp3",
            start_register=115,
            registers=[1, 2, 3],
        )
        assert ok is False

    async def test_403_raises_settings_sync_rejected_with_status(self):
        session, _ = _mock_session_with_response(403, {"error": "forbidden"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SettingsSyncRejected) as exc_info:
            await client.sync_settings(
                api_key="k" * 64,
                inverter_id="inv-1",
                model_id="deye_sg04lp3",
                start_register=115,
                registers=[1, 2, 3],
            )
        assert exc_info.value.status == 403

    async def test_other_4xx_also_raises_settings_sync_rejected(self):
        session, _ = _mock_session_with_response(400, {"error": "bad request"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SettingsSyncRejected) as exc_info:
            await client.sync_settings(
                api_key="k" * 64,
                inverter_id="inv-1",
                model_id="deye_sg04lp3",
                start_register=115,
                registers=[1, 2, 3],
            )
        assert exc_info.value.status == 400

    async def test_transport_error_returns_false(self):
        session = MagicMock()
        session.post = MagicMock(side_effect=OSError("connection refused"))
        client = SvitgridApiClient(session, api_base="https://api.example")
        ok = await client.sync_settings(
            api_key="k" * 64,
            inverter_id="inv-1",
            model_id="deye_sg04lp3",
            start_register=115,
            registers=[1, 2, 3],
        )
        assert ok is False


class TestBatchHaVersion:
    """v0.15.3: push_readings_batch reports the integration version so the
    cloud can census HA installs (server writes edgeDevices.version on change)."""

    async def test_batch_body_includes_ha_version(self, monkeypatch):
        import custom_components.svitgrid.api_client as mod

        monkeypatch.setattr(mod, "_integration_version", lambda: "0.16.0")
        session, _ = _mock_session_with_response(200, {"results": []})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.push_readings_batch(
            api_key="k" * 64,
            readings=[{"inverterId": "inv-1", "timestamp": "2026-07-17T10:00:00Z"}],
        )
        assert session.post.call_args.kwargs["json"]["haVersion"] == "0.16.0"

    async def test_batch_body_omits_ha_version_when_unknown(self, monkeypatch):
        import custom_components.svitgrid.api_client as mod

        monkeypatch.setattr(mod, "_integration_version", lambda: None)
        session, _ = _mock_session_with_response(200, {"results": []})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.push_readings_batch(api_key="k" * 64, readings=[])
        assert "haVersion" not in session.post.call_args.kwargs["json"]

    async def test_batch_body_carries_the_key_store_as_the_boards_telemetry(self):
        """svitgrid D-2339: the add-on reports its trusted keys in the board's
        shape, so the cloud sees which phones this Home Assistant trusts."""
        session, _ = _mock_session_with_response(200, {"results": []})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.push_readings_batch(api_key="k" * 64, readings=[])
        assert "telemetry" not in session.post.call_args.kwargs["json"]

        client.key_store_report = {"trustedKeyCount": 1, "trustedKeyIdPrefixes": ["0a1b2c3d"]}
        await client.push_readings_batch(api_key="k" * 64, readings=[])
        assert session.post.call_args.kwargs["json"]["telemetry"] == {
            "trustedKeyCount": 1,
            "trustedKeyIdPrefixes": ["0a1b2c3d"],
        }

    async def test_batch_body_carries_the_ends_of_holds_only_when_there_are_some(self):
        """svitgrid D-3743: in the field that the board uses for the same report."""
        session, _ = _mock_session_with_response(200, {"results": []})
        client = SvitgridApiClient(session, api_base="https://api.example")
        end = {"cmdId": "c", "ok": True, "action": "pi30_thresholds"}
        reports = [None, end, end]
        client.hold_ends = lambda: reports.pop(0)
        sent = session.post.call_args_list
        await client.push_readings_batch(api_key="k" * 64, readings=[])
        assert "telemetry" not in sent[-1].kwargs["json"]
        await client.push_readings_batch(api_key="k" * 64, readings=[])
        assert sent[-1].kwargs["json"]["telemetry"] == {"lastLocalRevert": end}
        client.key_store_report = {"trustedKeyCount": 0}
        await client.push_readings_batch(api_key="k" * 64, readings=[])
        assert sent[-1].kwargs["json"]["telemetry"] == {
            "trustedKeyCount": 0,
            "lastLocalRevert": end,
        }
        assert client.key_store_report == {"trustedKeyCount": 0}

    def test_integration_version_reads_manifest(self):
        from custom_components.svitgrid.api_client import _integration_version

        _integration_version.cache_clear()
        assert _integration_version() == _MANIFEST_VERSION


@pytest.mark.asyncio
class TestLogUpload:
    async def test_part_posts_to_the_logs_route_with_the_key(self):
        from custom_components.svitgrid.api_client import LogUploadRefused  # noqa: F401

        session, _ = _mock_session_with_response(201, {"gcsPath": "x"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        body = {"commandId": "c1", "hour": "2026-11-12T14", "part": 0, "text": "a\n"}
        await client.post_log_part(api_key="k1", body=body)
        url = session.post.call_args.args[0]
        kwargs = session.post.call_args.kwargs
        assert url == "https://api.example/api/v1/edge-devices/logs"
        assert kwargs["headers"] == {"x-api-key": "k1"}
        assert kwargs["json"] == body

    async def test_403_raises_log_upload_refused(self):
        from custom_components.svitgrid.api_client import LogUploadRefused

        session, _ = _mock_session_with_response(403, {"error": "no upload_logs command"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(LogUploadRefused):
            await client.post_log_part(api_key="k1", body={})

    async def test_500_raises_log_upload_failed(self):
        from custom_components.svitgrid.api_client import LogUploadFailed

        session, _ = _mock_session_with_response(500, {"error": "Upload failed"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(LogUploadFailed):
            await client.post_log_summary(api_key="k1", body={})

    async def test_failed_carries_status_and_error_code(self):
        from custom_components.svitgrid.api_client import LogUploadFailed

        session, _ = _mock_session_with_response(409, {"error": "already_sent"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(LogUploadFailed) as info:
            await client.post_log_part(api_key="k1", body={})
        assert (info.value.status, info.value.error) == (409, "already_sent")


@pytest.mark.asyncio
class TestIslandLogsStart:
    async def test_island_logs_start_returns_slices(self):
        sl = [{"commandId": "c1", "from": 1, "to": 2}]
        session, _ = _mock_session_with_response(200, {"slices": sl})
        client = SvitgridApiClient(session, api_base="https://api.example")
        out = await client.island_logs_start(api_key="k", from_ts=1, to_ts=2)
        assert out == sl
        call_args = session.post.call_args
        assert call_args.args[0].endswith("/api/v1/island-logs/start")
        assert call_args.kwargs["headers"]["x-api-key"] == "k"
        assert call_args.kwargs["json"] == {"from": 1, "to": 2}

    async def test_island_logs_start_sends_for_device_id(self):
        session, _ = _mock_session_with_response(200, {"slices": []})
        client = SvitgridApiClient(session, api_base="https://api.example")
        await client.island_logs_start(api_key="k", from_ts=1, to_ts=2, for_device_id="edge-x")
        assert session.post.call_args.kwargs["json"] == {
            "from": 1,
            "to": 2,
            "forDeviceId": "edge-x",
        }

    async def test_island_logs_start_closed_raises_refused_with_error(self):
        session, _ = _mock_session_with_response(403, {"error": "closed"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(IslandLogsRefused) as ei:
            await client.island_logs_start(api_key="k", from_ts=1, to_ts=2)
        assert ei.value.error == "closed"

    async def test_island_logs_start_other_failure_is_plain_api_error(self):
        session, _ = _mock_session_with_response(400, {"error": "bad_payload"})
        client = SvitgridApiClient(session, api_base="https://api.example")
        with pytest.raises(SvitgridApiError) as ei:
            await client.island_logs_start(api_key="k", from_ts=1, to_ts=2)
        assert not isinstance(ei.value, IslandLogsRefused)


@pytest.mark.asyncio
async def test_post_coredump_sends_the_body_for_the_board_and_returns_the_answer():
    """svitgrid D-2112: Home Assistant forwards an island board's crash dump."""
    session, _ = _mock_session_with_response(201, {"id": "d1", "gcsPath": "p"})
    client = SvitgridApiClient(session, api_base="https://api.example")
    status, body = await client.post_coredump(
        api_key="ha-key", body={"version": "1.2.3", "coredumpB64": "AA=="}, for_device_id="EC-1"
    )
    assert (status, body) == (201, {"id": "d1", "gcsPath": "p"})
    call_args = session.post.call_args
    assert call_args.args[0] == "https://api.example/api/v1/edge-devices/coredump"
    assert call_args.kwargs["headers"]["x-api-key"] == "ha-key"
    assert call_args.kwargs["json"] == {
        "version": "1.2.3",
        "coredumpB64": "AA==",
        "forDeviceId": "EC-1",
    }


@pytest.mark.asyncio
async def test_post_coredump_returns_a_refusal_without_raising():
    session, _ = _mock_session_with_response(403, {"error": "not_island"})
    client = SvitgridApiClient(session, api_base="https://api.example")
    status, body = await client.post_coredump(api_key="k", body={}, for_device_id="EC-1")
    assert (status, body) == (403, {"error": "not_island"})


@pytest.mark.asyncio
async def test_import_history_posts_the_buckets_with_the_device_key():
    """svitgrid D-2103: the add-on uploads its island buckets by its device key."""
    answer = {"imported": 1, "skipped": 0, "latestTs": "2026-11-19T10:00:00.000Z"}
    session, _ = _mock_session_with_response(200, answer)
    client = SvitgridApiClient(session, api_base="https://api.example")
    buckets = [{"ts": "2026-11-19T10:00:00.000Z", "sampleCount": 3, "pvPower": 100.0}]
    status, body = await client.import_history("ha-key", "hh-1", "inv-1", buckets)
    assert (status, body) == (200, answer)
    call_args = session.post.call_args
    assert call_args.args[0] == (
        "https://api.example/api/v1/households/hh-1/inverters/inv-1/history-import"
    )
    assert call_args.kwargs["headers"]["x-api-key"] == "ha-key"
    assert call_args.kwargs["json"] == {"buckets": buckets}


@pytest.mark.asyncio
async def test_import_history_totals_sends_only_the_spans_given():
    session, _ = _mock_session_with_response(
        200, {"hours": {"imported": 0, "skipped": 0}, "days": {"imported": 1, "skipped": 0}}
    )
    client = SvitgridApiClient(session, api_base="https://api.example")
    days = [{"date": "2026-03-02", "dailyPvEnergy": 14.2}]
    status, _ = await client.import_history_totals("ha-key", "hh-1", "inv-1", days=days)
    assert status == 200
    call_args = session.post.call_args
    assert call_args.args[0].endswith("/households/hh-1/inverters/inv-1/history-import/totals")
    assert call_args.kwargs["json"] == {"days": days}


@pytest.mark.asyncio
async def test_import_history_sends_a_history_grant_in_place_of_the_key():
    """svitgrid D-2313: a local-only entry has no device key; the app hands it
    a history grant for the boxes' inverters."""
    session, _ = _mock_session_with_response(200, {"imported": 1, "skipped": 0})
    client = SvitgridApiClient(session, api_base="https://api.example")
    await client.import_history("", "hh-1", "inv-1", [], grant="g-1")
    assert session.post.call_args.kwargs["headers"] == {"x-history-grant": "g-1"}
    await client.import_history_totals("", "hh-1", "inv-1", days=[{"date": "x"}], grant="g-1")
    assert session.post.call_args.kwargs["headers"] == {"x-history-grant": "g-1"}


@pytest.mark.asyncio
async def test_import_history_returns_a_refusal_without_raising():
    session, _ = _mock_session_with_response(402, {"code": "history_import_requires_plan"})
    client = SvitgridApiClient(session, api_base="https://api.example")
    status, body = await client.import_history("k", "hh-1", "inv-1", [])
    assert (status, body) == (402, {"code": "history_import_requires_plan"})


async def test_get_tuya_key_reads_the_socket_key_with_the_device_key():
    """svitgrid D-4127: the key of a Tuya Wi-Fi socket this integration controls."""
    session, _ = _mock_session_with_response(
        200, {"tuyaDeviceId": "bf1", "localKey": "k" * 16, "protocolVersion": "3.3"}
    )
    client = SvitgridApiClient(session, api_base="https://api.example")
    status, body = await client.get_tuya_key("dev-key", "sock-1")
    assert status == 200
    assert body == {"tuyaDeviceId": "bf1", "localKey": "k" * 16, "protocolVersion": "3.3"}
    url = session.get.call_args.args[0]
    assert url == "https://api.example/api/v3/executors/smart-devices/sock-1/tuya-key"
    assert session.get.call_args.kwargs["headers"] == {"x-api-key": "dev-key"}


async def test_get_tuya_key_answers_a_refusal_without_a_body():
    session, _ = _mock_session_with_response(403, {"code": "not_controller"})
    client = SvitgridApiClient(session, api_base="https://api.example")
    assert await client.get_tuya_key("dev-key", "sock-1") == (403, None)


async def test_post_tuya_readings_posts_the_batch_and_returns_the_status():
    session, _ = _mock_session_with_response(200, {"stored": 1, "ignored": 0})
    client = SvitgridApiClient(session, api_base="https://api.example")
    readings = [
        {"smartDeviceId": "sock-1", "on": True, "at": "2026-12-22T12:00:00.000Z", "reachable": True}
    ]
    assert await client.post_tuya_readings("dev-key", readings) == 200
    url = session.post.call_args.args[0]
    assert url == "https://api.example/api/v3/executors/smart-devices/readings"
    assert session.post.call_args.kwargs["json"] == {"readings": readings}


async def test_get_matter_setup_code_reads_the_pairing_with_the_device_key(caplog):
    session, _ = _mock_session_with_response(200, {"setupCode": "34970112332"})
    client = SvitgridApiClient(session, api_base="https://api.example")
    assert await client.get_matter_setup_code("dev-key", "p1") == (200, "34970112332")
    url = session.get.call_args.args[0]
    assert url == "https://api.example/api/v3/executors/matter/pairing/p1"
    assert session.get.call_args.kwargs["headers"] == {"x-api-key": "dev-key"}
    assert "34970112332" not in caplog.text


async def test_get_matter_setup_code_answers_a_refusal_without_a_code():
    session, _ = _mock_session_with_response(404, {"code": "not_found"})
    client = SvitgridApiClient(session, api_base="https://api.example")
    assert await client.get_matter_setup_code("dev-key", "p1") == (404, None)


async def test_post_matter_pairing_result_returns_the_status():
    session, _ = _mock_session_with_response(503, {})
    client = SvitgridApiClient(session, api_base="https://api.example")
    result = {"ok": False, "reason": "timeout"}
    assert await client.post_matter_pairing_result("dev-key", "p1", result) == 503
    url = session.post.call_args.args[0]
    assert url == "https://api.example/api/v3/executors/matter/pairing/p1/result"
    assert session.post.call_args.kwargs["json"] == result
