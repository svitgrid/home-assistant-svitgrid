"""Pairing a SmartESS Wi-Fi stick, through Home Assistant's own flow manager
(svitgrid D-3743)."""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.svitgrid import config_flow
from custom_components.svitgrid.api_client import AddInverterRefused
from custom_components.svitgrid.bundled_presets import load_bundled_preset
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.eybond_at.register_map import OutputMode
from custom_components.svitgrid.eybond_at.setup import (
    DiscoveredCollector,
    DiscoveredStick,
    Misfit,
    hub_config_from,
)
from custom_components.svitgrid.pairing_client import PairingClaimed, PairingRefused
from custom_components.svitgrid.settings_read_plan import CLOUD_STICK_MODELS
from tests.cloud_approval import approve_cloud_claims
from tests.eybond_bench import BROADCAST
from tests.flow_sleep import patch_flow_sleep

CF = "custom_components.svitgrid.config_flow."
EVO_6200, EVO_4200 = "anern-evo-6200-smartess-v1", "anern-evo-4200-smartess-v1"
ANENJI = "anenji-anj-6200-smartess-v1"
PN, OTHER_PN, SERIAL = "E50000200000000001", "E50000200000000002", "99432604107106"
STICK = DiscoveredStick(PN, "10.0.0.9", 48)
OTHER_STICK = DiscoveredStick(OTHER_PN, "10.0.0.8", 24)
COLLECTOR = DiscoveredCollector(SERIAL, "10.0.0.7", 11, OutputMode(0), "fw")
WAYS_OUT = ["eybond_search_again", "eybond_network", "eybond_later"]
TOO_OLD = {"code": "ADDON_TOO_OLD", "error": "too old", "minAddonVersion": "0.40.0"}


@pytest.fixture(autouse=True)
def quiet(enable_custom_integrations):
    async def no_wait(_):
        pass

    with (
        patch("custom_components.svitgrid.async_setup_entry", AsyncMock(return_value=True)),
        patch(CF + "default_local_ip", return_value="10.0.0.2"),
        patch_flow_sleep(no_wait),
    ):
        yield


@pytest.fixture
def search():
    """The searches: each takes the next of `.answers`, after `.gate` opens."""

    class Search:
        answers: list = []
        calls: list = []
        gate = None

        async def __call__(self, hass, *, misfits_out, **kw):
            self.calls.append(kw)
            if self.gate:
                await self.gate.wait()
            answer = self.answers.pop(0)
            if isinstance(answer, Misfit):
                misfits_out.append(answer)
                return []
            return answer

    s = Search()
    s.answers, s.calls = [], []
    with patch(CF + "discover_collectors", s):
        yield s


def inverter(inverter_id, preset_id):
    preset = load_bundled_preset(preset_id)
    return {
        "inverterId": inverter_id,
        "presetId": preset_id,
        **{k: preset[k] for k in ("brand", "model", "phases", "hasBattery", "pvStrings")},
        "entityMap": {},
        "commands": [],
    }


def preset_of(*args, **kwargs):
    return load_bundled_preset(next(v for v in (*args, *kwargs.values()) if v.endswith("-v1")))


async def pair(hass, *preset_ids, finalize=None):
    """Pair a claim that names `preset_ids`, up to the first stick question."""
    inverters = [inverter(f"ha-{i}", p) for i, p in enumerate(preset_ids)]
    payload = {
        "edgeDeviceId": "ed",
        "hardwareId": "ha-0",
        "apiKey": "k",
        "householdId": "h",
        "trustedKeys": [],
        **inverters[0],
        "inverters": inverters,
    }
    with (
        patch(CF + "PairingClient") as client_cls,
        patch(CF + "SvitgridApiClient") as api_cls,
    ):
        api_cls.return_value.get_preset = AsyncMock(side_effect=preset_of)
        client = client_cls.return_value
        client.start = AsyncMock(return_value={"secret": "s", "code": "C", "expiresIn": 300})
        client.get_status = AsyncMock(
            return_value=PairingClaimed(household_id="h", preset_id=preset_ids[0])
        )
        client.finalize = AsyncMock(return_value=payload, side_effect=finalize)
        await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        await hass.async_block_till_done()
        await approve_cloud_claims(hass)
        pair.version = client_cls.call_args.kwargs["integration_version"]
        # An aborted claim has none.
        return next(iter(hass.config_entries.flow.async_progress()), None)


