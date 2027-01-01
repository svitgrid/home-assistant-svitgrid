"""The `evse_ocpp` command in the poller: its signature check and its ack
(svitgrid D-3732). A charger command is never skipped: it reaches the OCPP
host, or it is acked as failed on the charger route."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.ocpp.command_check import ocpp_command_check
from custom_components.svitgrid.ocpp.contract import signed_payload
from custom_components.svitgrid.signing import generate_keypair, payload_sha256, sign_payload

DEVICE = "ha-device-1"
ADMIN_PRIV, ADMIN_PUB = generate_keypair()
TRUSTED = {"admin-1": ADMIN_PUB}
NOW = int(time.time())


def _until(delta_s: int = 300) -> str:
    """From when it is signed: a slow run reaches some tests long after `NOW`."""
    return (datetime.now(UTC) + timedelta(seconds=delta_s)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _cmd(**over) -> dict:
    cmd = {
        "commandId": "c1",
        "type": "evse_ocpp",
        "chargerId": "sd_1",
        "ocpp": {
            "chargePointId": "SG-7K3P",
            "action": "RemoteStartTransaction",
            "payload": {"connectorId": 1, "idTag": "SVITGRID"},
        },
        "intent": "evse_start",
    }
    cmd.update(over)
    return cmd


def _owner_signed(cmd: dict, *, device=DEVICE, until=None, key=ADMIN_PRIV, sha=None) -> dict:
    sed = {
        "command": "evse_ocpp",
        "deviceId": device,
        "payloadSha256": sha or payload_sha256(signed_payload(cmd)),
        "validUntil": until or _until(),
    }
    return {
        **cmd,
        "signedEventData": sed,
        "signature": sign_payload(sed, key),
        "signingKeyId": "admin-1",
    }


def _intent_signed(cmd: dict, *, charger="sd_1", command="evse_start", rule=None) -> dict:
    sed = {"command": command, "chargerId": charger} if rule is None else rule
    sed = {**sed, "validUntil": _until()}
    return {
        **cmd,
        "signedEventData": sed,
        "signature": sign_payload(sed, ADMIN_PRIV),
        "signingKeyId": "admin-1",
    }


@pytest.mark.parametrize(
    ("cmd", "refusal", "failed"),
    [
        (_cmd(), "missing_signature", "signature_missing"),
        (
            _owner_signed(_cmd(), key=generate_keypair()[0]),
            "invalid_signature",
            "signature_invalid",
        ),
        (_owner_signed(_cmd(), device="other-host"), "device_id_mismatch", "device_mismatch"),
        (_owner_signed(_cmd(), sha="0" * 64), "payload_mismatch", "payload_hash_mismatch"),
        (_owner_signed(_cmd(), until=_until(-60)), "envelope_expired", "envelope_expired"),
    ],
    ids=["unsigned", "foreign key", "other host", "other payload", "expired"],
)
def test_an_owner_bound_call_that_fails_a_check_is_refused(cmd, refusal, failed):
    got_refusal, report, retry = ocpp_command_check(cmd, TRUSTED, DEVICE, NOW)
    assert got_refusal == refusal
    assert failed in report["failed"]
    assert retry is False


def test_a_tampered_call_is_refused():
    """The cloud cannot swap the signed RemoteStart for a Reset-like change."""
    signed = _owner_signed(_cmd())
    signed["ocpp"] = {**signed["ocpp"], "payload": {"connectorId": 2, "idTag": "SVITGRID"}}
    assert ocpp_command_check(signed, TRUSTED, DEVICE, NOW)[0] == "payload_mismatch"


def test_no_trusted_key_refuses():
    assert ocpp_command_check(_owner_signed(_cmd()), {}, DEVICE, NOW)[0] == "invalid_signature"


def test_an_older_tap_still_reports_a_charger_mismatch():
    """An older tap without signed limits keeps the existing reporting policy."""
    refusal, report, _ = ocpp_command_check(
        _intent_signed(_cmd(), charger="sd_other"), TRUSTED, DEVICE, NOW
    )
    assert refusal is None
    assert report["failed"] == ["charger_mismatch"]
    assert report["command"] == "evse_start"
    assert ocpp_command_check(_intent_signed(_cmd()), TRUSTED, DEVICE, NOW) == (None, None, False)


def test_no_clock_waits_for_one():
    refusal, _, retry = ocpp_command_check(_owner_signed(_cmd()), TRUSTED, DEVICE, 1000)
    assert refusal is None and retry is True


# ── the poller arm ────────────────────────────────────────────────────


async def _process(command, *, host="default"):
    api_client = MagicMock()
    api_client.ack_command = AsyncMock()
    api_client.ack_charger_command = AsyncMock(return_value=200)
    ocpp_host = MagicMock()
    ocpp_host.handle_command = AsyncMock()
    our_priv, _ = generate_keypair()
    await process_command(
        command=command,
        api_client=api_client,
        api_key="key",
        trusted_public_keys_hex=dict(TRUSTED),
        our_private_key=our_priv,
        our_signing_key_id="us",
        executor_version="0.37.0",
        keystore=AsyncMock(),
        executors_by_inverter=None,
        ocpp_host=ocpp_host if host == "default" else host,
        device_id=DEVICE,
    )
    return api_client, ocpp_host


async def test_a_signed_ocpp_command_reaches_the_host():
    cmd = _owner_signed(_cmd())
    api_client, host = await _process(cmd)
    host.handle_command.assert_awaited_once_with(cmd, None)
    api_client.ack_charger_command.assert_not_called()
    api_client.ack_command.assert_not_called()


@pytest.mark.parametrize(
    ("intent", "values", "failure"),
    [
        ("evse_set_current", {"currentA": 12}, None),
        ("evse_set_current", {"currentA": 13}, "value_out_of_bounds"),
        ("evse_set_current", {}, None),  # Restores omit the requested current.
        ("evse_set_power", {"powerLimitW": 7401}, "value_out_of_bounds"),
        ("evse_start", {}, None),
        ("evse_start", {"currentA": 13}, "value_out_of_bounds"),
    ],
)
async def test_the_poller_checks_signed_limits_for_each_charger(intent, values, failure):
    field = "powerLimitW" if intent == "evse_set_power" else "currentA"
    cap = 7400 if field == "powerLimitW" else 12
    rule = {
        "type": "scenario",
        "authorizedCommands": [intent],
        "chargerIds": ["other", "sd_1"],
        "valueBounds": {intent: {"byTarget": {"other": {}, "sd_1": {}}}},
        "optionalBounds": {
            intent: {
                "byTarget": {"other": {field: {"max": cap * 2}}, "sd_1": {field: {"max": cap}}}
            }
        },
    }
    cmd = _cmd(intent=intent, **values)
    if intent != "evse_start":
        cmd["ocpp"]["action"] = "SetChargingProfile"
    api, host = await _process(_intent_signed(cmd, rule=rule))
    if failure:
        host.handle_command.assert_not_called()
        body = api.ack_charger_command.call_args.args[2]
        assert body["status"] == "failed" and body["error"] == "envelope_" + failure
        assert body["envelopeCheck"]["command"] == intent
        assert body["envelopeCheck"]["failed"] == [failure]
    else:
        host.handle_command.assert_awaited_once()
        api.ack_charger_command.assert_not_called()


def test_a_signed_charger_window_limits_the_start_and_allows_the_stop():
    rule = {
        "type": "scenario",
        "authorizedCommands": ["evse_start", "evse_stop"],
        "chargerIds": ["sd_1"],
        "valueBounds": {"evse_start": {}, "evse_stop": {}},
        "signedWindow": {
            "recurrence": "daily",
            "startTime": "10:00",
            "endTime": "12:00",
            "tz": "UTC0",
        },
    }
    now = int(datetime(2026, 6, 10, 13, tzinfo=UTC).timestamp())
    start = _intent_signed(_cmd(), rule=rule)
    stop = _intent_signed(_cmd(intent="evse_stop"), rule=rule)
    assert ocpp_command_check(start, TRUSTED, DEVICE, now)[0] == "envelope_outside_window"
    assert ocpp_command_check(stop, TRUSTED, DEVICE, now) == (None, None, False)
    legacy = _intent_signed(
        _cmd(), rule={k: rule[k] for k in ("type", "chargerIds", "authorizedCommands")}
    )
    refusal, report, retry = ocpp_command_check(legacy, TRUSTED, DEVICE, now)
    assert refusal is None and not retry and report["failed"] == ["value_bounds_missing"]
    missing = _intent_signed(_cmd(), rule={**rule, "valueBounds": {"evse_stop": {}}})
    assert (
        ocpp_command_check(missing, TRUSTED, DEVICE, now)[0]
        == "envelope_value_bounds_command_missing"
    )


async def test_an_unsigned_ocpp_command_is_acked_failed_not_skipped():
    api_client, host = await _process(_cmd())
    host.handle_command.assert_not_called()
    api_client.ack_charger_command.assert_awaited_once()
    key, cid, body = api_client.ack_charger_command.call_args.args
    assert (key, cid) == ("key", "c1")
    assert body["status"] == "failed" and body["error"] == "missing_signature"
    assert body["envelopeCheck"]["failed"] == ["signature_missing"]
    assert body["executorVersion"] == "0.37.0"
    api_client.ack_command.assert_not_called()


async def test_another_charger_command_is_acked_unsupported():
    api_client, host = await _process(
        {"commandId": "c1", "type": "evse_start", "chargerId": "sd_1"}
    )
    host.handle_command.assert_not_called()
    body = api_client.ack_charger_command.call_args.args[2]
    assert body["status"] == "failed" and body["error"] == "unsupported"


async def test_an_ocpp_command_without_a_host_is_acked_unsupported():
    api_client, _ = await _process(_owner_signed(_cmd()), host=None)
    body = api_client.ack_charger_command.call_args.args[2]
    assert body["error"] == "unsupported"


# ── the poll feeds the host ───────────────────────────────────────────


def _poll_once_hass():
    hass = MagicMock()
    n = {"i": 0}

    def _is_stopping(_self):
        n["i"] += 1
        return n["i"] > 1

    type(hass).is_stopping = property(_is_stopping)
    return hass


def _loop_entry_data():
    from cryptography.hazmat.primitives import serialization

    priv, pub_hex = generate_keypair()
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return {
        "api_key": "k",
        "public_key_hex": pub_hex,
        "private_key_pem": pem,
        "signing_key_id": "our-key",
        "trusted_keys": [],
        "edge_device_id": DEVICE,
    }


@pytest.mark.parametrize(
    ("resp", "applied"),
    [
        (
            {"commands": [], "config": {"inverters": [], "ocppChargers": [{"id": "a"}]}},
            [{"id": "a"}],
        ),
        # A config without the key clears the list: the cloud removed the last charger.
        ({"commands": [], "config": {"inverters": []}}, None),
    ],
)
async def test_the_poll_config_reaches_the_host_and_names_the_lan_address(
    monkeypatch, resp, applied
):
    import asyncio

    from custom_components.svitgrid.command_poller import run_loop

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    api = MagicMock()
    api.poll_commands = AsyncMock(return_value=resp)
    api.get_trusted_keys = AsyncMock(return_value=[])
    host = MagicMock()
    host.apply_config = AsyncMock()
    await run_loop(
        hass=_poll_once_hass(),
        api_client=api,
        keystore=None,
        entry_data=_loop_entry_data(),
        wake_event=None,
        ocpp_host=host,
        lan_ip=AsyncMock(return_value="192.168.1.20"),
    )
    host.apply_config.assert_awaited_once_with(applied)
    assert api.poll_commands.call_args.kwargs["lan_ip"] == "192.168.1.20"


async def test_a_bounced_poll_leaves_the_list_alone(monkeypatch):
    import asyncio

    from custom_components.svitgrid.command_poller import run_loop

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    api = MagicMock()
    api.poll_commands = AsyncMock(return_value={"commands": [], "pollIntervalMs": 60000})
    api.get_trusted_keys = AsyncMock(return_value=[])
    host = MagicMock()
    host.apply_config = AsyncMock()
    await run_loop(
        hass=_poll_once_hass(),
        api_client=api,
        keystore=None,
        entry_data=_loop_entry_data(),
        wake_event=None,
        ocpp_host=host,
    )
    host.apply_config.assert_not_called()
