"""A Matter Wi-Fi socket's `set_state`: checked as a Tuya socket's is, then
switched by the Matter host and acked."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid.api_client import DeviceStopped
from custom_components.svitgrid.command_poller import process_command, run_loop
from custom_components.svitgrid.matter.adapter import MatterFailure
from custom_components.svitgrid.signing import (
    generate_keypair,
    serialize_private_key,
    sign_payload,
)


def _valid_until() -> str:
    return (datetime.now(UTC) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")


def _tap(**changes) -> dict:
    """What the app signs for a tap (`buildSmartDeviceSignedEventData`)."""
    return {
        "command": "set_state",
        "smartDeviceId": "sock-1",
        "on": True,
        "validUntil": _valid_until(),
        **changes,
    }


def _command(admin_priv, signed: dict | None = None, *, on: bool = True) -> dict:
    signed = signed or _tap()
    return {
        "commandId": "cmd-matter",
        "command": "set_state",
        "payload": {"on": on},
        "smartDeviceId": "sock-1",
        "matterNodeId": "12",
        "matterEndpoint": 1,
        "on": on,
        "signature": sign_payload(signed, admin_priv),
        "signingKeyId": "admin",
        "signedEventData": signed,
    }


async def _process(command, admin_pub, matter_host, *, tuya_host=None):
    our_priv, _ = generate_keypair()
    api = AsyncMock()
    await process_command(
        command=command,
        api_client=api,
        api_key="k",
        trusted_public_keys_hex={"admin": admin_pub},
        our_private_key=our_priv,
        our_signing_key_id="our",
        executor_version="0.39.0",
        keystore=AsyncMock(),
        executors_by_inverter={},
        envelope_enforce=True,
        tuya_host=tuya_host,
        matter_host=matter_host,
    )
    return api


def _ack(api) -> dict:
    return api.ack_command.call_args.kwargs["body"]


async def test_switches_the_socket_and_acks_its_state():
    admin_priv, admin_pub = generate_keypair()
    host, tuya = AsyncMock(), AsyncMock()
    host.execute_set_state.return_value = {"on": True}
    api = await _process(_command(admin_priv), admin_pub, host, tuya_host=tuya)
    host.execute_set_state.assert_awaited_once_with("sock-1", True)
    tuya.execute_set_state.assert_not_awaited()
    assert _ack(api)["success"] is True and _ack(api)["result"] == {"on": True}


@pytest.mark.parametrize("reason", ["unknown_socket", "socket_not_found", "socket_timeout"])
async def test_acks_the_reason_the_socket_could_not_be_switched(reason):
    admin_priv, admin_pub = generate_keypair()
    host = AsyncMock()
    host.execute_set_state.side_effect = MatterFailure(reason)
    api = await _process(_command(admin_priv), admin_pub, host)
    assert _ack(api)["success"] is False and _ack(api)["reason"] == reason


@pytest.mark.parametrize("nested", [False, True])
async def test_the_signed_state_runs_not_the_unsigned_copy(nested):
    admin_priv, admin_pub = generate_keypair()
    signed = _tap()
    if nested:
        del signed["on"]
        signed["payload"] = {"on": True}
    host = AsyncMock()
    host.execute_set_state.return_value = {"on": True}
    await _process(_command(admin_priv, signed, on=False), admin_pub, host)
    host.execute_set_state.assert_awaited_once_with("sock-1", True)


async def test_a_rule_that_signs_no_state_runs_the_commands_own():
    admin_priv, admin_pub = generate_keypair()
    rule = {
        "authorizedCommands": ["set_state"],
        "inverterId": "inv-1",
        "validUntil": _valid_until(),
    }
    host = AsyncMock()
    host.execute_set_state.return_value = {"on": False}
    await _process(_command(admin_priv, rule, on=False), admin_pub, host)
    host.execute_set_state.assert_awaited_once_with("sock-1", False)


@pytest.mark.parametrize(
    "signed",
    [
        {"smartDeviceId": "sock-2"},
        {"payload": {"on": False}},
        {"on": "yes"},
    ],
)
async def test_an_event_for_another_socket_or_state_is_refused(signed):
    admin_priv, admin_pub = generate_keypair()
    host = AsyncMock()
    api = await _process(_command(admin_priv, _tap(**signed)), admin_pub, host)
    host.execute_set_state.assert_not_awaited()
    assert _ack(api)["success"] is False and _ack(api)["reason"] == "command_mismatch"


async def test_a_forged_command_never_switches_the_socket():
    _, admin_pub = generate_keypair()
    other_priv, _ = generate_keypair()
    host = AsyncMock()
    api = await _process(_command(other_priv), admin_pub, host)
    host.execute_set_state.assert_not_awaited()
    api.ack_command.assert_not_called()


async def test_an_envelope_that_does_not_authorize_set_state_is_refused():
    admin_priv, admin_pub = generate_keypair()
    host = AsyncMock()
    other = {
        "command": "set_battery_charge",
        "authorizedCommands": ["set_battery_charge"],
        "inverterId": "inv-1",
        "validUntil": _valid_until(),
    }
    api = await _process(_command(admin_priv, other), admin_pub, host)
    host.execute_set_state.assert_not_awaited()
    assert _ack(api)["reason"] == "envelope_command_not_authorized"


async def test_without_a_matter_host_it_is_unsupported():
    admin_priv, admin_pub = generate_keypair()
    api = await _process(_command(admin_priv), admin_pub, None)
    assert _ack(api)["success"] is False and _ack(api)["reason"] == "unsupported"


async def test_the_poll_hands_the_host_its_sockets_and_the_pairing():
    priv, pub = generate_keypair()
    hass = MagicMock()
    hass.is_stopping = False
    host = AsyncMock()
    api = AsyncMock()
    api.get_trusted_keys.return_value = []
    api.poll_commands.side_effect = [
        {
            "commands": [],
            "config": {"matterSockets": [{"id": "sd1"}], "matterPairing": {"pairingId": "p1"}},
        },
        DeviceStopped("end of the test"),
    ]
    # Set, so the second poll follows the first with no wait.
    wake = asyncio.Event()
    wake.set()
    await run_loop(
        hass=hass,
        api_client=api,
        keystore=None,
        entry_data={
            "api_key": "k",
            "public_key_hex": pub,
            "private_key_pem": serialize_private_key(priv),
            "signing_key_id": "our",
            "trusted_keys": [],
        },
        wake_event=wake,
        matter_host=host,
    )
    host.apply_config.assert_awaited_once_with([{"id": "sd1"}], {"pairingId": "p1"})