async def answer(hass, flow, data=None):
    """Answer the step the flow is at."""
    manager = hass.config_entries.flow
    with patch(CF + "SvitgridApiClient") as api_cls:
        api_cls.return_value.get_preset = AsyncMock(side_effect=preset_of)
        result = await manager.async_configure(flow["flow_id"], data)
        await hass.async_block_till_done()
    return result


def stored(hass):
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    return entries[0].data["inverters"]


def home_assistant_at(address):
    return patch(CF + "default_local_ip", return_value=address)


class TestPairing:
    async def test_the_pn_is_stored(self, hass, search):
        search.answers = [[STICK]]
        flow = await pair(hass, EVO_6200)
        assert flow["step_id"] == "eybond_collector"
        assert search.calls[0]["model_id"] == "anern_evo_6200"
        result = await answer(hass, flow, {"collector_pn": PN})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        config = stored(hass)[0]["harvest_config"]
        assert config["collector_pn"] == PN and config["model_id"] == "anern_evo_6200"
        assert hub_config_from([config]).expected_pns == (PN,)

    async def test_the_cloud_is_told_the_version(self, hass, search):
        search.answers = [[STICK]]
        await pair(hass, EVO_6200)
        manifest = pathlib.Path(config_flow.__file__).parent / "manifest.json"
        assert pair.version == json.loads(manifest.read_text())["version"]

    async def test_a_long_search_is_shown(self, hass, search):
        search.answers, search.gate = [[STICK]], asyncio.Event()

        async def look():
            while not (flows := hass.config_entries.flow.async_progress()) or (  # noqa: ASYNC110
                flows[0]["step_id"] != "eybond_search"
            ):
                await asyncio.sleep(0.01)
            flow = await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
            search.gate.set()
            return flow

        looking = asyncio.create_task(look())
        flow = await pair(hass, EVO_6200)
        shown = await looking
        assert shown["type"] is FlowResultType.SHOW_PROGRESS
        assert shown["progress_action"] == "eybond_search"
        assert shown["description_placeholders"]["inverter"] == "Anern EVO-6200"
        assert flow["step_id"] == "eybond_collector"
        assert len(search.calls) == 1

    async def test_two_stick_inverters_get_one_question_each(self, hass, search):
        search.answers = [[STICK], [OTHER_STICK], [COLLECTOR]]
        flow = await pair(hass, EVO_6200, EVO_4200, ANENJI)
        second = await answer(hass, flow, {"collector_pn": PN})
        assert second["description_placeholders"]["inverter"] == "Anern EVO-4200"
        third = await answer(hass, flow, {"collector_pn": OTHER_PN})
        assert third["step_id"] == "eybond_collector"
        await answer(hass, flow, {"inverter_serial": SERIAL})
        assert [c["exclude"] for c in search.calls] == [set(), {PN}, {PN, OTHER_PN}]
        configs = [i["harvest_config"] for i in stored(hass)]
        assert [c.get("collector_pn") for c in configs] == [PN, OTHER_PN, None]
        assert configs[2]["inverter_serial"] == SERIAL
        hub_config_from(configs)

    async def test_the_second_one_can_wait(self, hass, search):
        search.answers = [[STICK], []]
        flow = await pair(hass, EVO_6200, EVO_4200)
        menu = await answer(hass, flow, {"collector_pn": PN})
        assert menu["step_id"] == "eybond_nothing"
        result = await answer(hass, flow, {"next_step_id": "eybond_later"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        first, second = stored(hass)
        assert first["harvest_config"]["collector_pn"] == PN
        assert not second.get("harvest_config")

    async def test_the_address_of_the_second_one_is_added(self, hass, search):
        search.answers = [[], [STICK], [], [OTHER_STICK]]
        flow = await pair(hass, EVO_6200, EVO_4200)
        form = await answer(hass, flow, {"next_step_id": "eybond_network"})
        assert form["step_id"] == "eybond_network_unheard"
        ours = {"advertised_ip": "10.0.0.2"}
        await answer(hass, flow, ours | {"collector_ip": "10.0.0.9"})
        await answer(hass, flow, {"collector_pn": PN})
        await answer(hass, flow, {"next_step_id": "eybond_network"})
        await answer(hass, flow, ours | {"collector_ip": "10.0.0.8"})
        await answer(hass, flow, {"collector_pn": OTHER_PN})
        config = hub_config_from([i["harvest_config"] for i in stored(hass)])
        assert set(config.announce_target.split(",")) == {"10.0.0.9", "10.0.0.8", BROADCAST}
        assert not any("advertised_ip" in i["harvest_config"] for i in stored(hass))
        assert config.expected_pns == (PN, OTHER_PN)

    async def test_an_address_typed_for_the_second_keeps_the_first_reachable(self, hass, search):
        """The first was found by broadcast, and its address was never typed."""
        search.answers = [[STICK], [], [COLLECTOR]]
        flow = await pair(hass, EVO_6200, ANENJI)
        await answer(hass, flow, {"collector_pn": PN})
        await answer(hass, flow, {"next_step_id": "eybond_network"})
        await answer(hass, flow, {"advertised_ip": "10.0.0.2", "collector_ip": "10.0.0.7"})
        assert search.calls[2]["harvest_config"]["announce_target"] == f"10.0.0.7,{BROADCAST}"
        await answer(hass, flow, {"inverter_serial": SERIAL})
        config = hub_config_from([i["harvest_config"] for i in stored(hass)])
        assert config.announce_target == f"10.0.0.7,{BROADCAST}"

    async def test_the_present_address_of_home_assistant_is_not_stored(self, hass, search):
        """The router may give it another, and then no stick is called back."""
        search.answers = [[], [STICK]]
        with home_assistant_at("10.0.0.2"):
            flow = await pair(hass, EVO_6200)
            await answer(hass, flow, {"next_step_id": "eybond_network"})
            await answer(hass, flow, {"advertised_ip": "10.0.0.2", "collector_ip": "10.0.0.9"})
            await answer(hass, flow, {"collector_pn": PN})
        config = stored(hass)[0]["harvest_config"]
        assert "advertised_ip" not in config
        assert config["announce_target"] == f"10.0.0.9,{BROADCAST}"

    async def test_an_address_typed_for_the_second_is_not_given_to_the_first(self, hass, search):
        search.answers = [[STICK], [], [OTHER_STICK]]
        with home_assistant_at("10.0.7.2"):
            flow = await pair(hass, EVO_6200, EVO_4200)
            await answer(hass, flow, {"collector_pn": PN})
            await answer(hass, flow, {"next_step_id": "eybond_network"})
            await answer(hass, flow, {"advertised_ip": "10.0.0.2", "collector_ip": "10.0.0.8"})
            await answer(hass, flow, {"collector_pn": OTHER_PN})
        assert all("advertised_ip" not in i["harvest_config"] for i in stored(hass))

    async def test_in_a_container_an_address_is_added_to_every_host(self, hass, search):
        search.answers = [[STICK]]
        with patch(CF + "default_local_ip", return_value="172.17.0.2"):
            flow = await pair(hass, EVO_6200)
            assert flow["step_id"] == "eybond_network_container"
            await answer(hass, flow, {"advertised_ip": "10.0.0.2", "collector_ip": "10.0.5.9"})
            await answer(hass, flow, {"collector_pn": PN})
        config = stored(hass)[0]["harvest_config"]
        targets = config["announce_target"].split(",")
        assert targets[0] == "10.0.5.9" and len(targets) == 254 and "10.0.0.77" in targets
        assert config["advertised_ip"] == "10.0.0.2"

    async def test_an_anenji_found_by_broadcast_stores_no_address(self, hass, search):
        search.answers = [[COLLECTOR]]
        flow = await pair(hass, ANENJI)
        await answer(hass, flow, {"inverter_serial": SERIAL})
        config = stored(hass)[0]["harvest_config"]
        assert not {"announce_target", "advertised_ip"} & set(config)

    @pytest.mark.parametrize("preset", [EVO_6200, ANENJI])
    async def test_nothing_found_can_be_finished_later(self, hass, search, preset):
        """The code is spent, and a form alone has no way out."""
        search.answers = [[]]
        flow = await pair(hass, preset)
        menu = await answer(hass, flow)
        assert menu["step_id"] == "eybond_nothing"
        assert menu["menu_options"] == WAYS_OUT
        result = await answer(hass, flow, {"next_step_id": "eybond_later"})
        assert result["type"] is FlowResultType.CREATE_ENTRY

    async def test_the_list_leads_on_when_mine_is_not_on_it(self, hass, search):
        search.answers = [[STICK], [STICK, DiscoveredStick(OTHER_PN, "10.0.0.8", 48)]]
        flow = await pair(hass, EVO_6200)
        empty = await answer(hass, flow, {})
        assert empty["errors"] == {"base": "no_collector_selected"}
        again = await answer(hass, flow, {"other": "search_again"})
        assert again["step_id"] == "eybond_collector"
        assert [c["seen"] for c in search.calls] == [set(), {PN}]
        await answer(hass, flow, {"other": "network"})
        await answer(hass, flow, {"advertised_ip": "10.0.0.2", "collector_ip": "10.0.0.8"})
        assert search.calls[2]["seen"] == {PN, OTHER_PN}

    async def test_a_failed_lookup_uses_the_bundled_preset(self, hass, search):
        search.answers = [[STICK]]
        with patch(f"{__name__}.preset_of", side_effect=OSError("no internet")):
            flow = await pair(hass, EVO_6200)
        assert flow["step_id"] == "eybond_collector"
        assert search.calls[0]["model_id"] == "anern_evo_6200"

    @pytest.mark.parametrize("answers", [[[]], [[STICK]]], ids=["menu", "form"])
    async def test_a_closed_dialog_keeps_the_station(self, hass, search, answers):
        """The cloud has it already, and the code is spent."""
        search.answers = answers
        flow = await pair(hass, EVO_6200)
        hass.config_entries.flow.async_abort(flow["flow_id"])
        await hass.async_block_till_done()
        assert [i["preset_id"] for i in stored(hass)] == [EVO_6200]
        assert not hass.config_entries.flow.async_progress()

    async def test_a_closed_dialog_keeps_the_stick_that_was_chosen(self, hass, search):
        search.answers = [[STICK], []]
        flow = await pair(hass, EVO_6200, EVO_4200)
        await answer(hass, flow, {"collector_pn": PN})
        hass.config_entries.flow.async_abort(flow["flow_id"])
        await hass.async_block_till_done()
        first, second = stored(hass)
        assert first["harvest_config"]["collector_pn"] == PN
        assert not second.get("harvest_config")

    @pytest.mark.parametrize("preset", [EVO_6200, ANENJI])
    @pytest.mark.parametrize(
        ("misfit", "step"),
        [
            (Misfit("battery", PN, 24.0), "eybond_wrong_battery"),
            (Misfit("family", SERIAL), "eybond_wrong_stick"),
            (Misfit("no_pn", "10.0.0.9"), "eybond_no_pn"),
            (Misfit("unknown", "10.0.0.9"), "eybond_unknown"),
        ],
    )
    async def test_a_stick_that_does_not_fit_is_named(self, hass, search, misfit, step, preset):
        search.answers = [misfit, [STICK]]
        flow = await pair(hass, preset)
        assert flow["step_id"] == step
        menu = await answer(hass, flow)
        assert menu["menu_options"] == WAYS_OUT
        again = await answer(hass, flow, {"next_step_id": "eybond_search_again"})
        assert again["step_id"] == "eybond_collector"

    async def test_an_old_add_on_is_told_so(self, hass, search):
        results = []
        real = config_flow.SvitgridConfigFlow.async_abort

        def abort(self, **kw):
            results.append(kw)
            return real(self, **kw)

        refusal = PairingRefused(422, "ADDON_TOO_OLD", "too old", TOO_OLD)
        with patch.object(config_flow.SvitgridConfigFlow, "async_abort", abort):
            await pair(hass, EVO_6200, finalize=[refusal])
        assert results[0]["reason"] == "addon_too_old"
        assert results[0]["description_placeholders"]["minimum"] == "0.40.0"


@pytest.fixture
def station(hass):
    def make(**data):
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=2,
            data={
                "api_base": "https://api.test",
                "api_key": "k",
                "inverters": [
                    {
                        "inverter_id": "ha-anenji",
                        "brand": "Anenji",
                        "model": "ANJ-6200",
                        "preset_id": ANENJI,
                        "entity_map": {},
                        "harvest_config": {
                            "protocol": "eybond_at",
                            "listen_port": 8900,
                            "model_id": "anenji_anj_6200",
                            "inverter_serial": SERIAL,
                        },
                    }
                ],
                **data,
            },
        )
        entry.add_to_hass(hass)
        return entry

    return make


@pytest.fixture
def cloud():
    client = AsyncMock()
    client.add_inverter.return_value = inverter("ha-new", EVO_6200)
    with patch(CF + "SvitgridApiClient", return_value=client):
        yield client


async def configure(hass, entry, *answers):
    manager = hass.config_entries.options
    result = await manager.async_init(entry.entry_id)
    for data in answers:
        result = await manager.async_configure(result["flow_id"], data)
        await hass.async_block_till_done()
    return result


class TestARunningStation:
    ADD = ({"next_step_id": "add_collector_inverter"}, {"preset_id": EVO_6200})

    async def test_an_anern_is_added(self, hass, search, station, cloud):
        entry, search.answers = station(), [[STICK]]
        result = await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert search.calls[0]["exclude"] == {SERIAL}
        kwargs = cloud.add_inverter.await_args.kwargs
        assert kwargs["preset_id"] == EVO_6200 and "inverter" not in kwargs
        assert kwargs["integration_version"]
        old, new = entry.data["inverters"]
        assert (new["inverter_id"], new["harvest_config"]["collector_pn"]) == ("ha-new", PN)
        hub = hub_config_from([old["harvest_config"], new["harvest_config"]])
        assert hub.listen_port == 8900

    @pytest.mark.parametrize(
        ("preset", "stick", "pick"),
        [(EVO_6200, STICK, {"collector_pn": PN}), (ANENJI, COLLECTOR, {"inverter_serial": SERIAL})],
    )
    async def test_the_add_form_leads_to_the_models(
        self, hass, search, station, cloud, preset, stick, pick
    ):
        """The cloud learns the model from the preset. Without it the inverter
        has none, and each settings sync is refused."""
        entry, search.answers = station(inverters=[]), [[stick]]
        first = {"next_step_id": "add_inverter"}
        by_stick = {"connection": "eybond_at"}
        form = await configure(hass, entry, first, by_stick)
        assert form["step_id"] == "add_collector_inverter"
        await configure(hass, entry, first, by_stick, {"preset_id": preset}, pick)
        assert cloud.add_inverter.await_args.kwargs["preset_id"] == preset
        config = entry.data["inverters"][0]["harvest_config"]
        assert config["model_id"] == load_bundled_preset(preset)["modelId"]

    async def test_the_add_form_needs_a_name_for_sensors(self, hass, station):
        by_sensors = {"connection": "ha_entities", "phases": "1"}
        first = {"next_step_id": "add_inverter"}
        form = await configure(hass, station(), first, by_sensors)
        assert form["errors"] == {"brand": "required", "model": "required"}
        named = by_sensors | {"brand": "Deye", "model": "SG"}
        form = await configure(hass, station(), first, named)
        assert form["step_id"] == "add_inverter_entities"

    async def test_a_typed_model_picks_its_preset(self, hass, search, station, cloud):
        """The preset for a model that is not listed names none to the cloud."""
        entry, search.answers = station(inverters=[]), [[COLLECTOR], [COLLECTOR]]
        generic = {"preset_id": "anenji-smartess-v1"}
        form = await configure(hass, entry, self.ADD[0], generic)
        await configure(
            hass,
            entry,
            self.ADD[0],
            generic,
            {"inverter_serial": SERIAL, "model_id": "anenji_ges_12kw"},
        )
        (field,) = [v for k, v in form["data_schema"].schema.items() if k == "model_id"]
        models = {option["value"] for option in field.config["options"]}
        assert "anenji_ges_12kw" in models and "anern_evo_6200" not in models
        assert field.config["custom_value"]
        sent = cloud.add_inverter.await_args.kwargs
        assert sent["preset_id"] == "anenji-ges-12kw-smartess-v1"
        assert sent["model_id"] is None, "the route answers 400 to it"

    @pytest.mark.parametrize("model", sorted(CLOUD_STICK_MODELS))
    async def test_a_model_that_the_route_takes_is_sent(self, hass, search, station, cloud, model):
        """Also when no preset has it."""
        entry, search.answers = station(inverters=[]), [[COLLECTOR]]
        generic = [{"id": "anenji-smartess-v1", "brand": "Anenji"}]
        with patch(CF + "_collector_presets", return_value=generic):
            await self.type_model(hass, entry, model)
        sent = cloud.add_inverter.await_args.kwargs
        assert (sent["preset_id"], sent["model_id"]) == ("anenji-smartess-v1", model)

    @pytest.mark.parametrize("model", ["my inverter", "anenji_anj_12kw"])
    async def test_any_other_is_not_sent(self, hass, search, station, cloud, model):
        """The route answers 400, and the inverter would not be read at all."""
        entry, search.answers = station(inverters=[]), [[COLLECTOR]]
        await self.type_model(hass, entry, model)
        sent = cloud.add_inverter.await_args.kwargs
        assert (sent["preset_id"], sent["model_id"]) == ("anenji-smartess-v1", None)

    async def type_model(self, hass, entry, model):
        generic = {"preset_id": "anenji-smartess-v1"}
        pick = {"inverter_serial": SERIAL, "model_id": model}
        return await configure(hass, entry, self.ADD[0], generic, pick)

    @pytest.mark.parametrize(
        ("body", "reason"), [(TOO_OLD, "addon_too_old"), ({"error": "full"}, "add_refused")]
    )
    async def test_a_refusal_is_told(self, hass, search, station, cloud, body, reason):
        entry, search.answers = station(), [[STICK]]
        cloud.add_inverter.side_effect = AddInverterRefused(
            422, body.get("code"), body["error"], body
        )
        result = await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        assert (result["type"], result["reason"]) == (FlowResultType.ABORT, reason)
        assert len(entry.data["inverters"]) == 1

    @pytest.mark.parametrize(
        ("preset", "stick", "pick", "number"),
        [
            (EVO_6200, STICK, {"collector_pn": PN}, {"collectorPn": PN}),
            (ANENJI, COLLECTOR, {"inverter_serial": SERIAL}, {"collectorSerial": SERIAL}),
        ],
    )
    async def test_the_cloud_learns_the_stick_that_was_picked(
        self, hass, search, station, cloud, preset, stick, pick, number
    ):
        """It continues the old inverter when it knows the stick (D-4281)."""
        entry, search.answers = station(inverters=[]), [[stick]]
        await configure(hass, entry, self.ADD[0], {"preset_id": preset}, pick)
        assert cloud.add_inverter.await_args.kwargs["stick"] == number

    async def test_a_number_that_was_not_found_is_not_sent(self, hass, search, station, cloud):
        entry, search.answers = station(inverters=[]), [[STICK]]
        flow = config_flow.SvitgridOptionsFlow(entry)
        flow.hass, flow._add_preset = hass, load_bundled_preset(EVO_6200)
        flow._eybond_found = [STICK]
        await flow.async_step_eybond_collector({"collector_pn": OTHER_PN})
        assert cloud.add_inverter.await_args.kwargs["stick"] == {}

    async def test_the_number_stays_here_with_the_cloud_copy_off(
        self, hass, search, station, cloud
    ):
        entry = station(inverters=[], cloud_ingest_enabled=False)
        search.answers = [[STICK]]
        await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        assert cloud.add_inverter.await_args.kwargs["stick"] == {}

    async def test_an_old_inverter_keeps_its_id(self, hass, search, station, cloud):
        """It can come from a board, so without the `ha-`."""
        entry, search.answers = station(), [[STICK]]
        cloud.add_inverter.return_value = inverter("Xq7bOldBoardId", EVO_6200)
        await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        assert [i["inverter_id"] for i in entry.data["inverters"]] == [
            "ha-anenji",
            "Xq7bOldBoardId",
        ]

    @pytest.mark.parametrize("config", [None, {"protocol": "eybond_at", "listen_port": 8900}])
    async def test_one_that_is_here_without_its_stick_gets_it(
        self, hass, search, station, cloud, config
    ):
        old = {"inverter_id": "old", "entity_map": {"batterySoc": "sensor.soc"}}
        entry = station(inverters=[old | ({"harvest_config": config} if config else {})])
        search.answers = [[STICK]]
        cloud.add_inverter.return_value = inverter("old", EVO_6200)
        result = await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        (one,) = entry.data["inverters"]
        assert one["harvest_config"]["collector_pn"] == PN
        assert (one["entity_map"], one["model"]) == (old["entity_map"], "EVO-6200")

    async def test_one_that_is_read_through_another_stick_stays(self, hass, search, station, cloud):
        """Its stick was replaced by edit, and the cloud has not taken over the
        number of the new one yet. Two inverters never share an id, and the
        working one is not lost."""
        entry, search.answers = station(), [[STICK]]
        before = dict(entry.data)
        cloud.add_inverter.return_value = inverter("ha-anenji", EVO_6200)
        result = await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "stick_of_another")
        assert result["description_placeholders"]["inverter"] == "Anenji ANJ-6200"
        assert dict(entry.data) == before

    async def test_one_that_a_board_reads_is_not_added(self, hass, search, station, cloud):
        """The setup leaves the ids of an adopted board to the board, so this one
        would be in the list and never be read."""
        entry, search.answers = station(), [[STICK]]
        before = dict(entry.data)
        state = SimpleNamespace(edge_boxes={"b": SimpleNamespace(inverter_ids=["onBoard"])})
        hass.data[DOMAIN] = {"keystore": SimpleNamespace(load=AsyncMock(return_value=state))}
        cloud.add_inverter.return_value = inverter("onBoard", EVO_6200)
        result = await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "add_refused")
        assert result["description_placeholders"] == {"reason": "INVERTER_ON_A_BOARD"}
        assert dict(entry.data) == before

    async def test_a_replaced_stick_is_picked_by_edit(self, hass, search, station, cloud):
        entry, search.answers = (
            station(),
            [[DiscoveredCollector("7", "10.0.0.7", 11, OutputMode(0), "")]],
        )
        await configure(
            hass,
            entry,
            {"next_step_id": "edit_inverter"},
            {"inverter_id": "ha-anenji"},
            {"inverter_serial": "7"},
        )
        config = entry.data["inverters"][0]["harvest_config"]
        assert (config["inverter_serial"], config["listen_port"]) == ("7", 8900)
        cloud.add_inverter.assert_not_awaited()

    async def test_the_current_stick_can_stay(self, hass, search, station):
        entry, search.answers = station(), [[], [COLLECTOR]]
        before = dict(entry.data)
        edit = ({"next_step_id": "edit_inverter"}, {"inverter_id": "ha-anenji"})
        menu = await configure(hass, entry, *edit)
        assert menu["menu_options"] == ["eybond_search_again", "eybond_network", "eybond_keep"]
        kept = await configure(hass, entry, *edit, {"other": "keep"})
        assert kept["type"] is FlowResultType.CREATE_ENTRY
        assert dict(entry.data) == before

    async def test_a_new_stick_is_looked_for_everywhere(self, hass, search, station, cloud):
        """The stored address is that of the Anenji. The hub does not start
        when the two differ, so the wide list is stored for both."""
        entry = station()
        inverter = entry.data["inverters"][0]
        narrow = {"announce_target": "10.0.0.7", "advertised_ip": "10.0.0.2"}
        config = inverter["harvest_config"] | narrow
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "inverters": [inverter | {"harvest_config": config}]}
        )
        search.answers = [[STICK]]
        await configure(hass, entry, *self.ADD)
        assert entry.data["inverters"][0]["harvest_config"] == config
        wide = f"10.0.0.7,{BROADCAST}"
        assert search.calls[0]["harvest_config"]["announce_target"] == wide
        search.answers = [[STICK]]
        await configure(hass, entry, *self.ADD, {"collector_pn": PN})
        old, new = (i["harvest_config"] for i in entry.data["inverters"])
        assert old == {k: v for k, v in config.items() if k != "advertised_ip"} | {
            "announce_target": wide
        }
        assert hub_config_from([old, new]).announce_target == wide

    @pytest.mark.parametrize(
        ("local", "before", "typed", "after"),
        [
            ("10.0.0.2", None, "10.0.0.2", None),
            ("10.0.7.2", None, "10.0.0.2", None),
            ("10.0.0.99", "10.0.0.2", None, "10.0.0.2"),
            ("10.0.0.99", "10.0.0.2", "10.0.0.99", None),
            ("10.0.0.2", "10.0.0.2", None, None),
            ("172.17.0.2", None, "10.0.0.2", "10.0.0.2"),
            ("172.17.0.2", "10.0.0.2", None, "10.0.0.2"),
        ],
        ids=[
            "it had none",
            "it had none, and another is typed",
            "it moved, and nobody typed",
            "it moved, and the owner typed",
            "it did not move yet",
            "a container",
            "a container that has one",
        ],
    )
    async def test_whose_address_is_stored(
        self, hass, search, station, cloud, local, before, typed, after
    ):
        entry = station()
        if before:
            inverter = entry.data["inverters"][0]
            config = inverter["harvest_config"] | {"advertised_ip": before}
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "inverters": [inverter | {"harvest_config": config}]}
            )
        network = [{"other": "network"}, {"advertised_ip": typed, "collector_ip": "10.0.0.8"}]
        search.answers = [[STICK], [STICK]]
        running = patch.object(
            config_flow.SvitgridOptionsFlow, "_eybond_running_hub", return_value=object()
        )
        with home_assistant_at(local), running:
            await configure(
                hass, entry, *self.ADD, *(network if typed else ()), {"collector_pn": PN}
            )
        for inverter in entry.data["inverters"]:
            assert inverter["harvest_config"].get("advertised_ip") == after
        # A running hub announces its stored address unless told otherwise.
        told = search.calls[-1]["harvest_config"].get("advertised_ip")
        assert told == (typed or after)

    async def test_one_finished_without_its_stick_gets_it_by_edit(self, hass, search, station):
        late = {"inverter_id": "ha-late", "preset_id": EVO_6200, "entity_map": {}}
        entry, search.answers = station(inverters=[late]), [[STICK]]
        await configure(
            hass,
            entry,
            {"next_step_id": "edit_inverter"},
            {"inverter_id": "ha-late"},
            {"collector_pn": PN},
        )
        assert entry.data["inverters"][0]["harvest_config"]["collector_pn"] == PN

    async def test_a_station_without_an_account_is_not_offered_it(self, hass, station):
        menu = await configure(hass, station(local_only=True))
        assert "add_collector_inverter" not in menu["menu_options"]


