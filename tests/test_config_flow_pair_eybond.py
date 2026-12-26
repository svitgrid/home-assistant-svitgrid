"""The recommended pairing path must set up an EyBond collector too.

Before this, collector setup lived only behind "Set up direct inverter
connection manually" -- an advanced menu entry. A real user picking
"Pair with the Svitgrid mobile app" and choosing the SmartESS-collector preset
in the app got an integration that paired cleanly and then read nothing: no
listener, no announce, no routing serial.

The app already tells us which inverter this is, and the preset says how it is
read (``protocolId``). So the flow can ask the collector questions itself,
after finalize, instead of making the user find the advanced path.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.svitgrid.config_flow import SvitgridConfigFlow
from custom_components.svitgrid.eybond_at.register_map import OutputMode
from custom_components.svitgrid.eybond_at.setup import DiscoveredCollector

EYBOND_PRESET = {
    "id": "anenji-smartess-v1",
    "version": "1",
    "brand": "Anenji",
    "model": "Hybrid (SmartESS collector)",
    "phases": 1,
    "hasBattery": True,
    "pvStrings": 2,
    "protocolId": "home_assistant_eybond",
    "entityMap": {},
    "commands": [],
}
RELAY_PRESET = {**EYBOND_PRESET, "id": "anenji-generic-v1", "protocolId": "home_assistant"}

SERIAL = "99432604107106"


def _make_flow(hass: HomeAssistant, *, preset_id: str | None) -> SvitgridConfigFlow:
    flow = SvitgridConfigFlow()
    flow.hass = hass
    flow._signing_key_id = "ha-sk"
    flow._private_key = ec.generate_private_key(ec.SECP256R1())
    flow._public_key_hex = "04" + "a" * 128
    flow._final_payload = {
        "edgeDeviceId": "ed-h",
        "hardwareId": "ha-78a3a28be0ca",
        "apiKey": "k",
        "householdId": "h",
        "presetId": preset_id,
        "trustedKeys": [{"keyId": "ha-home-01", "publicKeyHex": "04" + "a" * 128}],
        "entityMap": {},
        "brand": "Anenji",
        "model": "Hybrid (SmartESS collector)",
        "phases": 1,
        "hasBattery": False,
        "pvStrings": 1,
        "commands": [],
    }
    return flow


def _mock_preset(preset: dict | None):
    """Patch the client the flow uses to look a preset up by id."""
    inst = MagicMock()
    inst.get_preset = AsyncMock(return_value=preset)
    return patch(
        "custom_components.svitgrid.config_flow.SvitgridApiClient",
        new=MagicMock(return_value=inst),
    ), inst


def _mock_discovery(collectors):
    return patch(
        "custom_components.svitgrid.config_flow.discover_collectors",
        new=AsyncMock(return_value=collectors),
    )


def _on_lan():
    """Pretend Home Assistant is on the LAN, so no network form is needed."""
    return patch(
        "custom_components.svitgrid.config_flow.default_local_ip",
        new=MagicMock(return_value="192.168.1.34"),
    )


@pytest.mark.asyncio
async def test_a_collector_preset_asks_which_inverter(hass: HomeAssistant) -> None:
    flow = _make_flow(hass, preset_id="anenji-smartess-v1")
    preset_patch, client = _mock_preset(EYBOND_PRESET)
    found = [
        DiscoveredCollector(
            serial=SERIAL,
            address="192.168.1.116",
            protocol_number=11,
            firmware="7803_A6260126v1",
            output_mode=OutputMode.SINGLE,
        )
    ]

    with preset_patch, _on_lan(), _mock_discovery(found):
        result = await flow.async_step_pair_finalize()

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "eybond_collector"
    client.get_preset.assert_awaited_once_with("anenji-smartess-v1")


@pytest.mark.asyncio
async def test_the_picked_collector_reaches_the_created_entry(hass: HomeAssistant) -> None:
    """The whole point: the serial the user picked must survive into the entry.

    It is the hub's ONLY routing key -- lose it and the inverter never
    publishes, with nothing in the log to say why.
    """
    flow = _make_flow(hass, preset_id="anenji-smartess-v1")
    preset_patch, client = _mock_preset(EYBOND_PRESET)
    found = [
        DiscoveredCollector(
            serial=SERIAL,
            address="192.168.1.116",
            protocol_number=11,
            firmware="7803_A6260126v1",
            output_mode=OutputMode.SINGLE,
        )
    ]

    with preset_patch, _on_lan(), _mock_discovery(found):
        await flow.async_step_pair_finalize()
        result = await flow.async_step_eybond_collector(
            {"inverter_serial": SERIAL, "model_id": "anenji_anj_6200"}
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # Finishing re-enters pair_finalize. Nothing may ask a second time: the
    # collected config is what stops it, so a regression here shows up as a
    # repeated question or, worse, unbounded recursion.
    assert client.get_preset.await_count == 1
    inverter = result["data"]["inverters"][0]
    assert inverter["harvest_config"]["protocol"] == "eybond_at"
    assert inverter["harvest_config"]["inverter_serial"] == SERIAL


@pytest.mark.asyncio
async def test_the_picker_fields_survive_a_cloud_config_in_the_inverters_array(
    hass: HomeAssistant,
) -> None:
    """`/finalize` can describe the collector twice: flat and inside
    `inverters[0]`. The array copy must not replace what the picker collected.

    The cloud copy carries no inverter_serial, so letting it win leaves the
    hub with no routing key and the inverter never publishes.
    """
    flow = _make_flow(hass, preset_id=None)
    cloud = {"protocol": "eybond_at", "port": 8899, "slaveId": 1, "modelId": "anenji_anj_6200"}
    flow._final_payload["harvestConfig"] = dict(cloud)
    flow._final_payload["inverters"] = [
        {"inverterId": "ha-78a3a28be0ca", "entityMap": {}, "harvestConfig": dict(cloud)}
    ]
    flow._harvest_config = {
        "protocol": "eybond_at",
        "listen_port": 8899,
        "slave_id": 1,
        "model_id": "",
        "inverter_serial": SERIAL,
        "advertised_ip": "192.168.1.34",
    }

    result = await flow.async_step_pair_finalize()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    cfg = result["data"]["inverters"][0]["harvest_config"]
    assert cfg["inverter_serial"] == SERIAL
    assert cfg["advertised_ip"] == "192.168.1.34"
    # A blank picker model id is a gap, so the cloud's fills it.
    assert cfg["model_id"] == "anenji_anj_6200"
    assert "modelId" not in cfg


@pytest.mark.asyncio
async def test_a_relay_preset_still_finishes_without_asking(hass: HomeAssistant) -> None:
    """Regression guard: every other preset must be untouched by this."""
    flow = _make_flow(hass, preset_id="anenji-generic-v1")
    preset_patch, _ = _mock_preset(RELAY_PRESET)

    with preset_patch, _on_lan():
        result = await flow.async_step_pair_finalize()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert "harvest_config" not in result["data"]["inverters"][0]


@pytest.mark.asyncio
async def test_a_preset_lookup_that_fails_does_not_break_pairing(hass: HomeAssistant) -> None:
    """Fail OPEN. The pairing itself already succeeded server-side.

    Aborting here would leave the household with an edge device and an
    inverter in the cloud and no integration on this side -- a state the user
    can only escape by deleting things they cannot see.
    """
    flow = _make_flow(hass, preset_id="not-bundled-v1")
    preset_patch, _ = _mock_preset(None)

    with preset_patch, _on_lan():
        result = await flow.async_step_pair_finalize()

    assert result["type"] == FlowResultType.CREATE_ENTRY


@pytest.mark.asyncio
async def test_a_failed_lookup_still_asks_for_a_bundled_collector(hass: HomeAssistant) -> None:
    """Without the question the inverter was created and never read."""
    flow = _make_flow(hass, preset_id="anenji-smartess-v1")
    preset_patch, _ = _mock_preset(None)

    with preset_patch, _on_lan(), _mock_discovery([]):
        result = await flow.async_step_pair_finalize()
        await hass.async_block_till_done()

    assert result["step_id"] in ("eybond_search", "eybond_nothing")


@pytest.mark.asyncio
async def test_no_preset_at_all_is_not_a_lookup(hass: HomeAssistant) -> None:
    """Manual pairings carry presetId None; asking the API for None would 404."""
    flow = _make_flow(hass, preset_id=None)
    preset_patch, client = _mock_preset(EYBOND_PRESET)

    with preset_patch, _on_lan():
        result = await flow.async_step_pair_finalize()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    client.get_preset.assert_not_awaited()


class TestTheModelIsNotAskedTwice:
    """The app already asked which model this is. Asking again is a bug.

    `_eybond_known_model_id` existed and was used to FILL the value, but the
    picker's schema still listed model_id as Required -- so the field appeared
    anyway and the answer was mandatory. Filling a field the user must still
    type is not the same as not asking.
    """

    async def test_the_picker_omits_model_id_when_the_preset_named_one(self, hass):
        flow = _make_flow(hass, preset_id="anenji-anj-6200-smartess-v1")
        preset = {
            **EYBOND_PRESET,
            "id": "anenji-anj-6200-smartess-v1",
            "modelId": "anenji_anj_6200",
        }
        preset_patch, _ = _mock_preset(preset)
        found = [
            DiscoveredCollector(
                serial=SERIAL,
                address="192.168.1.116",
                protocol_number=11,
                firmware="fw",
                output_mode=OutputMode.SINGLE,
            )
        ]

        with preset_patch, _on_lan(), _mock_discovery(found):
            result = await flow.async_step_pair_finalize()

        assert result["step_id"] == "eybond_collector"
        assert "model_id" not in result["data_schema"].schema
        assert "inverter_serial" in {str(k) for k in result["data_schema"].schema}

    async def test_the_model_id_comes_from_the_preset_not_its_document_id(self, hass):
        """`anenji_anj_6200` is a reading-core catalogue key. The preset id
        `anenji-anj-6200-smartess-v1` is not, and slugging it produces a
        string that matches nothing."""
        flow = _make_flow(hass, preset_id="anenji-anj-6200-smartess-v1")
        preset = {
            **EYBOND_PRESET,
            "id": "anenji-anj-6200-smartess-v1",
            "modelId": "anenji_anj_6200",
        }
        preset_patch, _ = _mock_preset(preset)
        found = [
            DiscoveredCollector(
                serial=SERIAL,
                address="192.168.1.116",
                protocol_number=11,
                firmware="fw",
                output_mode=OutputMode.SINGLE,
            )
        ]

        with preset_patch, _on_lan(), _mock_discovery(found):
            await flow.async_step_pair_finalize()
            result = await flow.async_step_eybond_collector({"inverter_serial": SERIAL})

        cfg = result["data"]["inverters"][0]["harvest_config"]
        assert cfg["model_id"] == "anenji_anj_6200"

    async def test_a_preset_with_no_model_id_still_asks(self, hass):
        # The "model not listed" fallback names none, so there is nothing to
        # fill and the question is honest.
        flow = _make_flow(hass, preset_id="anenji-smartess-v1")
        preset_patch, _ = _mock_preset(EYBOND_PRESET)  # no modelId key
        found = [
            DiscoveredCollector(
                serial=SERIAL,
                address="192.168.1.116",
                protocol_number=11,
                firmware="fw",
                output_mode=OutputMode.SINGLE,
            )
        ]

        with preset_patch, _on_lan(), _mock_discovery(found):
            result = await flow.async_step_pair_finalize()

        assert "model_id" in {str(k) for k in result["data_schema"].schema}


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.parametrize(("protocol", "pv", "load"), [(3, 1240, 341), (5, 430, 341), (6, 430, 901)])
async def test_com_a11_pair_poll_and_refresh_after_reconnect(hass, protocol, pv, load):
    """Route the first poll and both settings snapshots by the serial HA saves."""
    from custom_components.svitgrid.executors.smg_settings_executor import (
        EybondSmgSettingsExecutor,
        NoCollectorConnected,
    )
    from custom_components.svitgrid.eybond_at.harvest import poll_once
    from custom_components.svitgrid.eybond_at.reader import EybondAtReader
    from custom_components.svitgrid.eybond_at.setup import snapshot_collectors
    from tests.test_eybond_at_end_to_end import (
        CAPTURED_REGISTERS,
        FakeAnenji,
        connected_link,
        wait_for,
    )

    # Reuse only the serial. Protocols 5 and 6 have no confirmed model fingerprint.
    registers = {
        **{r: CAPTURED_REGISTERS[r] for r in range(186, 193)},
        171: 0x7300 if protocol == 3 else 0,
        184: protocol,
        254: 901,
        277: 532,
        279: 0xFDEC,
        280: 77,
        340: 0xFF9C,
        348: 341,
        353: 430,
        391: 810,
        679: 0,
    }
    first = FakeAnenji(registers)
    second = FakeAnenji({**registers, 679: 1})
    hub = await connected_link(first)
    try:
        assert await wait_for(lambda: hub.session_for(SERIAL) is not None)
        found = snapshot_collectors(hub)
        assert [c.protocol_number for c in found] == [protocol]
        flow = _make_flow(hass, preset_id=EYBOND_PRESET["id"])
        preset_patch, _ = _mock_preset(EYBOND_PRESET)
        with preset_patch, _on_lan(), _mock_discovery(found):
            await flow.async_step_pair_finalize()
            result = await flow.async_step_eybond_collector(
                {"inverter_serial": found[0].serial, "model_id": "anenji"}
            )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        inverter = result["data"]["inverters"][0]
        serial = inverter["harvest_config"]["inverter_serial"]
        assert serial == SERIAL
        store = AsyncMock()
        payload = await poll_once(
            reader=EybondAtReader(hub.session_for(serial)),
            inverter_id=inverter["inverter_id"],
            store=store,
        )
        store.append.assert_awaited_once()
        assert store.append.await_args.args[0] == payload
        assert payload["pvPower"] == pv
        assert payload["loadPower"] == load
        assert payload["gridPower"] == -100
        assert payload["batterySoc"] == 77
        executor = EybondSmgSettingsExecutor(hub=hub, inverter_serial=serial)

        async def backlight():
            body = await executor.read_sync_body()
            assert body["protocolNumber"] == protocol
            words = {
                block["startRegister"] + i: word
                for block in body["blocks"]
                for i, word in enumerate(block["registers"])
            }
            return words[679]

        assert await backlight() == 0
        await first.close()
        assert await wait_for(lambda: hub.session_for(serial) is None)
        with pytest.raises(NoCollectorConnected):
            await executor.read_sync_body()
        await second.connect(hub.listen_port)
        assert await wait_for(lambda: hub.session_for(serial) is not None)
        assert await backlight() == 1
        assert first.writes == second.writes == []
    finally:
        await first.close()
        await second.close()
        await hub.stop()
