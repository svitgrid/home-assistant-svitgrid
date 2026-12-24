"""The port that the Wi-Fi sticks dial has room for one hub.

The owner can delete a station and pair Home Assistant again at once. The old
entry hears of it at its next poll, so the new one finds the port in use and
runs without a hub (svitgrid D-3743).
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .eybond_at.setup import is_eybond_harvest
from .lifecycle import DEPROVISIONED

_SET_UP = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)


async def async_pass_on(hass: HomeAssistant, gone: ConfigEntry) -> None:
    """The station of `gone` was deleted and its hub has stopped. Reload each
    entry that has a stick and no hub. Run it as a task: it waits for a setup."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == gone.entry_id or entry.state not in _SET_UP:
            continue
        async with entry.setup_lock:
            pass  # a setup that runs may still find the port in use
        if _waits_for_a_hub(hass, entry):
            hass.config_entries.async_schedule_reload(entry.entry_id)


def _waits_for_a_hub(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    state = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if entry.state is not ConfigEntryState.LOADED or not isinstance(state, dict):
        return False
    lifecycle = state.get("lifecycle")
    if lifecycle is None or lifecycle.state == DEPROVISIONED or state.get("eybond_hub"):
        return False
    if state.get("sticks_closed"):
        return False
    inverters = entry.data.get("inverters") or []
    return any(is_eybond_harvest(inverter.get("harvest_config")) for inverter in inverters)
