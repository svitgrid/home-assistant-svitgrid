"""Svitgrid config flow.

Two top-level branches:
  - "pair"   — preset-driven path (mobile picks brand from haPresets);
               same as Phase 1+2.
  - "manual" — user picks "I don't see my inverter" on mobile and
               collects brand/model/phases + per-field HA entities here.
               Manual flow always ends in the same pair step (show code →
               poll → finalize), with the collected metadata submitted
               in the /finalize body's `inverter:` field.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from secrets import token_hex
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.http import current_request
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
)

from . import local_pairing, pi30_leaving
from .api_client import AddInverterRefused, SvitgridApiClient, async_integration_version
from .bundled_presets import list_bundled_presets, load_bundled_preset
from .const import (
    CONF_LOCAL_ONLY,
    DEFAULT_API_BASE,
    DOMAIN,
    LOCAL_PAIRING_GRANT,
    MAPPABLE_FIELDS,
    PAIRING_MAX_POLL_DURATION_S,
    PAIRING_POLL_INTERVAL_S,
)
from .eybond_at.hub import DEFAULT_ANNOUNCE_TARGET, default_local_ip
from .eybond_at.pi30_identity import EVO_SIZES
from .eybond_at.pi30_reader import PI30_MODELS
from .eybond_at.setup import (
    EYBOND_PRESET_PROTOCOL,
    EYBOND_PROTOCOL,
    STICK_PN_MODELS,
    DiscoveredCollector,
    DiscoveredStick,
    Misfit,
    announce_targets,
    build_manual_config,
    discover_collectors,
    is_eybond_harvest,
    lan_ip_from_host_header,
    looks_like_container_address,
    needs_inverter_ip,
    network_screen,
    subnet_announce_targets,
    with_shared_listener,
)
from .http_views import ensure_hello_view
from .inverter_entry import harvest_config_from_api, inverters_from_finalize
from .keystore import SvitgridKeystore
from .pairing_client import (
    PairingClaimed,
    PairingClient,
    PairingError,
    PairingExpired,
    PairingPending,
    PairingRefused,
)
from .settings_read_plan import CLOUD_STICK_MODELS
from .settings_sync import _cloud_ingest_enabled
from .signing import generate_keypair, serialize_private_key
from .stick_number import stick_number

_LOGGER = logging.getLogger(__name__)

# Every Svitgrid reading field the publisher knows about, sourced from the
# single canonical list in const.py so the manual pairing form and the options
# (edit) form share one definition. Manual mode offers an EntitySelector per
# field; the user may leave any blank. At least one must be set (validated at
# form submit in async_step_manual_entities).
_MANUAL_FIELDS = tuple(MAPPABLE_FIELDS)

# What the owner is told when the network works and nothing fits, by the
# `Misfit.reason`.
_MISFIT_STEPS = {
    "battery": "eybond_wrong_battery",
    "size": "eybond_wrong_size",
    "family": "eybond_wrong_stick",
    "no_pn": "eybond_no_pn",
    "unknown": "eybond_unknown",
}


def _preset_name(preset: dict) -> str | None:
    return " ".join(str(preset[k]) for k in ("brand", "model") if preset.get(k)) or None


async def _versions(hass, refusal: dict) -> dict[str, str]:
    """The placeholders of `addon_too_old`."""
    return {
        "minimum": str(refusal.get("minAddonVersion") or "?"),
        "installed": await async_integration_version(hass) or "?",
    }


def _kilowatts(name: str, model_id: str | None) -> dict[str, str]:
    """The size of an Anern in two placeholders: a language has its own
    decimal separator, and the text puts it between them."""
    _volts, watts = EVO_SIZES.get(model_id or "", (0, 0))
    kw, tenth = divmod(watts // 100, 10)
    return {f"{name}_kw": str(kw), f"{name}_tenth": str(tenth)}


def _collector_presets() -> list[dict]:
    """The bundled presets read through a collector. Reads the disk."""
    presets = (load_bundled_preset(item["id"]) for item in list_bundled_presets())
    return [p for p in presets if p and p.get("protocolId") == EYBOND_PRESET_PROTOCOL]


def _anern_model(typed: str | None) -> str | None:
    """The Anern EVO or SPI that a typed model id names, or None. It tells no
    serial, so it is found by its stick alone."""
    model = (typed or "").strip().casefold()
    return model if model in STICK_PN_MODELS else None


def _warn_of_unchecked_size(model_id: str, stick: DiscoveredStick | None) -> None:
    """The owner gets the stick all the same: many a good one does not tell."""
    if stick is None or stick.model is None:
        _LOGGER.warning(
            "%s was chosen without a check of its size: the inverter told none that is known. "
            "If its settings stay empty, look at the model on its label",
            model_id,
        )


class EybondCollectorSteps:
    """The two EyBond onboarding steps, shared by BOTH flows.

    A new household goes through the config flow and a second inverter goes
    through the options flow. Both need to pick a collector, and both need the
    network form when Home Assistant cannot be reached. Duplicating them would
    guarantee they drift -- and the initial flow is the one every new user
    meets, so a gap there is the expensive one.

    Subclasses supply three things:
      `_eybond_exclude_serials()` -- serials and stick PNs already configured,
          hidden from the picker so adding the second inverter is unambiguous.
      `_eybond_running_hub()` -- the hub already serving, if any. Discovery
          MUST reuse it: a second listener collides on the port, and its
          broadcast would yank working collectors onto a listener about to be
          torn down.
      `_eybond_finish(harvest_config)` -- what to do with the result.
    """

    _eybond_network: dict[str, str] | None = None
    _eybond_discovery_failed: bool = False
    # The Host header the derivation refused, kept so the form can explain
    # WHICH dead end this is rather than showing one message for all of them.
    _eybond_refused_host: str | None = None
    # What the inverter being added is called, for the texts.
    _eybond_name: str | None = None
    # The preset of the Anern that the owner typed over another preset.
    _eybond_typed: dict | None = None
    # Picked earlier in this flow, for another inverter of the same claim.
    _eybond_taken: tuple[str, ...] = ()
    # The number that the picked stick told, for the cloud.
    _eybond_picked: dict[str, str] = {}
    _eybond_search_task: asyncio.Task | None = None
    _eybond_search_shown: bool = False
    _eybond_found: list[DiscoveredCollector] | list[DiscoveredStick] | None = None
    _eybond_misfit: Misfit | None = None
    # Listed by an earlier search for the same inverter.
    _eybond_seen: frozenset[str] = frozenset()

    def _eybond_configs(self) -> list[dict]:
        """What is stored for the collectors that are set up already."""
        return []

    def _eybond_exclude_serials(self) -> set[str]:
        return set(self._eybond_taken)

    def _eybond_may_finish_later(self) -> bool:
        """Whether the flow has something to finish without this collector."""
        return False

    def _eybond_may_keep(self) -> bool:
        """Whether the inverter has a collector already, and may keep it."""
        return False

    def _eybond_known_model_id(self) -> str | None:
        """A model id already collected earlier in this flow, if any.

        The config flow asks for it on the connection form; the options flow
        has no earlier step, so it asks in the picker. Asking twice and then
        discarding the first answer is the kind of small wrongness that makes
        a user distrust the rest of the form.
        """
        return None

    def _eybond_choose(self, preset: dict) -> None:
        """The owner named the model of `preset` in the picker."""
        raise NotImplementedError

    def _eybond_running_hub(self):
        return None

    async def _eybond_finish(self, harvest_config: dict | None) -> FlowResult:
        raise NotImplementedError

    def _derive_network(self) -> dict | None:
        """Answer the Network settings form from the browser's own request.

        Returns None when it cannot be answered honestly -- browsing on the
        Home Assistant host itself (`Host: localhost`), through a proxy, or
        over a VPN. A wrong address here fails SILENTLY: the announce goes
        out, no collector dials back, and there is no error anywhere. So the
        form stays as the fallback rather than being replaced by a guess.
        """
        request = current_request.get()
        if request is None:
            # No HTTP request in context -- a flow resumed from a background
            # task. Nothing to read.
            _LOGGER.debug(
                "eybond: cannot derive the network settings -- no HTTP request "
                "in context (flow resumed outside a browser request)"
            )
            return None
        host = request.headers.get("Host")
        lan_ip = lan_ip_from_host_header(host)
        if not lan_ip:
            self._eybond_refused_host = host
            # Says WHICH input was refused. Without the value, "we asked you
            # again" and "we could not read it" look identical from a log, and
            # they need opposite fixes.
            _LOGGER.debug(
                "eybond: cannot derive the network settings -- Host header %r "
                "is not a usable LAN address (hostname, loopback, container, "
                "CGNAT or non-RFC1918)",
                host,
            )
            return None
        targets = subnet_announce_targets(lan_ip)
        if not targets:
            _LOGGER.debug(
                "eybond: derived %s from the Host header but could not build "
                "a /24 target list from it",
                lan_ip,
            )
            return None
        _LOGGER.debug(
            "eybond: derived Home Assistant address %s from the request; announcing across its /24",
            lan_ip,
        )
        # announce_target takes a comma-separated list, so this is the
        # broadcast the container cannot send, done one address at a time.
        return {"advertised_ip": lan_ip, "announce_target": targets}

    def _eybond_own_address(self) -> str | None:
        """The address of Home Assistant to store, or None to read it each time.

        Outside a container it can be read, and a stored one is wrong after the
        router gives Home Assistant another. So the present one is not stored,
        and a station that does without one never gets one: every stick is told
        the same address, and the others work with the present one.
        """
        configs = self._eybond_configs()
        typed = (self._eybond_network or {}).get("advertised_ip")
        stored = configs[0].get("advertised_ip") if configs else None
        present = default_local_ip()
        if looks_like_container_address(present):
            return typed or stored
        if configs and not stored:
            return None
        address = typed or stored
        return None if address == present else address

    def _eybond_searched_listener(self) -> dict[str, str]:
        """The listener for one search: what the owner typed is announced, also
        when it is not stored."""
        typed = (self._eybond_network or {}).get("advertised_ip")
        return self._eybond_listener() | ({"advertised_ip": typed} if typed else {})

    def _eybond_listener(self) -> dict[str, str]:
        """Where the search looks and what it announces. It is stored so too,
        for every collector: they share one listener."""
        stored = next(iter(self._eybond_configs()), {})
        network = self._eybond_network or {}
        advertised = self._eybond_own_address()
        targets = announce_targets(
            stored.get("announce_target"),
            network.get("announce_target"),
            advertised_ip=advertised,
            container=looks_like_container_address(default_local_ip()),
        )
        listener = {"advertised_ip": advertised, "announce_target": targets}
        # What needs no setting keeps none.
        return {k: v for k, v in listener.items() if v and v != DEFAULT_ANNOUNCE_TARGET}

    async def async_step_eybond_network(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the addresses discovery needs, and say what to fix.

        Reached either because Home Assistant reports a container-internal
        address, or because discovery found nothing at all, or because the
        owner chose it. The text differs accordingly -- see `network_screen`.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            advertised = (user_input.get("advertised_ip") or "").strip()
            collector = (user_input.get("collector_ip") or "").strip()
            if not advertised:
                errors["advertised_ip"] = "required"
            if not collector:
                errors["collector_ip"] = "required"
            if not errors:
                known = (self._eybond_network or {}).get("announce_target")
                self._eybond_network = {
                    "advertised_ip": advertised,
                    "announce_target": ",".join(filter(None, (known, collector))),
                }
                # Cleared so a second empty result returns here with the
                # addresses just given, rather than looping silently.
                self._eybond_discovery_failed = False
                return await self.async_step_eybond_collector()

        step_id, placeholders = network_screen(
            default_local_ip(),
            failed=self._eybond_discovery_failed,
            announced_from=(self._eybond_network or {}).get("advertised_ip"),
            refused_host=self._eybond_refused_host,
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required("advertised_ip"): TextSelector(TextSelectorConfig()),
                    vol.Required("collector_ip"): TextSelector(TextSelectorConfig()),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    # One form, with a text for each way to get here.
    async_step_eybond_network_container = async_step_eybond_network
    async_step_eybond_network_localhost = async_step_eybond_network
    async_step_eybond_network_silent = async_step_eybond_network
    async_step_eybond_network_unheard = async_step_eybond_network

    async def async_step_eybond_collector(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick which physical inverter this is, from what is on the network.

        The collector reports its own serial (register 186) and how it is
        wired (register 300), so the user picks from a list instead of typing
        an address they do not have.
        """
        errors: dict[str, str] = {}

        # A container-internal address means the announce cannot reach any
        # collector, so the scan below cannot work. Before asking the user to
        # fix it by hand, try to answer both questions ourselves -- they are
        # sitting IN Home Assistant, in a browser, having already typed the
        # address the form is about to ask for.
        #
        # A running hub announces from an address that is settled already.
        if (
            self._eybond_network is None
            and self._eybond_running_hub() is None
            and looks_like_container_address(default_local_ip())
        ):
            self._eybond_network = self._derive_network()
            if self._eybond_network is None:
                return await self.async_step_eybond_network()
        # Still None on host networking, and that is correct: broadcast
        # reaches the LAN there, so there is nothing to derive and nothing to
        # ask. Routing here unconditionally would put every healthy install
        # through a form it does not need.
        known_model = self._eybond_known_model_id()
        # A PI30 inverter or an SPI tells no serial, so its stick is picked instead.
        field = "collector_pn" if known_model in STICK_PN_MODELS else "inverter_serial"
        listed = {getattr(c, "pn", None) or c.serial for c in self._eybond_found or ()}
        if user_input is not None and (other := user_input.get("other")):
            self._eybond_seen |= listed
            self._eybond_found = None
            return await getattr(self, f"async_step_eybond_{other}")()
        typed = None if known_model or user_input is None else user_input.get("model_id")
        if anern := _anern_model(typed):
            # This list has the inverters that tell a serial, so a pick from it
            # is another inverter. Look for the stick of this one.
            presets = await self.hass.async_add_executor_job(_collector_presets)
            self._eybond_typed = next(p for p in presets if p.get("modelId") == anern)
            self._eybond_choose(self._eybond_typed)
            self._eybond_found = None
            self._eybond_seen = frozenset()
            return await self.async_step_eybond_collector()
        if user_input is not None:
            picked = user_input.get(field)
            if not picked:
                errors["base"] = "no_collector_selected"
            elif not known_model and not (user_input.get("model_id") or "").strip():
                errors["model_id"] = "required"
            else:
                told = "collectorPn" if field == "collector_pn" else "collectorSerial"
                self._eybond_picked = stick_number(told, picked) if picked in listed else {}
                if known_model in PI30_MODELS:
                    sticks = {s.pn: s for s in self._eybond_found or ()}
                    _warn_of_unchecked_size(known_model, sticks.get(picked))
                self._eybond_found = None
                self._eybond_seen = frozenset()
                self._eybond_taken = (*self._eybond_taken, picked)
                return await self._eybond_finish(
                    build_manual_config(
                        {
                            "model_id": known_model or user_input.get("model_id", ""),
                            field: picked,
                            **self._eybond_listener(),
                        }
                    )
                )

        if not self._eybond_found:
            return await self.async_step_eybond_search()

        schema: dict = {
            vol.Optional(field): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        {"value": getattr(c, "pn", None) or c.serial, "label": c.label}
                        for c in self._eybond_found
                    ],
                ),
            ),
        }
        # Only when nothing earlier in the flow already answered it. Filling
        # the value while still SHOWING a required field is not "not asking":
        # the user picked their model in the app and is then made to type it
        # again, which reads as the form having ignored them.
        if not known_model:
            # From the list, the cloud learns the model too. A typed id is for a
            # model that has no preset.
            presets = await self.hass.async_add_executor_job(_collector_presets)
            models: dict[str, str] = {}
            for preset in presets:
                if (model := preset.get("modelId")) and model not in STICK_PN_MODELS:
                    models.setdefault(model, _preset_name(preset) or model)
            schema[vol.Optional("model_id")] = SelectSelector(
                SelectSelectorConfig(
                    options=[{"value": k, "label": v} for k, v in models.items()],
                    custom_value=True,
                )
            )
        others = [option.removeprefix("eybond_") for option in self._eybond_other_ways()]
        schema[vol.Optional("other")] = SelectSelector(
            SelectSelectorConfig(options=others, translation_key="eybond_other")
        )
        return self.async_show_form(
            step_id="eybond_collector",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders=self._eybond_placeholders(),
        )

    def _eybond_placeholders(self) -> dict[str, str]:
        misfit = self._eybond_misfit
        volts = misfit.battery_volts if misfit else None
        return {
            "inverter": self._eybond_name or self._eybond_known_model_id() or "SmartESS",
            "stick": misfit.stick if misfit else "",
            "battery": f"{volts:g}" if volts else "",
            # What the inverter behind the stick is, and what the owner chose.
            **_kilowatts("is", misfit.model if misfit else None),
            **_kilowatts("not", self._eybond_known_model_id()),
        }

    async def _eybond_search(self) -> None:
        misfits: list[Misfit] = []
        try:
            self._eybond_found = await discover_collectors(
                self.hass,
                running_hub=self._eybond_running_hub(),
                harvest_config={"protocol": EYBOND_PROTOCOL, **self._eybond_searched_listener()},
                exclude=self._eybond_exclude_serials(),
                model_id=self._eybond_known_model_id(),
                misfits_out=misfits,
                seen=set(self._eybond_seen),
                port=pi30_leaving.stick_port(self.hass),
            )
        except Exception:  # noqa: BLE001 -- discovery must not abort the flow
            _LOGGER.exception("EyBond discovery failed")
            self._eybond_found = []
        self._eybond_misfit = misfits[0] if misfits else None

    async def async_step_eybond_search(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Look for the collector, and show that it takes a while."""
        if self._eybond_search_task is None:
            self._eybond_search_shown = False
            # Home Assistant cancels it when the owner closes the dialog.
            self._eybond_search_task = self.hass.async_create_task(self._eybond_search())
        if not self._eybond_search_task.done():
            self._eybond_search_shown = True
            return self.async_show_progress(
                step_id="eybond_search",
                progress_action="eybond_search",
                progress_task=self._eybond_search_task,
                description_placeholders=self._eybond_placeholders(),
            )
        self._eybond_search_task = None
        step = self._eybond_step_after_search()
        if self._eybond_search_shown:
            return self.async_show_progress_done(next_step_id=step)
        return await getattr(self, f"async_step_{step}")()

    def _eybond_step_after_search(self) -> str:
        if self._eybond_found:
            return "eybond_collector"
        if self._eybond_misfit is not None:
            # A stick came to us, so the network is not what to look at.
            return _MISFIT_STEPS[self._eybond_misfit.reason]
        if self._eybond_running_hub() is not None or self._eybond_taken:
            # The addresses serve another inverter already.
            return "eybond_nothing"
        # A dead end helps nobody. Every cause -- a NAT'd virtual machine,
        # a host-only adapter, a VLAN without broadcast, a port already in
        # use, an inverter switched off -- looks the same from here, so
        # react to the outcome and say what to check.
        self._eybond_discovery_failed = True
        if self._eybond_may_finish_later() or self._eybond_may_keep():
            # A form has no way out, and the pairing code is spent by now.
            return "eybond_nothing"
        return "eybond_network"

    def _eybond_other_ways(self) -> list[str]:
        """What the owner can do when their stick is not on the list."""
        ways = ["eybond_search_again", "eybond_network"]
        if self._eybond_may_finish_later():
            ways.append("eybond_later")
        if self._eybond_may_keep():
            ways.append("eybond_keep")
        return ways

    def _eybond_nothing_fits(self, step_id: str) -> FlowResult:
        return self.async_show_menu(
            step_id=step_id,
            menu_options=self._eybond_other_ways(),
            description_placeholders=self._eybond_placeholders(),
        )

    async def async_step_eybond_wrong_battery(self, user_input=None) -> FlowResult:
        return self._eybond_nothing_fits("eybond_wrong_battery")

    async def async_step_eybond_wrong_size(self, user_input=None) -> FlowResult:
        return self._eybond_nothing_fits("eybond_wrong_size")

    async def async_step_eybond_wrong_stick(self, user_input=None) -> FlowResult:
        return self._eybond_nothing_fits("eybond_wrong_stick")

    async def async_step_eybond_no_pn(self, user_input=None) -> FlowResult:
        return self._eybond_nothing_fits("eybond_no_pn")

    async def async_step_eybond_unknown(self, user_input=None) -> FlowResult:
        return self._eybond_nothing_fits("eybond_unknown")

    async def async_step_eybond_nothing(self, user_input=None) -> FlowResult:
        return self._eybond_nothing_fits("eybond_nothing")

    async def async_step_eybond_search_again(self, user_input=None) -> FlowResult:
        return await self.async_step_eybond_collector()

    async def async_step_eybond_later(self, user_input=None) -> FlowResult:
        """Finish now. The options flow's "Edit an inverter" finds it later."""
        self._eybond_seen = frozenset()
        return await self._eybond_finish(None)

    async def async_step_eybond_keep(self, user_input=None) -> FlowResult:
        raise NotImplementedError


class SvitgridConfigFlow(EybondCollectorSteps, config_entries.ConfigFlow, domain=DOMAIN):
    """Svitgrid setup."""

    VERSION = 2
    MINOR_VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> SvitgridOptionsFlow:
        """Expose the 'Configure' button so users can edit sensor mappings."""
        return SvitgridOptionsFlow(config_entry)

    def __init__(self) -> None:
        self._secret: str | None = None
        self._code: str | None = None
        self._private_key = None  # ec.EllipticCurvePrivateKey
        self._public_key_hex: str | None = None
        self._signing_key_id: str | None = None
        self._pair_task: asyncio.Task | None = None
        self._final_payload: dict[str, Any] | None = None
        # True once a `no_buildable_inverter` refusal has restarted pairing in
        # this flow. It picks the progress text (the second code needs to say
        # why it exists) and it caps the recovery at one attempt: a second
        # refusal means the phone is still sending no profile, so a third code
        # would be refused too.
        self._restarted_after_refusal = False
        # Manual-mode state. Stays None in preset (pair) mode; populated
        # by async_step_manual_meta → async_step_manual_entities and
        # submitted in /finalize's body when the pair completes.
        self._manual_inverter: dict[str, Any] | None = None
        # Direct-Modbus harvest spec (SP-B). Stays None in preset / HA-only
        # paths; populated by async_step_harvest_config and threaded into the
        # created inverter dict at finalize so the direct harvester (Task 11)
        # can find it. SP-D will replace manual entry with a phone handoff.
        self._harvest_config: dict[str, Any] | None = None
        # Island-mode (SP2): the PairingClient instance and the claimed status
        # are stored so async_step_pair_finalize can read the app-provided
        # island key from PairingClaimed.island_key (pivot: app generates it).
        self._pairing_client: PairingClient | None = None
        self._claimed_status: PairingClaimed | None = None
        # The app-provided island key (set during island pairings only). Stored
        # as instance state so async_create_entry can include it in entry.data
        # even though the variable is local to the finalize block above.
        self._island_key: str | None = None
        # The code on offer, claimable by the cloud or by pair-local on the
        # LAN, whichever is first (local_pairing.PendingPairing).
        self._local_session: local_pairing.PendingPairing | None = None
        # Set when pair-local won: pair_finalize builds a local-only entry
        # from it instead of calling the cloud's /finalize.
        self._lan_claim: local_pairing.LanClaim | None = None
        self._local_entry_created = False
        self._station_made = False
        # The cloud /status poll, which outlives each waiting task, and the
        # instant the pairing window closes.
        self._cloud_task: asyncio.Task | None = None
        self._pair_deadline: float | None = None
        # The LAN claim the approval question named, so Approve grants
        # exactly that one.
        self._shown_candidate: local_pairing.LanClaim | None = None
        # The cloud claim the approval question asked about, likewise.
        self._shown_cloud_claim: PairingClaimed | None = None
        # The claim the owner approved. Only its phone key may be trusted.
        self._approved_cloud_claim: PairingClaimed | None = None
        # Why the claim task ended without a claim, for async_step_pair_aborted.
        self._pair_abort_reason: str | None = None
        # Set when this Home Assistant already has a station: the pairing then
        # adds a phone to that entry instead of creating one (owner,
        # 2026-10-14), and never calls the cloud.
        self._add_to_entry_id: str | None = None
        self._eybond_picks = {}

    # ── EyBond hooks (see EybondCollectorSteps) ──────────────────────────
    _eybond_model_id: str | None = None
    # Which inverter of the claim the collector steps are about, and what they
    # gave for each: a harvest config, or None for "later".
    _eybond_index: int = 0
    _eybond_picks: dict[int, dict | None]

    def _eybond_may_finish_later(self) -> bool:
        return self._final_payload is not None

    def _eybond_known_model_id(self) -> str | None:
        return self._eybond_model_id

    def _eybond_choose(self, preset: dict) -> None:
        self._eybond_model_id = preset["modelId"]
        self._eybond_name = _preset_name(preset)

    def _eybond_running_hub(self):
        """A hub from an already-loaded entry, if this is not the first one.

        Discovery must never open a second listener while one is serving: it
        collides on the port, and its broadcast would pull working collectors
        onto a listener about to be torn down.
        """
        for state in (self.hass.data.get(DOMAIN) or {}).values():
            if isinstance(state, dict) and state.get("eybond_hub") is not None:
                return state["eybond_hub"]
        return None

    def _eybond_configs(self) -> list[dict]:
        return [config for config in self._eybond_picks.values() if config]

    async def _eybond_finish(self, harvest_config: dict | None) -> FlowResult:
        self._eybond_picks[self._eybond_index] = harvest_config
        if self._eybond_index == 0:
            self._harvest_config = harvest_config
        if harvest_config is not None and self._eybond_typed is not None:
            self._name_in_payload(self._eybond_index, self._eybond_typed)
        if self._final_payload is not None:
            # Recommended path: pairing already finished, and the collector
            # questions came after it. Re-entering finalize skips the finalize
            # call (it is guarded on _final_payload), asks about the next
            # inverter of the claim, and then creates the entry.
            return await self.async_step_pair_finalize()
        return await self.async_step_pair()

    def _name_in_payload(self, index: int, preset: dict) -> None:
        """/finalize made the inverter before the owner typed what it is."""
        if self._final_payload is None:
            return
        facts = {k: preset[k] for k in ("brand", "model", "pvStrings")} | {"presetId": preset["id"]}
        described = list(self._final_payload.get("inverters") or [])
        if described:
            described[index] = {**described[index], **facts}
        first = facts if index == 0 else {}
        self._final_payload = {**self._final_payload, **first, "inverters": described}

    async def _next_collector(self, inverters: list[dict[str, Any]]) -> bool:
        """Turn the collector steps to the next inverter that needs one."""
        for index, inverter in enumerate(inverters):
            if index in self._eybond_picks:
                continue
            if self._harvest_config is not None if index == 0 else inverter.get("harvest_config"):
                continue
            # A manual pairing carries no preset, and asking the API for None
            # would 404 -- so the short-circuit here is load-bearing.
            preset_id = inverter.get("preset_id")
            preset = await self._collector_preset(preset_id) if preset_id else None
            if preset is None:
                continue
            self._eybond_index = index
            # The preset's OWN modelId -- a reading-core catalogue key.
            # Slugging the preset document id instead produced
            # `anenji_anj_6200_smartess_v1`, which matches nothing. None
            # when the preset names no model (the "model not listed"
            # fallback), and then the picker asks, which is honest.
            self._eybond_model_id = preset.get("modelId")
            self._eybond_name = _preset_name(preset)
            self._eybond_typed = None
            return True
        return False

    async def _collector_preset(self, preset_id: str) -> dict | None:
        """The preset, when it describes an inverter read via its own collector.

        Returns the whole document rather than a yes/no: the caller also
        needs its `modelId`, and fetching it twice for two answers invites
        the two from drifting apart.

        The mobile app chose the preset, and the preset is the only thing that
        knows: /finalize does not report the protocol, and the cloud cannot
        derive it either -- an EyBond harvest config never leaves this machine.

        Fail-open on any lookup failure, to the bundled copy. Pairing has
        already succeeded server-side by this point, so refusing to finish here
        would strand the household with an edge device and an inverter it has no
        integration for -- recoverable only by deleting records the user cannot
        see.
        """
        try:
            session = aiohttp_client.async_get_clientsession(self.hass)
            preset = await SvitgridApiClient(session, api_base=DEFAULT_API_BASE).get_preset(
                preset_id
            )
        except Exception:  # noqa: BLE001 -- see fail-open note above
            _LOGGER.exception("preset lookup failed for %s; using the bundled copy", preset_id)
            preset = None
        if not preset:
            preset = await self.hass.async_add_executor_job(load_bundled_preset, preset_id)
        if not preset or preset.get("protocolId") != EYBOND_PRESET_PROTOCOL:
            return None
        return preset

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """First step — go straight to pairing with the Svitgrid mobile app.

        Pairing is the only setup offered (decided 2026-09-14). The manual and
        direct-harvest steps stay below so existing installs and the options
        flow keep working; they are hidden from this entry point, not removed.
        A menu with a single option would only add a click.
        """
        # Opening this flow is the first moment Home Assistant loads us on an
        # install that has never paired — and the moment the Svitgrid app is
        # scanning the network for exactly this box. Registering the hello
        # view here is what lets it find us, and what lets it prefill the
        # pairing code the next step puts on screen.
        ensure_hello_view(self.hass)
        result = await self.async_step_pair()
        # `async_configure` follows a progress-done result into its next step,
        # but `async_init` returns it as-is. When the claim poll has already
        # finished by the time pair returns, continue here, as the menu path
        # through `async_configure` used to.
        if result["type"] == FlowResultType.SHOW_PROGRESS_DONE:
            # A progress-done result names its next step in `step_id`.
            return await getattr(self, f"async_step_{result['step_id']}")()
        return result

    # ─── Manual branch (Phase 2A M3–M7) ──────────────────────────────────

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Manual entry point: collect inverter metadata first."""
        return await self.async_step_manual_meta()

    async def async_step_manual_meta(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Manual step 1 of 2: brand / model / phases / battery / pv-strings."""
        if user_input is not None:
            self._manual_inverter = {
                "brand": user_input["brand"].strip(),
                "model": user_input["model"].strip(),
                "phases": int(user_input["phases"]),
                "hasBattery": bool(user_input["has_battery"]),
                "pvStrings": int(user_input["pv_strings"]),
                "entityMap": {},  # filled in next step
                "commands": [],  # read-only in manual mode
            }
            return await self.async_step_manual_entities()

        schema = vol.Schema(
            {
                vol.Required("brand"): TextSelector(TextSelectorConfig()),
                vol.Required("model"): TextSelector(TextSelectorConfig()),
                vol.Required("phases", default=3): SelectSelector(
                    SelectSelectorConfig(options=["1", "2", "3"]),
                ),
                vol.Required("has_battery", default=True): BooleanSelector(),
                vol.Required("pv_strings", default=2): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=8,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                    ),
                ),
            }
        )
        return self.async_show_form(step_id="manual_meta", data_schema=schema)

    async def async_step_manual_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manual step 2 of 2: pick HA entity per Svitgrid field.

        At least one entity must be chosen — otherwise the publisher has
        nothing to send and the dashboard is permanently empty."""
        errors: dict[str, str] = {}
        if user_input is not None:
            entity_map = {field: eid for field, eid in user_input.items() if eid}
            if not entity_map:
                errors["base"] = "no_entities_selected"
            else:
                assert self._manual_inverter is not None
                self._manual_inverter["entityMap"] = entity_map
                # Hand off to the existing pair flow — same code-display +
                # poll-for-claim path as the preset branch.
                return await self.async_step_pair()

        # Build the form: one EntitySelector per supported Svitgrid field.
        # Defaults: empty (no entity selected).
        schema_dict: dict[Any, Any] = {}
        for field, _label in _MANUAL_FIELDS:
            schema_dict[vol.Optional(field)] = EntitySelector(
                EntitySelectorConfig(domain="sensor"),
            )
        return self.async_show_form(
            step_id="manual_entities",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
        )

    # ─── Direct-Modbus harvest config (SP-B) ───────────────────────────

    async def async_step_harvest_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Collect the direct-Modbus harvest spec for the inverter being set up.

        Stores a snake_case `harvest_config` dict onto ``self._harvest_config``
        and proceeds to the existing pair flow, which finalizes and threads the
        spec into the created inverter dict. Validation: `ip` is required and
        `logger_serial` is required for the Solarman V5 protocol (the data
        logger serial is part of the V5 frame); modbus_tcp needs no serial.
        SP-D will replace this manual entry with a phone handoff.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            protocol = user_input.get("protocol", "solarman_v5")
            ip = (user_input.get("ip") or "").strip()
            model_id = (user_input.get("model_id") or "").strip()
            logger_serial = (user_input.get("logger_serial") or "").strip()
            if anern := _anern_model(model_id):
                protocol, model_id = EYBOND_PROTOCOL, anern

            # An EyBond/SmartESS collector DIALS US, so there is no address to
            # dial and no IP to ask for. Requiring one would make the form
            # unanswerable for a device that works perfectly.
            if needs_inverter_ip(protocol) and not ip:
                errors["ip"] = "required"
            if not model_id:
                errors["model_id"] = "required"
            if protocol == "solarman_v5" and not logger_serial:
                errors["logger_serial"] = "logger_serial_required"

            if not errors and protocol == EYBOND_PROTOCOL:
                # The collector dials US, so there is nothing to type: pick it
                # from the network instead. Same steps the options flow uses.
                # model_id was collected above, so the picker does not re-ask.
                self._eybond_model_id = model_id
                return await self.async_step_eybond_collector()

            if not errors:
                self._harvest_config = {
                    "protocol": protocol,
                    "ip": ip,
                    "port": int(user_input.get("port", 8899)),
                    "slave_id": int(user_input.get("slave_id", 1)),
                    "model_id": model_id,
                    "logger_serial": logger_serial or None,
                }
                # Hand off to the existing pair flow — same code-display +
                # poll-for-claim + finalize path as the preset / manual branch.
                return await self.async_step_pair()

        schema = vol.Schema(
            {
                vol.Required("protocol", default="solarman_v5"): SelectSelector(
                    SelectSelectorConfig(options=["solarman_v5", "modbus_tcp", EYBOND_PROTOCOL]),
                ),
                # Optional at the schema level; still enforced per protocol
                # above, because eybond_at has no address to dial.
                vol.Optional("ip"): TextSelector(TextSelectorConfig()),
                vol.Required("port", default=8899): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=65535,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                    ),
                ),
                vol.Required("slave_id", default=1): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=247,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                    ),
                ),
                vol.Required("model_id"): TextSelector(TextSelectorConfig()),
                vol.Optional("logger_serial"): TextSelector(TextSelectorConfig()),
            }
        )
        return self.async_show_form(
            step_id="harvest_config",
            data_schema=schema,
            errors=errors,
        )

    # ─── Pair branch (preset OR continuation of manual) ────────────────

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Kick off pairing: generate keypair, /start, then show waiting + poll.

        This step is also called again by HA when the waiting task completes,
        and after the owner answers a LAN approval question.
        """
        if self._code is None:
            # First entry — generate keys, call /start, start the cloud poll.
            session = aiohttp_client.async_get_clientsession(self.hass)
            client: PairingClient | None = PairingClient(
                session,
                api_base=DEFAULT_API_BASE,
                integration_version=await async_integration_version(self.hass),
            )
            self._pairing_client = client

            self._private_key, self._public_key_hex = generate_keypair()
            self._signing_key_id = f"ha-{token_hex(4)}"
            # One install, one station: with a station already here, this
            # pairing adds a phone to it. That never involves the cloud — a
            # true island keeps the cloud out of day-to-day operation — so the
            # code is minted here and only pair-local can claim it.
            existing = self.hass.config_entries.async_entries(DOMAIN)
            window_s: float = PAIRING_MAX_POLL_DURATION_S

            if existing:
                self._add_to_entry_id = existing[0].entry_id
                client = None
                self._pairing_client = None
                self._secret = None
                self._code = local_pairing.mint_code()
            else:
                try:
                    start_result = await client.start(
                        public_key_hex=self._public_key_hex,
                        signing_key_id=self._signing_key_id,
                    )
                    self._secret = start_result["secret"]
                    self._code = start_result["code"]
                    window_s = _pairing_window_s(start_result)
                except Exception:  # noqa: BLE001
                    # No cloud: a guest can still pair over the LAN. The code
                    # is minted here from the cloud's alphabet, and only
                    # pair-local can claim it.
                    _LOGGER.warning(
                        "Pairing /start failed; showing a local code that the "
                        "Svitgrid app can claim over the LAN only",
                        exc_info=True,
                    )
                    client = None
                    self._pairing_client = None
                    self._secret = None
                    self._code = local_pairing.mint_code()

            # Publish the code — and ONLY the code — for /api/svitgrid/hello,
            # so the Svitgrid app can prefill it rather than asking the owner
            # to copy six characters between two screens. The secret is what
            # finalizes a cloud pairing; publishing it would let anyone on the
            # LAN complete this pairing themselves.
            self._local_session = local_pairing.PendingPairing(self._code, flow_id=self.flow_id)
            local_pairing.publish(self.hass, self._local_session)
            self._pair_deadline = self.hass.loop.time() + window_s
            self._local_session.expires_at = self._pair_deadline
            # Outlives each waiting task: the poll keeps running while the
            # owner answers a LAN approval question. Created eagerly, so a
            # claim the first poll already sees settles at once.
            self._cloud_task = (
                self.hass.async_create_task(self._poll_for_claim(client)) if client else None
            )

        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(self._wait_for_claim())

        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pair",
                progress_action=(
                    "waiting_for_phone"
                    if self._add_to_entry_id
                    else "waiting_for_mobile_after_refusal"
                    if self._restarted_after_refusal
                    else "waiting_for_mobile"
                ),
                progress_task=self._pair_task,
                description_placeholders={"code": self._code},
            )

        # Task finished — check for errors. A progress step may only move to
        # progress-done, so an ending that is an abort goes through
        # pair_aborted. Aborting here directly raised ValueError whenever the
        # window ran out in the background, and the dialog kept spinning.
        self._pair_abort_reason = None
        outcome = None
        try:
            outcome = await self._pair_task
        except PairingExpired:
            self._pair_abort_reason = "pairing_expired"
        except local_pairing.PairingCancelled:
            self._pair_abort_reason = "pairing_cancelled"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Pairing polling failed")
            self._pair_abort_reason = "pairing_failed"
        finally:
            self._pair_task = None

        if outcome == "approval":
            # A LAN claim waits for the owner. The code stays on offer and the
            # cloud poll keeps running.
            return self.async_show_progress_done(next_step_id="pair_approval")
        if outcome == "cloud_approval":
            # A cloud claim waits for the owner. The code stays published, and
            # pair-local refuses it while the question is open.
            return self.async_show_progress_done(next_step_id="pair_cloud_approval")

        # The window closes here on every other ending — claimed, expired,
        # cancelled and failed. A code still on offer afterwards sends the app
        # into a pairing that cannot finish, which reads as the app being
        # broken.
        self._stop_cloud_poll()
        local_pairing.close(self.hass, self._local_session)
        if self._pair_abort_reason is not None:
            return self.async_show_progress_done(next_step_id="pair_aborted")
        return self.async_show_progress_done(next_step_id="pair_finalize")

    async def async_step_pair_aborted(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """End a pairing that expired, failed, or was cancelled on the LAN."""
        return self.async_abort(reason=self._pair_abort_reason or "pairing_failed")

    async def async_step_pair_approval(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask the owner: «Підключити <deviceLabel>?» — Approve or Reject.

        `/hello` publishes the code to the whole network, so this tap, made by
        someone at the Home Assistant screen, is what authorises a LAN claim.
        """
        session = self._local_session
        candidate = session.candidate if session is not None else None
        if candidate is None:
            # The request timed out or went away before the question showed.
            return await self.async_step_pair()
        # Approve grants exactly this claim, the one named on screen.
        self._shown_candidate = candidate
        device = candidate.device_label or candidate.device_id
        if self._add_to_entry_id:
            # A phone joining an existing station: the owner picks its rights.
            return self.async_show_menu(
                step_id="pair_approval_add",
                menu_options=["pair_approve", "pair_approve_view", "pair_reject"],
                description_placeholders={"device": device},
            )
        return self.async_show_menu(
            step_id="pair_approval",
            menu_options=["pair_approve", "pair_reject"],
            description_placeholders={"device": device},
        )

    async def async_step_pair_approve(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """The owner approved the phone. Only now is anything granted.

        For a phone joining an existing station, this is **Approve with
        control**: island key and a trusted signing key."""
        if self._add_to_entry_id:
            return await self._approve_added_phone(local_pairing.ROLE_CONTROL)
        session = self._local_session
        shown, self._shown_candidate = self._shown_candidate, None
        if session is None or not session.approve(shown):
            # Too late: the phone named on screen stopped waiting (408) and
            # the app may retry. If another phone's claim waits now, ask
            # about it by name; otherwise back to waiting, same code.
            if session is not None and session.candidate is not None:
                return await self.async_step_pair_approval()
            return await self.async_step_pair()
        self._lan_claim = session.lan_claim
        self._stop_cloud_poll()
        local_pairing.close(self.hass, session)
        return self._create_local_entry(self._lan_claim)

    async def async_step_pair_approval_add(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The approval question for a phone joining an existing station.

        The menu is shown by async_step_pair_approval; Home Assistant
        requires a handler for every step id it shows.
        """
        return await self.async_step_pair_approval(user_input)

    async def async_step_pair_approve_view(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """**Approve view only**: the phone gets an island key and no trusted
        signing key, so it reads the station and every write it signs is
        refused with 403. Offered only to a phone joining an existing station:
        the first phone of a new one always controls it."""
        if not self._add_to_entry_id:
            return await self.async_step_pair_approve()
        return await self._approve_added_phone(local_pairing.ROLE_VIEW)

    async def _approve_added_phone(self, role: str) -> FlowResult:
        """Add the phone named on screen to the existing station as `role`."""
        session = self._local_session
        shown, self._shown_candidate = self._shown_candidate, None
        if session is None or not session.approve(shown):
            # Too late, as in async_step_pair_approve.
            if session is not None and session.candidate is not None:
                return await self.async_step_pair_approval()
            return await self.async_step_pair()
        claim = session.lan_claim
        self._stop_cloud_poll()
        local_pairing.close(self.hass, session)
        entry = self.hass.config_entries.async_get_entry(self._add_to_entry_id)
        try:
            if entry is None:
                raise RuntimeError("the station was removed while the phone waited")
            effective = await local_pairing.add_phone(self.hass, entry, claim, role)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not add phone %s to the station", claim.device_id)
            session.fail_add()
            return self.async_abort(reason="pairing_failed")
        session.finish_add(entry.entry_id, effective)
        return self.async_abort(
            reason="phone_added",
            description_placeholders={"device": claim.device_label or claim.device_id},
        )

    async def async_step_pair_reject(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """The owner rejected the phone. The pairing stays pending."""
        shown, self._shown_candidate = self._shown_candidate, None
        session = self._local_session
        if session is not None and shown is not None and session.candidate is shown:
            session.reject()
        return await self.async_step_pair()

    def _approved_phone_key(self) -> dict[str, dict[str, str]]:
        """Entry data for the phone of an island claim the owner approved."""
        claim = self._claimed_status
        if claim is None or claim is not self._approved_cloud_claim or not claim.island:
            return {}
        key = local_pairing.verified_phone_key(claim.phone_key)
        return {local_pairing.PAIRING_PHONE_KEY: key} if key else {}

    async def async_step_pair_cloud_approval(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask the owner whether a signed-in Svitgrid app's claim is theirs.

        `/hello` publishes the code to the whole network, so a stranger's
        signed-in app can claim it through the cloud while the owner pairs
        (svitgrid#1200). Nothing is finalized until this is approved.
        """
        session = self._local_session
        if session is None or not session.cloud_awaits_owner:
            return await self.async_step_pair()
        self._shown_cloud_claim = session.cloud_claim
        return self.async_show_menu(
            step_id="pair_cloud_approval",
            menu_options=["pair_cloud_approve", "pair_cloud_reject"],
        )

    async def async_step_pair_cloud_approve(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The owner approved the cloud claim: finalize it."""
        session = self._local_session
        shown, self._shown_cloud_claim = self._shown_cloud_claim, None
        if session is None or not session.approve_cloud(shown):
            return await self.async_step_pair()
        self._claimed_status = session.cloud_claim
        self._approved_cloud_claim = session.cloud_claim
        self._stop_cloud_poll()
        local_pairing.close(self.hass, session)
        return await self.async_step_pair_finalize()

    async def async_step_pair_cloud_reject(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """The owner rejected the cloud claim. Nothing is finalized.

        The cloud has spent this code on the claim (/claim answers 409 to it
        from here on), so the pairing starts over with a fresh code, as after
        a refused /finalize.
        """
        self._shown_cloud_claim = None
        _LOGGER.warning(
            "The owner rejected a Svitgrid cloud claim of the pairing code; "
            "nothing was finalized, and a new code is shown"
        )
        self._stop_cloud_poll()
        local_pairing.close(self.hass, self._local_session)
        self._local_session = None
        self._pair_task = None
        self._secret = None
        self._code = None
        self._claimed_status = None
        self._final_payload = None
        return await self.async_step_pair()

    def _stop_cloud_poll(self) -> None:
        task = getattr(self, "_cloud_task", None)
        if task is not None and not task.done():
            task.cancel()

    async def async_step_pair_finalize(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Polling saw 'claimed'; call /finalize (if not yet done), then create the entry.

        When _final_payload is None (normal path through _poll_for_claim), this method
        calls pairing_client.finalize itself. For island pairings it reads the
        app-provided island key from PairingClaimed.island_key (pivot: the app
        generates the key and the cloud returns it in the /status response).

        When _final_payload is already set (tests that pre-set it directly, or the
        re-entry from _eybond_finish), the finalize call is skipped.

        When pair-local claimed the code on the LAN, there is no cloud to
        finalize with: the entry is local-only, built from the claim."""
        if self._final_payload is None:
            # Normal post-poll path: we must call finalize now.
            if self._claimed_status is None or self._pairing_client is None:
                return self.async_abort(reason="pairing_failed")

            if self._claimed_status.island:
                island_key = self._claimed_status.island_key
                if island_key is None:
                    # App failed to provide the key. Log and proceed without it;
                    # island auth will be unavailable until the user re-pairs.
                    _LOGGER.warning(
                        "Island pairing: /status did not return islandKey; "
                        "add-on will operate without island authentication"
                    )
                else:
                    # Stash on self so async_create_entry can include it in
                    # entry.data (the local var goes out of scope before that call).
                    self._island_key = island_key
                    # Best-effort write for re-pairings where the keystore blob
                    # already exists. For fresh installs the blob doesn't exist
                    # yet (it's created in async_setup_entry), so this call is a
                    # no-op; the authoritative write happens in async_setup_entry
                    # from entry.data["island_key"]. Either way the key becomes a
                    # named roster entry, not the legacy scalar
                    # (ivanursul/svitgrid#751).
                    await SvitgridKeystore(self.hass).async_adopt_pairing_island_key(
                        island_key,
                        paired_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    )

            try:
                self._final_payload = await self._pairing_client.finalize(
                    secret=self._secret,
                    public_key_hex=self._public_key_hex,
                    signing_key_id=self._signing_key_id,
                    # Manual-mode: hand the user-collected inverter spec to the API
                    # so it creates inverters/{hwid} with the right brand / entityMap.
                    # Preset-mode: None — API looks up the preset server-side.
                    inverter=self._manual_inverter,
                )
            except PairingRefused as err:
                # The cloud refused to build the station from what the app
                # claimed — nothing was created, and this code cannot be
                # claimed again (/claim answers 409 to it from here on), so
                # the only way forward is a fresh /ha-pairing/start.
                # Said in the owner's terms; before this the exception went
                # uncaught and Home Assistant showed "Unknown error occurred".
                _LOGGER.error("Pairing finalize refused by the cloud: %s", err)
                if err.code == "no_buildable_inverter":
                    if self._restarted_after_refusal:
                        # Second refusal in this flow: the phone is still
                        # sending no inverter profile, so another code buys
                        # nothing. End it naming the app as the thing to fix.
                        return self.async_abort(reason="claim_not_buildable")
                    # Start over automatically rather than making the owner
                    # find "Add integration" again. Everything the pair step
                    # reads to decide it is a first entry goes back to None,
                    # so async_step_pair calls /start and shows the new code.
                    self._restarted_after_refusal = True
                    self._pair_task = None
                    self._secret = None
                    self._code = None
                    self._claimed_status = None
                    self._final_payload = None
                    return await self.async_step_pair()
                if err.code == "ADDON_TOO_OLD":
                    return self.async_abort(
                        reason="addon_too_old",
                        description_placeholders=await _versions(self.hass, err.detail),
                    )
                return self.async_abort(
                    reason="pairing_refused",
                    description_placeholders={"reason": err.message or err.code},
                )
            except PairingError:
                _LOGGER.exception("Pairing finalize failed")
                return self.async_abort(reason="pairing_failed")

        # SP-D: the cloud /finalize response may carry a direct-Modbus
        # `harvestConfig` (camelCase) when the mobile app handed off a
        # direct-harvest inverter. Snake-case it onto self._harvest_config.
        #
        # No reachability probe gates the entry (issue #6). /finalize has
        # already built the station in the cloud and spent the pairing code, so
        # a failed probe that re-showed the form left a cloud station with no
        # entry behind it and no code to retry with. A probe here would also
        # take the logger's connection slot just as the harvest loop starts.
        # The harvest loop retries and reports an unreachable inverter instead.
        hc_wire = self._final_payload.get("harvestConfig")
        if hc_wire is not None:
            hc = harvest_config_from_api(hc_wire)
            if hc.get("protocol") == EYBOND_PROTOCOL:
                # What the PICKER collected wins. It carries inverter_serial,
                # advertised_ip and announce_target -- none of which the cloud
                # payload contains -- and overwriting them would leave the hub
                # announcing from a container address with no routing key. The
                # inverter would simply never publish, with nothing to explain
                # why.
                #
                # No ip, and `port` may be absent entirely: int(None) would
                # raise here and abort an otherwise valid pairing.
                from_cloud = build_manual_config(
                    {
                        "port": hc.get("listen_port") or hc.get("port"),
                        "slave_id": hc.get("slave_id", 1),
                        "model_id": hc.get("model_id"),
                    }
                )
                local = self._harvest_config or {}
                # Cloud fills only the gaps; a blank model id is a gap, a
                # serial the picker chose is not.
                merged = {**from_cloud, **{k: v for k, v in local.items() if v}}
                self._harvest_config = merged
            else:
                self._harvest_config = {
                    **hc,
                    "port": int(hc.get("port")),
                    "slave_id": int(hc.get("slave_id", 1)),
                    "logger_serial": hc.get("logger_serial"),
                }

        # The recommended path pairs FIRST and asks about hardware after: the
        # app already said which inverter this is, and the preset says how it
        # is read. A collector-harvest preset needs the collector questions
        # here -- otherwise the entry is created with no listener, no announce
        # and no routing serial, and reads nothing at all while looking paired.
        #
        # Re-entry from _eybond_finish falls straight through, because that
        # is where the config gets set -- so this cannot ask twice.
        # A claim can name several, each with a stick of its own, so they are
        # asked about one after another.
        inverters = inverters_from_finalize(
            self._final_payload, fallback_id=self._final_payload["hardwareId"]
        )
        if inverters and not inverters[0].get("preset_id"):
            inverters[0]["preset_id"] = self._final_payload.get("presetId")
        if await self._next_collector(inverters):
            return await self.async_step_eybond_collector()
        self._station_made = True
        return self.async_create_entry(**self._station_entry())

    def _station_entry(self) -> dict[str, Any]:
        """The entry of the station that /finalize made, with what the
        collector questions gave so far."""
        inverters = inverters_from_finalize(
            self._final_payload, fallback_id=self._final_payload["hardwareId"]
        )
        if inverters and not inverters[0].get("preset_id"):
            inverters[0]["preset_id"] = self._final_payload.get("presetId")
        # Phase 2: persist preset metadata returned by /finalize so
        # async_setup_entry can boot the readings publisher with a working
        # entityMap without any extra round-trip. Translate the API's
        # camelCase to HA's snake_case convention.
        #
        # The entry is created at VERSION 2, so async_migrate_entry (which wraps
        # a legacy flat entity_map into `inverters`) never runs for a fresh
        # pairing. We MUST write the v2 `inverters` list here — otherwise
        # `_inverters_from_entry` returns [] and the readings publisher never
        # starts ("no inverters configured; nothing to publish"). The flat
        # fields below are kept for back-compat; the inverters list is
        # authoritative.
        # `inverters` holds every inverter the response describes — the array
        # when the API itemised the station, else the flat fields, which is
        # what an API deployed before the array returns.
        #
        # The last one picked has the addresses that reach every stick.
        picks = {i: picked for i, picked in self._eybond_picks.items() if picked}
        for index, picked in picks.items():
            picked = with_shared_listener(picked, list(picks.values())[-1:])
            if index:
                inverters[index]["harvest_config"] = picked
            else:
                self._harvest_config = picked
        # SP-B: thread the direct-Modbus harvest spec collected in this flow
        # (async_step_harvest_config) onto the FIRST inverter. It describes one
        # address, asked once, so it can only ever be the first one's — a
        # second inverter's address arrives in the response's own array.
        # Absent on the preset / HA-only paths, so only set when collected,
        # and never over an address the cloud already named.
        #
        # When the cloud did name one, `inverters_from_finalize` has already
        # snake-cased it, so it is kept. The exception is an EyBond collector:
        # the picker collected inverter_serial, advertised_ip and
        # announce_target, which no cloud payload carries, and dropping them
        # leaves the hub with no routing key. Those fields win.
        if self._harvest_config is not None:
            cloud_config = inverters[0].get("harvest_config")
            if cloud_config is None:
                inverters[0]["harvest_config"] = self._harvest_config
            elif self._harvest_config.get("protocol") == EYBOND_PROTOCOL:
                inverters[0]["harvest_config"] = {**cloud_config, **self._harvest_config}
        return dict(
            title=self._entry_title(),
            data={
                "api_base": DEFAULT_API_BASE,
                "api_key": self._final_payload["apiKey"],
                "edge_device_id": self._final_payload["edgeDeviceId"],
                "hardware_id": self._final_payload["hardwareId"],
                "household_id": self._final_payload["householdId"],
                "signing_key_id": self._signing_key_id,
                "private_key_pem": serialize_private_key(self._private_key),
                "public_key_hex": self._public_key_hex,
                "trusted_keys": self._final_payload["trustedKeys"],
                # 'approved' | 'pending'. NOT inferable from trusted_keys above
                # — that list echoes our own key back whatever the server
                # decided. Defaults to 'approved' so an API deployment that
                # predates the field does not put every healthy household into
                # a false "waiting for approval" state (fail-OPEN: a missing
                # warning is far cheaper than a wrong one shown to everyone).
                "trusted_key_status": self._final_payload.get("trustedKeyStatus") or "approved",
                "preset_id": self._final_payload.get("presetId"),
                # Canonical v2 shape read by _inverters_from_entry.
                "inverters": inverters,
                # Phase 2 flat fields (None when /finalize had no preset) — kept
                # for back-compat; the inverters list above is authoritative.
                "entity_map": self._final_payload.get("entityMap") or {},
                "brand": self._final_payload.get("brand"),
                "model": self._final_payload.get("model"),
                "phases": self._final_payload.get("phases"),
                "has_battery": self._final_payload.get("hasBattery"),
                "pv_strings": self._final_payload.get("pvStrings"),
                # Phase 2-advanced: write-command recipes for YamlDispatcher.
                "commands": self._final_payload.get("commands") or [],
                # SP2: island-mode cloud-sync flag.
                # Source: self._claimed_status.cloud_ingest (the user's choice
                # from the /status poll response, relayed via PairingClaimed).
                # NOT _final_payload: the cloud API carries this field as
                # "cloudIngestEnabled" (not "cloudIngest"), so .get("cloudIngest")
                # is always absent — it would always default to False regardless of
                # the user's actual selection.  The local variable is canonical.
                # Non-island pairings omit the key entirely so async_setup_entry
                # defaults to True (fail-open; relay entries keep ingesting).
                **(
                    {"cloud_ingest_enabled": bool(self._claimed_status.cloud_ingest)}
                    if (self._claimed_status is not None and self._claimed_status.island)
                    else {}
                ),
                # SP2 keystore-population fix: stash the app-provided island key so
                # async_setup_entry can seed the keystore blob with it.
                # async_set_island_key at finalize-time is a no-op for fresh
                # installs (blob doesn't exist yet); entry.data is the durable
                # hand-off channel.  Only written for island pairings.
                **({"island_key": self._island_key} if self._island_key else {}),
                # A signed-in phone's key reaches a true island no other way:
                # the cloud loops that deliver trusted keys never start there.
                **self._approved_phone_key(),
            },
        )

    def _create_local_entry(self, claim: local_pairing.LanClaim) -> FlowResult:
        """The entry for a pairing claimed over the LAN, with no cloud account.

        No await anywhere in here: pair-local and the browser may both
        configure this flow, and the guard below only holds if nothing can
        interleave between checking it and creating the entry.
        """
        if self._local_entry_created:
            return self.async_abort(reason="already_in_progress")
        self._local_entry_created = True
        session = self._local_session
        return self.async_create_entry(
            title=claim.station_name or "Svitgrid",
            # Home Assistant opens its own integration page after a flow and
            # offers no redirect, so the dialog before it links the panel.
            description="open_panel",
            data={
                CONF_LOCAL_ONLY: True,
                # No account, so nothing to upload to.
                "cloud_ingest_enabled": False,
                # The integration's own keypair, minted locally at the start of
                # the flow. Nothing outside this install has seen it.
                "signing_key_id": self._signing_key_id,
                "private_key_pem": serialize_private_key(self._private_key),
                "public_key_hex": self._public_key_hex,
                "trusted_keys": [],
                "trusted_key_status": "approved",
                "preset_id": claim.preset_id,
                "inverters": claim.inverters,
                **({"edge_move": True} if claim.edge_move else {}),
                # Lets pair-local find this entry if the browser finished the
                # flow before it could.
                "local_pairing_id": session.pairing_id if session else None,
                # Adopted into the keystore once by async_setup_entry.
                LOCAL_PAIRING_GRANT: {
                    "deviceId": claim.device_id,
                    "islandKey": claim.island_key,
                    "deviceLabel": claim.device_label,
                    "pairedAt": claim.paired_at,
                    "signingKeyId": claim.signing_key_id,
                    "publicKeyHex": claim.public_key_hex,
                },
            },
        )

    @callback
    def async_remove(self) -> None:
        """The flow ended — finished, aborted, or closed by the owner.

        Closing the dialog cancels the claim task without re-entering the pair
        step, so its cleanup never ran and the code stayed on offer. A LAN
        claim still waiting for an answer hears that the pairing is gone.

        After /finalize the cloud has the station and the code is spent, so an
        owner who closes the dialog at a collector question gets the station
        without that collector: a repair notice leads them to it.
        """
        self._stop_cloud_poll()
        local_pairing.close(self.hass, self._local_session)
        if self._final_payload is not None and not self._station_made:
            self._station_made = True
            self.hass.async_create_task(
                self.hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": config_entries.SOURCE_IMPORT},
                    data=self._station_entry(),
                )
            )

    async def async_step_import(self, import_data: dict[str, Any]) -> FlowResult:
        """The station of a dialog that was closed (`async_remove`)."""
        return self.async_create_entry(**import_data)

    def _entry_title(self) -> str:
        """Brand+model when known; falls back to householdId for bare pairings."""
        brand = self._final_payload.get("brand")
        model = self._final_payload.get("model")
        if brand and model:
            return f"Svitgrid — {brand} {model}"
        return f"Svitgrid ({self._final_payload['householdId']})"

    async def _wait_for_claim(self) -> str:
        """Background task — wait until the pairing needs the flow's attention.

        Returns "cloud" when the cloud claimed the code (self._claimed_status
        is set), "approval" when a LAN claim waits for the owner and
        "cloud_approval" when a cloud claim does. Raises
        PairingExpired when the window closes, PairingCancelled when wrong
        codes closed the LAN half and no cloud path is left, and PairingError
        when the cloud failed and the LAN half is closed for another reason.

        A cloud poll that fails with anything but expiry ends only the cloud
        path: the LAN can still claim the code until the window ends.
        """
        session = self._local_session
        loop = self.hass.loop
        while True:
            session.reset_changed()
            if session.claimed_by == "cloud":
                self._claimed_status = session.cloud_claim
                return "cloud"
            if session.candidate is not None:
                return "approval"
            if session.cloud_awaits_owner:
                return "cloud_approval"
            cloud = self._cloud_task
            if cloud is not None and cloud.done():
                error = None if cloud.cancelled() else cloud.exception()
                if isinstance(error, PairingExpired):
                    raise error
                if error is not None:
                    _LOGGER.warning(
                        "The Svitgrid cloud stopped answering the pairing poll (%r); "
                        "the code can still be claimed over the LAN",
                        error,
                    )
                self._cloud_task = cloud = None
            if session.lan_closed and cloud is None:
                if session.lan_closed_reason == local_pairing.LAN_CLOSED_WRONG_CODES:
                    raise local_pairing.PairingCancelled("too many wrong pairing codes")
                raise PairingError("the cloud is unreachable and the LAN cannot claim this code")
            remaining = self._pair_deadline - loop.time()
            if remaining <= 0:
                raise PairingExpired("pairing window expired")
            changed = asyncio.ensure_future(session.wait_changed())
            waiting: set[asyncio.Future] = {changed} if cloud is None else {changed, cloud}
            try:
                await asyncio.wait(waiting, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not changed.done():
                    changed.cancel()

    async def _poll_for_claim(self, client: PairingClient) -> None:
        """Background task — polls /status until the cloud reports a claim.

        A claim goes to the pairing session, which decides whether it wins.
        Network errors and timeouts are retried: the internet dropping after
        /start must not end the pairing. Raises PairingExpired when the
        server or the window says the code expired.
        """
        session = self._local_session
        deadline = getattr(self, "_pair_deadline", None) or (
            self.hass.loop.time() + PAIRING_MAX_POLL_DURATION_S
        )
        while self.hass.loop.time() < deadline:
            await asyncio.sleep(PAIRING_POLL_INTERVAL_S)
            try:
                status = await client.get_status(self._secret)
            except PairingExpired:
                raise
            except (PairingError, aiohttp.ClientError, TimeoutError) as exc:
                _LOGGER.warning("status poll failed: %r; retrying", exc)
                continue
            if isinstance(status, PairingPending):
                continue
            if isinstance(status, PairingClaimed):
                if session is None:
                    self._claimed_status = status
                else:
                    session.offer_cloud_claim(status)
                return
        raise PairingExpired("pairing window expired during polling")


def _pairing_window_s(start_result: dict[str, Any]) -> float:
    """Seconds the cloud keeps this code claimable, from /start's `expiresIn`.

    Waiting less than the server does lets the app claim a code the flow has
    already given up on: the household is created, nothing finalizes, and the
    owner gets a cloud station with no Home Assistant behind it.
    """
    expires_in = start_result.get("expiresIn")
    if isinstance(expires_in, bool) or not isinstance(expires_in, int | float) or expires_in <= 0:
        return PAIRING_MAX_POLL_DURATION_S
    return float(expires_in)


class SvitgridOptionsFlow(EybondCollectorSteps, config_entries.OptionsFlow):
    """Add / edit / remove inverters on an already-paired add-on."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry
        self._add_meta: dict[str, Any] | None = None
        self._add_preset: dict[str, Any] | None = None
        self._edit_inverter_id: str | None = None

    # ── menu ────────────────────────────────────────────────────────────
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        options = ["add_inverter", "add_collector_inverter", "edit_inverter", "remove_inverter"]
        if self._entry.data.get(CONF_LOCAL_ONLY):
            # Adding an inverter registers it with the cloud
            # (POST /api/v1/ha/inverters), and a local-only entry has no
            # account to register it under.
            options.remove("add_inverter")
            options.remove("add_collector_inverter")
        return self.async_show_menu(step_id="init", menu_options=options)

    def _inverters(self) -> list[dict[str, Any]]:
        return [dict(i) for i in (self._entry.data.get("inverters") or [])]

    def _persist_inverters(self, inverters: list[dict[str, Any]]) -> None:
        new_data = {**self._entry.data, "inverters": inverters}
        self.hass.config_entries.async_update_entry(self._entry, data=new_data)

    # ── add: step 1 (brand/model metadata) ──────────────────────────────
    async def async_step_add_inverter(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("connection") == EYBOND_PROTOCOL:
                # The model comes from a preset: the cloud takes no model id
                # from this form, and refuses the settings of an inverter that
                # has none.
                return await self.async_step_add_collector_inverter()
            brand = (user_input.get("brand") or "").strip()
            model = (user_input.get("model") or "").strip()
            errors = {k: "required" for k, v in (("brand", brand), ("model", model)) if not v}
        if user_input is not None and not errors:
            self._add_meta = {
                "brand": brand,
                "model": model,
                "phases": int(user_input["phases"]),
                "hasBattery": bool(user_input["has_battery"]),
                "pvStrings": int(user_input["pv_strings"]),
            }
            return await self.async_step_add_inverter_entities()
        schema = vol.Schema(
            {
                vol.Required("connection", default="ha_entities"): SelectSelector(
                    SelectSelectorConfig(
                        options=["ha_entities", EYBOND_PROTOCOL], translation_key="connection"
                    )
                ),
                # Not for a stick, so the form cannot require them.
                vol.Optional("brand"): TextSelector(TextSelectorConfig()),
                vol.Optional("model"): TextSelector(TextSelectorConfig()),
                vol.Required("phases", default="3"): SelectSelector(
                    SelectSelectorConfig(options=["1", "2", "3"])
                ),
                vol.Required("has_battery", default=True): BooleanSelector(),
                vol.Required("pv_strings", default=2): NumberSelector(
                    NumberSelectorConfig(min=1, max=8, step=1, mode=NumberSelectorMode.BOX)
                ),
            }
        )
        return self.async_show_form(step_id="add_inverter", data_schema=schema, errors=errors)

    # ── add: step 2 (map sensors + write targets, call API, append) ──────
    async def async_step_add_inverter_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            hub_name = user_input.get("hub_name", "solarman")
            slave_id = int(user_input.get("slave_id", 1))
            entity_map = {
                f: eid for f, eid in user_input.items() if eid and f not in ("hub_name", "slave_id")
            }
            if not entity_map:
                errors["base"] = "no_entities_selected"
            else:
                if self._add_meta is None:
                    return self.async_abort(reason="inverter_not_found")
                session = aiohttp_client.async_get_clientsession(self.hass)
                client = SvitgridApiClient(session, api_base=self._entry.data["api_base"])
                try:
                    resp = await client.add_inverter(
                        api_key=self._entry.data["api_key"],
                        integration_version=await async_integration_version(self.hass),
                        inverter={**self._add_meta, "entityMap": entity_map, "commands": []},
                    )
                except AddInverterRefused as err:
                    return await self._add_refused(err)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("add_inverter API call failed")
                    return self.async_abort(reason="cannot_connect")
                inverters = self._inverters()
                inverters.append(
                    {
                        "inverter_id": resp["inverterId"],
                        "entity_map": entity_map,
                        "command_recipes": resp.get("commands") or [],
                        # TODO: battery_voltage is hardcoded to a 48V nominal; make
                        # configurable for 24V/12V systems (matches migration default).
                        "command_config": {
                            "hub_name": hub_name,
                            "slave_id": slave_id,
                            "battery_voltage": 52.8,
                        },
                        "brand": resp.get("brand"),
                        "model": resp.get("model"),
                        "phases": resp.get("phases"),
                        "has_battery": resp.get("hasBattery"),
                        "pv_strings": resp.get("pvStrings"),
                        "preset_id": resp.get("presetId"),
                    }
                )
                self._persist_inverters(inverters)
                # The data write in _persist_inverters already triggers the reload
                # listener; return options unchanged so we don't reload twice or wipe
                # existing options.
                return self.async_create_entry(title="", data=dict(self._entry.options))

        schema_dict: dict[Any, Any] = {}
        for field, _label in _MANUAL_FIELDS:
            schema_dict[vol.Optional(field)] = EntitySelector(EntitySelectorConfig(domain="sensor"))
        schema_dict[vol.Optional("hub_name", default="solarman")] = TextSelector(
            TextSelectorConfig()
        )
        schema_dict[vol.Optional("slave_id", default=1)] = NumberSelector(
            NumberSelectorConfig(min=1, max=247, step=1, mode=NumberSelectorMode.BOX)
        )
        return self.async_show_form(
            step_id="add_inverter_entities", data_schema=vol.Schema(schema_dict), errors=errors
        )

    # ── add: EyBond/SmartESS collector (the collector dials US) ──────────
    async def async_step_add_collector_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the model. The cloud builds the inverter from its preset."""
        presets = await self.hass.async_add_executor_job(_collector_presets)
        if user_input is not None:
            chosen = next((p for p in presets if p["id"] == user_input["preset_id"]), None)
            if chosen is None:
                return self.async_abort(reason="inverter_not_found")
            self._eybond_choose(chosen)
            return await self.async_step_eybond_collector()
        options = [{"value": p["id"], "label": _preset_name(p) or p["id"]} for p in presets]
        return self.async_show_form(
            step_id="add_collector_inverter",
            data_schema=vol.Schema(
                {vol.Required("preset_id"): SelectSelector(SelectSelectorConfig(options=options))}
            ),
        )

    # ── EyBond hooks (see EybondCollectorSteps) ──────────────────────────
    def _eybond_configs(self) -> list[dict]:
        configs = (inv.get("harvest_config") for inv in self._inverters())
        return [c for c in configs if is_eybond_harvest(c)]

    def _eybond_exclude_serials(self) -> set[str]:
        """Hide inverters already configured, so the pick is unambiguous."""
        keys = ("inverter_serial", "collector_pn")
        return {c[k] for c in self._eybond_configs() for k in keys if c.get(k)}

    def _eybond_known_model_id(self) -> str | None:
        return (self._add_preset or {}).get("modelId")

    def _eybond_choose(self, preset: dict) -> None:
        self._add_preset = preset
        self._eybond_name = _preset_name(preset)

    def _eybond_running_hub(self):
        state = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id) or {}
        return state.get("eybond_hub")

    async def _eybond_finish(self, harvest_config: dict | None) -> FlowResult:
        assert harvest_config is not None  # "later" is not offered here
        shared = with_shared_listener(harvest_config, self._eybond_configs())
        shared.pop("advertised_ip", None)
        harvest_config = shared | self._eybond_listener()
        if self._edit_inverter_id is None:
            return await self._append_direct_inverter(harvest_config)
        inverters = self._inverters_listening_as(harvest_config)
        for inverter in inverters:
            if inverter["inverter_id"] == self._edit_inverter_id:
                inverter["harvest_config"] = harvest_config
                if (typed := self._eybond_typed) is not None:
                    # `name` is what the owner calls it, so it stays.
                    inverter |= {
                        "brand": typed["brand"],
                        "model": typed["model"],
                        "pv_strings": typed["pvStrings"],
                        "preset_id": typed["id"],
                    }
        self._persist_inverters(inverters)
        return self.async_create_entry(title="", data=dict(self._entry.options))

    def _inverters_listening_as(self, harvest_config: dict) -> list[dict[str, Any]]:
        """The stored inverters, each collector with the listener of this one:
        the hub does not start when they differ."""
        inverters = self._inverters()
        for inverter in inverters:
            if is_eybond_harvest(own := inverter.get("harvest_config")):
                inverter["harvest_config"] = with_shared_listener(own, [harvest_config])
        return inverters

    def _eybond_may_keep(self) -> bool:
        return any(
            i["inverter_id"] == self._edit_inverter_id and i.get("harvest_config")
            for i in self._inverters()
        )

    async def async_step_eybond_keep(self, user_input=None) -> FlowResult:
        return self.async_create_entry(title="", data=dict(self._entry.options))

    async def _collector_preset_of(self, inverter: dict) -> dict | None:
        """The preset of an inverter read through a collector, or None.

        One that was finished without its collector has the preset alone.
        """
        presets = await self.hass.async_add_executor_job(_collector_presets)
        preset = next((p for p in presets if p["id"] == inverter.get("preset_id")), None)
        config = inverter.get("harvest_config")
        if preset is None and is_eybond_harvest(config):
            preset = {"brand": inverter.get("brand"), "model": inverter.get("model")}
        if preset is None or (config and not is_eybond_harvest(config)):
            return None
        model_id = (config or {}).get("model_id") or preset.get("modelId")
        return {**preset, "modelId": model_id}

    async def _add_refused(self, err: AddInverterRefused) -> FlowResult:
        _LOGGER.error("%s", err)
        if err.code == "ADDON_TOO_OLD":
            return self.async_abort(
                reason="addon_too_old",
                description_placeholders=await _versions(self.hass, err.detail),
            )
        return self.async_abort(
            reason="add_refused",
            description_placeholders={"reason": err.message or err.code or "?"},
        )

    async def _append_direct_inverter(self, harvest_config: dict) -> FlowResult:
        """Create the inverter server-side, then append it with its config.

        Shares `add_inverter` with the entity path -- only what is attached to
        the stored inverter differs, `harvest_config` instead of `entity_map`.
        """
        if self._add_preset is None:
            return self.async_abort(reason="inverter_not_found")
        preset_id = self._add_preset["id"]
        model_id = None
        if not self._add_preset.get("modelId"):
            # "Not listed", and the owner typed the model id in the picker. Its
            # preset tells the cloud more than the id alone.
            presets = await self.hass.async_add_executor_job(_collector_presets)
            typed = harvest_config.get("model_id")
            named = [p["id"] for p in presets if p.get("modelId") == typed]
            preset_id = min(named, key=len, default=preset_id)
            model_id = typed if typed in CLOUD_STICK_MODELS else None
        session = aiohttp_client.async_get_clientsession(self.hass)
        client = SvitgridApiClient(session, api_base=self._entry.data["api_base"])
        try:
            resp = await client.add_inverter(
                api_key=self._entry.data["api_key"],
                integration_version=await async_integration_version(self.hass),
                preset_id=preset_id,
                model_id=model_id,
                # The number stays here when the owner keeps the readings here.
                stick=self._eybond_picked if _cloud_ingest_enabled(self._entry) else {},
            )
        except AddInverterRefused as err:
            return await self._add_refused(err)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("add_inverter API call failed")
            return self.async_abort(reason="cannot_connect")
        if resp["inverterId"] in await pi30_leaving.edge_ids(self.hass):
            # The setup leaves it to its board: added here, it would not be read.
            _LOGGER.error("%s is read by an adopted board, so not added", resp["inverterId"])
            return self.async_abort(
                reason="add_refused", description_placeholders={"reason": "INVERTER_ON_A_BOARD"}
            )
        inverters = self._inverters_listening_as(harvest_config)
        added = {
            "inverter_id": resp["inverterId"],
            "harvest_config": harvest_config,
            "command_recipes": resp.get("commands") or [],
            "brand": resp.get("brand"),
            "model": resp.get("model"),
            "phases": resp.get("phases"),
            "has_battery": resp.get("hasBattery"),
            "pv_strings": resp.get("pvStrings"),
            "preset_id": resp.get("presetId"),
        }
        # The cloud continues an old inverter of the same stick, and that one can
        # be here still. Listed twice, it would be read and reported twice.
        here = next((i for i in inverters if i["inverter_id"] == added["inverter_id"]), None)
        if here is None:
            inverters.append(added)
        elif self._on_another_stick(here, harvest_config):
            return self.async_abort(
                reason="stick_of_another",
                description_placeholders={"inverter": _preset_name(here) or here["inverter_id"]},
            )
        else:
            here.update(added)
        self._persist_inverters(inverters)
        return self.async_create_entry(title="", data=dict(self._entry.options))

    @staticmethod
    def _on_another_stick(inverter: dict, harvest_config: dict) -> bool:
        own = inverter.get("harvest_config")
        numbers = [
            {c[k] for k in ("inverter_serial", "collector_pn") if c.get(k)}
            for c in (own if is_eybond_harvest(own) else {}, harvest_config)
        ]
        return bool(numbers[0]) and numbers[0] != numbers[1]

    # ── edit: pick inverter, then re-map (scoped to the selection) ───────
    async def async_step_edit_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        inverters = self._inverters()
        if (
            user_input is not None
            and "inverter_id" in user_input
            and self._edit_inverter_id is None
        ):
            self._edit_inverter_id = user_input["inverter_id"]
            return await self.async_step_edit_inverter()
        if self._edit_inverter_id is None:
            options = [
                {
                    "value": i["inverter_id"],
                    "label": f"{i.get('brand') or '?'} {i.get('model') or '?'} ({i['inverter_id']})",
                }
                for i in inverters
            ]
            return self.async_show_form(
                step_id="edit_inverter",
                data_schema=vol.Schema(
                    {
                        vol.Required("inverter_id"): SelectSelector(
                            SelectSelectorConfig(options=options)
                        )
                    }
                ),
            )
        target = next((i for i in inverters if i["inverter_id"] == self._edit_inverter_id), None)
        if target is None:
            return self.async_abort(reason="inverter_not_found")
        preset = await self._collector_preset_of(target)
        if preset is not None:
            # It has no sensors to map. What can change is its collector.
            self._eybond_choose(preset)
            return await self.async_step_eybond_collector()
        errors: dict[str, str] = {}
        if user_input is not None:
            cleaned = {f: eid for f, eid in user_input.items() if eid}
            if cleaned:
                target["entity_map"] = cleaned
                self._persist_inverters(
                    [target if i["inverter_id"] == self._edit_inverter_id else i for i in inverters]
                )
                # The data write in _persist_inverters already triggers the reload
                # listener; return options unchanged so we don't reload twice or wipe
                # existing options.
                return self.async_create_entry(title="", data=dict(self._entry.options))
            errors["base"] = "no_entities_selected"
        schema = vol.Schema(
            {
                vol.Optional(field): EntitySelector(EntitySelectorConfig(domain="sensor"))
                for field, _ in _MANUAL_FIELDS
            }
        )
        return self.async_show_form(
            step_id="edit_inverter",
            data_schema=self.add_suggested_values_to_schema(schema, target.get("entity_map") or {}),
            errors=errors,
        )

    # ── remove: pick inverter, drop from list (local only) ───────────────
    async def async_step_remove_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        inverters = self._inverters()
        if user_input is not None:
            remaining = [i for i in inverters if i["inverter_id"] != user_input["inverter_id"]]
            if not remaining:
                return self.async_abort(reason="cannot_remove_last_inverter")
            self._persist_inverters(remaining)
            # The data write in _persist_inverters already triggers the reload
            # listener; return options unchanged so we don't reload twice or wipe
            # existing options.
            return self.async_create_entry(title="", data=dict(self._entry.options))
        options = [
            {
                "value": i["inverter_id"],
                "label": f"{i.get('brand') or '?'} {i.get('model') or '?'} ({i['inverter_id']})",
            }
            for i in inverters
        ]
        return self.async_show_form(
            step_id="remove_inverter",
            data_schema=vol.Schema(
                {vol.Required("inverter_id"): SelectSelector(SelectSelectorConfig(options=options))}
            ),
        )
