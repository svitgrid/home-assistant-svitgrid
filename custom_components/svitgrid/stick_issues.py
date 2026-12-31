"""Repair notices for an inverter on a Wi-Fi stick: its stick was never chosen,
or an event's value was left on it (`pi30_leaving.py`).

An inverter without its stick is never read, and nothing else says so. A phone that pairs
over the LAN waits 30 s for the station, too short for a search and an answer,
so there the stick is always chosen afterwards.
"""

from __future__ import annotations

from collections.abc import Iterable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .bundled_presets import load_bundled_preset
from .const import DOMAIN
from .eybond_at.setup import EYBOND_PRESET_PROTOCOL, STICK_PN_MODELS, is_eybond_harvest


def without_stick(inverters: list[dict]) -> list[dict]:
    """The inverters that wait for a stick. Reads the bundled presets from disk."""
    collectors = [c for i in inverters if is_eybond_harvest(c := i.get("harvest_config"))]

    def waits(inverter: dict) -> bool:
        config = inverter.get("harvest_config")
        if is_eybond_harvest(config):
            if config.get("inverter_serial") or config.get("collector_pn"):
                return False
            # A lone Anenji needs no choice: the one connection is its own.
            return len(collectors) > 1 or config.get("model_id") in STICK_PN_MODELS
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


@callback
def async_value_left(
    hass: HomeAssistant,
    inverter_id: str,
    cmd_id: str,
    key: str,
    texts: dict,
    *,
    earlier: bool,
    bms: bool = False,
) -> None:
    """The owner had better set this value on the inverter: on the `earlier`
    one, when another inverter answers in its place. With `bms` the battery's
    BMS has the setting now, so there is nothing to set. One notice for each
    hold, so one that was ignored hides no other."""
    cause = "_earlier" if earlier else "_bms" if bms else ""
    ir.async_create_issue(
        hass,
        DOMAIN,
        _value_left_id(inverter_id, cmd_id, key),
        is_fixable=False,
        # Nobody finds it again after a restart.
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=f"value_left{cause}",
        translation_placeholders=texts,
    )


@callback
def async_bms_noted(
    hass: HomeAssistant, inverter_id: str, cmd_id: str, owed: Iterable[str], on_bms: Iterable[str]
) -> None:
    """A notice that is there says what is true now. Only a changed one is made
    again, under its id, so one that the owner ignored stays ignored."""
    issues = ir.async_get(hass)
    for key in owed:
        issue = issues.async_get_issue(DOMAIN, _value_left_id(inverter_id, cmd_id, key))
        if issue is None or issue.translation_key not in ("value_left", "value_left_bms"):
            continue
        bms = key in on_bms
        if bms != (issue.translation_key == "value_left_bms"):
            texts = issue.translation_placeholders or {}
            async_value_left(hass, inverter_id, cmd_id, key, texts, earlier=False, bms=bms)


@callback
def async_values_back(
    hass: HomeAssistant, inverter_id: str, cmd_id: str, keys: Iterable[str]
) -> None:
    for key in keys:
        ir.async_delete_issue(hass, DOMAIN, _value_left_id(inverter_id, cmd_id, key))


def _value_left_id(inverter_id: str, cmd_id: str, key: str) -> str:
    return f"value_left_{inverter_id}_{cmd_id}_{key}"
