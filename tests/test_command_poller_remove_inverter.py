"""The `remove_inverter` command, for an inverter on a Wi-Fi stick.

The owner deleted one of several inverters in the app. The station lives on, so
no 410 comes. The add-on kept calling the stick, and the phone could not have it
(svitgrid D-3743).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.svitgrid.command_poller import process_command

STICK = {"inverter_id": "ha-a", "harvest_config": {"protocol": "eybond_at"}}
OTHER = {"inverter_id": "ha-b", "harvest_config": {"protocol": "eybond_at"}}
DEYE = {"inverter_id": "ha-c", "harvest_config": {"protocol": "solarman_v5"}}
RELAY = {"inverter_id": "ha-d", "entity_map": {"batterySoc": "sensor.soc"}}


async def _run(inverters, payload):
    entry, hass = MagicMock(), MagicMock()
    entry.data = {"api_key": "k", "inverters": inverters}
    order: list[str] = []
    ack = AsyncMock(side_effect=lambda **_kw: order.append("ack"))
    hass.config_entries.async_update_entry.side_effect = lambda *_a, **_kw: order.append("write")
    hass.config_entries.async_reload = MagicMock()
    with patch("custom_components.svitgrid.command_poller._send_signed_ack", new=ack):
        await process_command(
            command={"commandId": "c1", "command": "remove_inverter", "payload": payload},
            api_client=AsyncMock(),
            api_key="k",
            trusted_public_keys_hex={},
            our_private_key=MagicMock(),
            our_signing_key_id="add-on-key",
            executor_version="1.0.0",
            keystore=None,
            hass=hass,
            entry=entry,
        )
    return hass, ack, order


async def test_the_inverter_goes_and_the_rest_stays():
    hass, ack, order = await _run([STICK, OTHER, DEYE], {"inverterId": "ha-a"})
    written = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert written == {"api_key": "k", "inverters": [OTHER, DEYE]}
    assert ack.await_args.kwargs["success"] is True
    assert order == ["ack", "write"], "the reload ends the poller, and the ack with it"
    hass.config_entries.async_reload.assert_called_once()


async def test_a_repeated_command_succeeds():
    hass, ack, _ = await _run([OTHER], {"inverterId": "ha-a"})
    hass.config_entries.async_update_entry.assert_not_called()
    assert ack.await_args.kwargs["success"] is True


async def test_the_last_inverter_stays():
    """An entry without inverters polls nothing, so it could not hear of a new one."""
    hass, ack, _ = await _run([STICK], {"inverterId": "ha-a"})
    hass.config_entries.async_update_entry.assert_not_called()
    assert ack.await_args.kwargs["success"] is False
    assert ack.await_args.kwargs["reason"] == "last_inverter"


@pytest.mark.parametrize("payload", [{"inverterId": "ha-c"}, {"inverterId": "ha-d"}, {}, None])
async def test_an_inverter_without_a_stick_is_left_as_it_was(payload):
    hass, ack, _ = await _run([STICK, DEYE, RELAY], payload)
    hass.config_entries.async_update_entry.assert_not_called()
    ack.assert_not_awaited()
