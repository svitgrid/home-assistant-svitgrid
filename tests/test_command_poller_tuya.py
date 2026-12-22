"""A Tuya Wi-Fi socket's `set_state` (svitgrid D-4127): checked as the board
checks a Zigbee one, then switched by the Tuya host and acked."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.signing import generate_keypair, sign_payload
from custom_components.svitgrid.tuya.host import TuyaCommandFailure


def _valid_until() -> str:
    return (datetime.now(UTC) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")


def _command(admin_priv, *, signed: dict | None = None) -> dict:
    sed = signed or {
        "command": "set_state",
        "authorizedCommands": ["set_state"],
        "inverterId": "inv-1",
        "validUntil": _valid_until(),
        "payload": {"on": True},
    }
    return {
        "commandId": "cmd-tuya",
        "command": "set_state",
        "payload": {"on": True},
        "smartDeviceId": "sock-1",
        "tuyaDeviceId": "bf1",
        "ip": "192.168.1.47",
        "protocolVersion": "3.5",
        "on": True,
        "signature": sign_payload(sed, admin_priv),
        "signingKeyId": "admin",
        "signedEventData": sed,
    }


async def _process(command, admin_pub, tuya_host, *, enforce=True):
    our_priv, _ = generate_keypair()
    api = AsyncMock()
    await process_command(
        command=command,
        api_client=api,
        api_key="k",
        trusted_public_keys_hex={"admin": admin_pub},
        our_private_key=our_priv,
        our_signing_key_id="our",
        executor_version="0.38.0",
        keystore=AsyncMock(),
        executors_by_inverter={},
        envelope_enforce=enforce,
        tuya_host=tuya_host,
    )
    return api


async def test_switches_the_socket_and_acks_its_state():
    admin_priv, admin_pub = generate_keypair()
    host = AsyncMock()
    host.execute_set_state.return_value = {"on": True}
    api = await _process(_command(admin_priv), admin_pub, host)
    host.execute_set_state.assert_awaited_once_with("sock-1", True, "192.168.1.47")
    body = api.ack_command.call_args.kwargs["body"]
    assert body["success"] is True and body["result"] == {"on": True}


async def test_acks_the_reason_the_socket_could_not_be_switched():
    admin_priv, admin_pub = generate_keypair()
    host = AsyncMock()
    host.execute_set_state.side_effect = TuyaCommandFailure("socket_not_found")
    api = await _process(_command(admin_priv), admin_pub, host)
    body = api.ack_command.call_args.kwargs["body"]
    assert body["success"] is False and body["reason"] == "socket_not_found"


async def test_an_unsigned_or_forged_command_never_switches_the_socket():
    admin_priv, admin_pub = generate_keypair()
    other_priv, _ = generate_keypair()
    host = AsyncMock()
    forged = _command(other_priv)
    api = await _process(forged, admin_pub, host)
    host.execute_set_state.assert_not_awaited()
    api.ack_command.assert_not_called()


async def test_an_envelope_that_does_not_authorize_set_state_is_refused_when_enforced():
    """The switch level refuses what the board's switch refuses
    (ENVELOPE_ENFORCE_MASK): here `command_not_authorized`."""
    admin_priv, admin_pub = generate_keypair()
    host = AsyncMock()
    other = {
        "command": "set_battery_charge",
        "authorizedCommands": ["set_battery_charge"],
        "inverterId": "inv-1",
        "validUntil": _valid_until(),
    }
    api = await _process(_command(admin_priv, signed=other), admin_pub, host)
    host.execute_set_state.assert_not_awaited()
    body = api.ack_command.call_args.kwargs["body"]
    assert body["success"] is False and body["reason"] == "envelope_command_not_authorized"


async def test_without_a_tuya_host_a_set_state_is_unsupported():
    admin_priv, admin_pub = generate_keypair()
    api = await _process(_command(admin_priv), admin_pub, None)
    body = api.ack_command.call_args.kwargs["body"]
    assert body["success"] is False and body["reason"] == "unsupported"