@pytest.mark.parametrize("path", ["strings.json", "translations/en.json", "translations/uk.json"])
def test_every_new_screen_has_its_text(path):
    base = pathlib.Path(config_flow.__file__).parent
    data = json.loads((base / path).read_text(encoding="utf-8"))
    ways = {"search_again", "network", "later", "keep"}
    assert set(data["selector"]["eybond_other"]["options"]) == ways
    assert "{inverter}" in data["issues"]["stick_not_chosen"]["title"]
    for section, last in (("config", "eybond_later"), ("options", "eybond_keep")):
        assert data[section]["error"]["required"]
        for step in ("wrong_battery", "wrong_stick", "no_pn", "unknown", "nothing"):
            menu = data[section]["step"][f"eybond_{step}"]["menu_options"]
            assert set(menu) == {"eybond_search_again", "eybond_network", last}
    steps = {
        "eybond_collector",
        "eybond_wrong_battery",
        "eybond_wrong_stick",
        "eybond_no_pn",
        "eybond_unknown",
        "eybond_nothing",
    }
    for section in ("config", "options"):
        assert steps <= set(data[section]["step"])
        assert "{inverter}" in data[section]["progress"]["eybond_search"]
        assert "{minimum}" in data[section]["abort"]["addon_too_old"]
        for step in steps:
            text = data[section]["step"][step]["description"]
            assert set(re.findall(r"{(\w+)}", text)) <= {"inverter", "stick", "battery"}
    for step in ("eybond_network", "eybond_network_silent", "eybond_network_unheard"):
        text = data["options"]["step"][step]["description"]
        assert "only for this search" in text or "лише під час цього пошуку" in text
    doors = data["options"]["step"]["init"]["menu_options"]
    assert "add_collector_inverter" in doors
    # This door leads to a stick too.
    assert re.search("Wi-Fi[ -](stick|стік)", doors["add_inverter"])
    for section in ("config", "options"):
        # Also shown when nothing was added yet.
        nothing = data[section]["step"]["eybond_nothing"]["description"]
        assert "already added" not in nothing and "уже доданих" not in nothing
