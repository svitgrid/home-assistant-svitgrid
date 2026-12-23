"""A repair notice for an inverter whose Wi-Fi stick was never chosen.

Such an inverter is never read, and nothing else says so. A phone that pairs
over the LAN waits 30 s for the station, too short for a search and an answer,
so there the stick is always chosen afterwards.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .bundled_presets import load_bundled_preset
from .const import DOMAIN
from .eybond_at.pi30_reader import PI30_MODELS
from .eybond_at.setup import EYBOND_PRESET_PROTOCOL, is_eybond_harvest


def without_stick(inverters: list[dict]) -> list[dict]:
    """The inverters that wait for a stick. Reads the bundled presets from disk."""
    collectors = [c for i in inverters if is_eybond_harvest(c := i.get("harvest_config"))]

    def waits(inverter: dict) -> bool:
        config = inverter.get("harvest_config")
        if is_eybond_harvest(config):
            if config.get("inverter_serial") or config.get("collector_pn"):
                return False
            # A lone Anenji needs no choice: the one connection is its own.
            return len(collectors) > 1 or config.get("model_id") in PI30_MODELS
        if config or inverter.get("entity_map") or not inverter.get("preset_id"):
            return False
        preset = load_bundled_preset(inverter["preset_id"])
        return bool(preset) and preset.get("protocolId") == EYBOND_PRESET_PROTOCOL

    return [i for i in inverters if waits(i)]


async def async_update(hass: HomeAssistant, entry: ConfigEntry, inverters: list[dict]) -> None:
    waiting = await hass.async_add_executor_job(without_stick, inverters)
    async_clear(hass, entry)
    for inverter in waiting:
        known = [str(inverter[k]) for k in ("brand", "model") if inverter.get(k)]
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"stick_not_chosen_{entry.entry_id}_{inverter['inverter_id']}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="stick_not_chosen",
            translation_placeholders={"inverter": " ".join(known) or inverter["inverter_id"]},
            learn_more_url=f"homeassistant://config/integrations/integration/{DOMAIN}",
        )


@callback
def async_clear(hass: HomeAssistant, entry: ConfigEntry) -> None:
    prefix = f"stick_not_chosen_{entry.entry_id}_"
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
            ir.async_delete_issue(hass, DOMAIN, issue_id)
