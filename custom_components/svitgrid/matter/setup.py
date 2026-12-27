"""Builds the Matter socket host for an entry."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .adapter import HaMatterAdapter
from .host import MatterHost

_STORE_VERSION = 1


async def async_start_matter_host(
    hass: HomeAssistant,
    entry_id: str,
    api_client: Any,
    api_key: str,
    *,
    cloud: bool = True,
) -> MatterHost:
    """Starts the host with the sockets it served before. The poll config then
    keeps the list current.

    With `cloud` False (a true island: the cloud copy is off), the host makes
    no cloud call: no readings, no setup code and no pairing result (R-40).
    A result that waits goes out when the cloud copy comes back on."""

    async def fetch_code(pairing_id: str) -> tuple[int, str | None]:
        if not cloud:
            raise ConnectionError("the cloud copy is off")
        return await api_client.get_matter_setup_code(api_key, pairing_id)

    async def post_result(pairing_id: str, result: dict[str, Any]) -> int:
        if not cloud:
            raise ConnectionError("the cloud copy is off")
        return await api_client.post_matter_pairing_result(api_key, pairing_id, result)

    async def post_readings(readings: list[dict[str, Any]]) -> None:
        if cloud:
            # The route is the same for every socket this integration serves.
            await api_client.post_tuya_readings(api_key, readings)

    host = MatterHost(
        store=Store(hass, _STORE_VERSION, f"svitgrid_matter_{entry_id}", private=True),
        adapter=HaMatterAdapter(hass),
        fetch_code=fetch_code,
        post_result=post_result,
        post_readings=post_readings,
    )
    await host.load()
    host.start()
    return host
