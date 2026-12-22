"""Builds the Tuya socket host for an entry (svitgrid D-4127)."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .device import TuyaDevice
from .discovery import discover
from .host import TuyaHost

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION = 1


async def async_start_tuya_host(
    hass: HomeAssistant,
    entry_id: str,
    api_client: Any,
    api_key: str,
    *,
    cloud: bool = True,
) -> TuyaHost:
    """Starts the host with the sockets it served before. The poll config's
    `tuyaSockets` then keeps the list current. On an island the stored list
    and keys keep the sockets working with no cloud.

    With `cloud` False (a true island: the cloud copy is off), the host makes
    no cloud call: its readings stay in its own history for the app over the
    LAN, and it asks the cloud for no key (R-40, R-74). A socket that refuses
    its stored key then waits for the cloud copy to come back on."""

    async def fetch_key(smart_device_id: str) -> dict[str, Any] | None:
        if not cloud:
            return None
        status, body = await api_client.get_tuya_key(api_key, smart_device_id)
        return body if status == 200 else None

    async def post_readings(readings: list[dict[str, Any]]) -> None:
        if cloud:
            await api_client.post_tuya_readings(api_key, readings)

    async def connect(ip: str, device_id: str, local_key: str, version: str | None) -> Any:
        return await TuyaDevice.connect(ip, device_id, local_key, version, heartbeat_interval=10.0)

    async def find(device_id: str, wait: float) -> str | None:
        found = await discover(device_id, wait)
        return found.ip if found is not None else None

    host = TuyaHost(
        store=Store(hass, _STORE_VERSION, f"svitgrid_tuya_{entry_id}", private=True),
        fetch_key=fetch_key,
        post_readings=post_readings,
        connect=connect,
        discover=find,
        history_store=Store(hass, _STORE_VERSION, f"svitgrid_tuya_history_{entry_id}"),
        tz=hass.config.time_zone,
    )
    await host.load()
    host.start()
    return host
