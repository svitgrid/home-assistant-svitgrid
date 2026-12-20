"""Builds the OCPP host for a cloud entry (svitgrid D-3732)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .contract import ipv4_valid
from .host import OcppHost

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION = 1


async def async_start_ocpp_host(
    hass: HomeAssistant,
    entry_id: str,
    api_client: Any,
    api_key: str,
    integration_version: str | None,
) -> OcppHost:
    """Starts the listener on port 8887 and the relay loop. Call it only for
    a cloud entry: a true island runs no OCPP (owner, 2026-12-17)."""

    async def post_relay(body: dict) -> int:
        return await api_client.post_ocpp_relay(api_key, body)

    async def post_ack(command_id: str, body: dict) -> int:
        return await api_client.ack_charger_command(api_key, command_id, body)

    host = OcppHost(
        post_relay=post_relay,
        post_ack=post_ack,
        executor_version=integration_version,
        store=Store(hass, _STORE_VERSION, f"svitgrid_ocpp_{entry_id}"),
    )
    await host.start()
    return host


def lan_ip_source(hass: HomeAssistant) -> Callable[[], Awaitable[str | None]]:
    """The address a charger on the LAN reaches Home Assistant at, for the
    poll's `X-Lan-Ip`: the source address Home Assistant's network
    integration picks. None when it has no IPv4 answer."""

    async def lan_ip() -> str | None:
        try:
            from homeassistant.components.network import async_get_source_ip

            ip = await async_get_source_ip(hass)
        except Exception:  # noqa: BLE001
            return None
        return ip if ipv4_valid(ip) else None

    return lan_ip
