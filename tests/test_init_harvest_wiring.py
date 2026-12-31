"""Task 11 wiring: an inverter carrying `harvest_config` spawns the direct
Modbus harvest loop (run_direct_harvest_loop) instead of the HA-entity
run_readings_loop. Inverters without harvest_config keep the entity loop."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.eybond_at.pi30_reader import PI30_MODELS
from custom_components.svitgrid.reading_store import ReadingStore

_ACTIVE_LIFECYCLE = {"state": "active", "reason": None, "since": None}

_MINIMAL_SPEC = {
    "modelId": "deye_sg04lp3",
    "version": 1,
    "protocol": "solarman_v5",
    "port": 8899,
    "defaultSlaveId": 1,
    "reads": [],
    "derivations": [],
}


@pytest.fixture(autouse=True)
def _stub_store_side_effects():
    with (
        patch.object(ReadingStore, "get_lifecycle", AsyncMock(return_value=_ACTIVE_LIFECYCLE)),
        patch.object(ReadingStore, "prune_inverters_not_in", AsyncMock(return_value=0)),
    ):
        yield


async def _journalled(hass, object_id):
    journal = hass.data[DOMAIN]["operations_journal"]
    return (await journal.async_list(object_id=object_id))["operations"]


def _make_entry(harvest_config):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="Svitgrid (harvest)",
        data={
            "api_base": "https://api.example.com",
            "api_key": "test-key",
            "edge_device_id": "ed-1",
            "household_id": "h-harvest",
            "signing_key_id": "ha-home-01",
            "private_key_pem": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----\n",
            "public_key_hex": "04" + "a" * 128,
            "trusted_keys": [],
            "inverters": [
                {
                    "inverter_id": "ha-xyz",
                    "entity_map": {"batterySoc": "sensor.soc"},
                    "command_recipes": [],
                    "command_config": {},
                    "brand": "Deye",
                    "model": "SG04LP3",
                    "phases": 3,
                    "has_battery": True,
                    "pv_strings": 2,
                    "preset_id": None,
                    "harvest_config": harvest_config,
                }
            ],
        },
        entry_id="entry-harvest",
    )


@pytest.mark.asyncio
async def test_harvest_config_spawns_direct_harvest_loop_not_entity_loop(
    hass, enable_custom_integrations
):
    from custom_components.svitgrid import async_setup_entry

    entry = _make_entry(
        {"model_id": "deye_sg04lp3", "host": "10.0.0.5", "port": 8899, "slave_id": 1}
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock) as rp,
        patch(
            "custom_components.svitgrid.run_direct_harvest_loop", new_callable=AsyncMock
        ) as harvest,
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(return_value=dict(_MINIMAL_SPEC))
        client.get_preset = AsyncMock(return_value=None)

        ok = await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True

    # The entity readings loop must NOT have been spawned for this inverter.
    assert rp.call_count == 0
    # The direct harvest loop WAS spawned exactly once.
    assert harvest.call_count == 1
    hk = harvest.call_args.kwargs
    assert hk["inverter_id"] == "ha-xyz"
    assert hk["cfg"]["model_id"] == "deye_sg04lp3"
    assert hk["spec_holder"] is not None
    assert hk["has_battery"] is True
    # The spec was loaded + parsed into a RegisterSpec on the holder.
    from custom_components.svitgrid.harvest.register_spec import RegisterSpec

    assert isinstance(hk["spec_holder"].spec, RegisterSpec)
    assert hk["spec_holder"].spec.model_id == "deye_sg04lp3"
    client.get_register_spec.assert_awaited_once_with("deye_sg04lp3")

    # The task is registered under readings_tasks (so shutdown cancels it) with
    # the harvest-specific name.
    entry_state = hass.data[DOMAIN][entry.entry_id]
    task = entry_state["readings_tasks"]["ha-xyz"]
    assert task is not None
    assert task.get_name() == "svitgrid_harvest_ha-xyz"


@pytest.mark.asyncio
async def test_spec_load_failure_does_not_crash_setup(hass, enable_custom_integrations):
    """load_spec is fail-open: a failed spec fetch for a model with no saved or
    bundled copy leaves spec_holder.spec=None and setup still completes (the
    loop idles until a spec exists)."""
    from custom_components.svitgrid import async_setup_entry

    entry = _make_entry({"model_id": "unbundled_model", "host": "10.0.0.5"})
    entry.add_to_hass(hass)

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock),
        patch(
            "custom_components.svitgrid.run_direct_harvest_loop", new_callable=AsyncMock
        ) as harvest,
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(side_effect=RuntimeError("network"))
        client.get_preset = AsyncMock(return_value=None)

        ok = await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True
    assert harvest.call_count == 1
    # Fail-open: holder.spec stays None, loop tolerates it.
    assert harvest.call_args.kwargs["spec_holder"].spec is None


@pytest.mark.asyncio
async def test_an_unreachable_cloud_harvests_with_the_bundled_spec(
    hass, enable_custom_integrations
):
    """Without the cloud, a bundled model still gets a spec, so the harvest
    loop reads instead of idling."""
    from custom_components.svitgrid import async_setup_entry
    from custom_components.svitgrid.harvest.register_spec import RegisterSpec

    entry = _make_entry({"model_id": "deye_sg04lp3", "host": "10.0.0.5"})
    entry.add_to_hass(hass)

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock),
        patch(
            "custom_components.svitgrid.run_direct_harvest_loop", new_callable=AsyncMock
        ) as harvest,
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(side_effect=RuntimeError("network"))
        client.get_preset = AsyncMock(return_value=None)

        ok = await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True
    spec = harvest.call_args.kwargs["spec_holder"].spec
    assert isinstance(spec, RegisterSpec)
    assert spec.model_id == "deye_sg04lp3"


@pytest.mark.asyncio
async def test_a_fetched_spec_is_saved_for_the_next_start(hass, enable_custom_integrations):
    from custom_components.svitgrid import async_setup_entry
    from custom_components.svitgrid.harvest.spec_source import RegisterSpecStore

    entry = _make_entry({"model_id": "deye_sg04lp3", "host": "10.0.0.5"})
    entry.add_to_hass(hass)

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_direct_harvest_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(return_value=dict(_MINIMAL_SPEC))
        client.get_preset = AsyncMock(return_value=None)

        assert await async_setup_entry(hass, entry) is True
        await hass.async_block_till_done()

    assert await RegisterSpecStore(hass).async_get("deye_sg04lp3") == _MINIMAL_SPEC


@pytest.mark.asyncio
async def test_config_entry_command_poller_receives_keystore(hass, enable_custom_integrations):
    """The config-entry command poller MUST be spawned with the keystore that
    async_setup_entry builds and stores in hass.data[DOMAIN]["keystore"].

    Regression: it was previously spawned with keystore=None, so the
    `enable_island` handler hit its `if keystore is None:` fail-closed guard and
    rejected every enable_island command with reason=keystore_unavailable — the
    "convert existing HA household to island" switch could never seed the island
    key. The key material is available in-scope; wire it through.
    """
    from custom_components.svitgrid import async_setup_entry

    # Relay inverter (no harvest_config) — the shared command poller is spawned
    # regardless of read path, so a plain entity-map inverter exercises it.
    entry = _make_entry(None)
    entry.add_to_hass(hass)

    with (
        patch("custom_components.svitgrid.run_readings_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_direct_harvest_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock) as poller,
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(return_value=dict(_MINIMAL_SPEC))
        client.get_preset = AsyncMock(return_value=None)

        ok = await async_setup_entry(hass, entry)
        await hass.async_block_till_done()

    assert ok is True
    assert poller.call_count == 1
    ks = poller.call_args.kwargs["keystore"]
    # The poller must get a real keystore — the SAME instance stored for the
    # island X-Island-Key validation path — not None.
    assert ks is not None
    assert ks is hass.data[DOMAIN]["keystore"]


@pytest.mark.asyncio
async def test_only_an_smg_inverter_gets_the_smg_settings(
    hass, enable_custom_integrations, tmp_path
):
    """An Anern shares the hub with an Anenji and has none of its registers.
    Each harvest loop gets its own routing key (svitgrid D-3743)."""
    from custom_components.svitgrid import async_setup_entry
    from custom_components.svitgrid.eybond_at.hub import EybondAtHub

    entry = _make_entry(None)
    base = {**entry.data["inverters"][0], "entity_map": {}}
    anenji = {"protocol": "eybond_at", "inverter_serial": "99432604107106"}
    anern = {
        "protocol": "eybond_at",
        "collector_pn": "E50000200000000001",
        "model_id": "anern_evo_6200",
    }
    inverters = [
        {**base, "inverter_id": "ha-anenji", "harvest_config": anenji},
        {**base, "inverter_id": "ha-anern", "harvest_config": anern},
        {**base, "inverter_id": "ha-late", "preset_id": "anern-evo-6200-smartess-v1"},
    ]
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "inverters": inverters})
    hass.config.config_dir = str(tmp_path)
    # A rule's deadline passed while Home Assistant was off.
    from custom_components.svitgrid.eybond_at.pi30_rules import Hold, Row
    from custom_components.svitgrid.pi30_holds import pi30_hold_store

    holds = pi30_hold_store(hass)
    before = Hold("cmd-1", 1_750_000_000_000, {"maxChargeCurrent": Row(60, (80,))})
    await holds.save("ha-anern", "max_charge_current", before, ())

    loop = "custom_components.svitgrid.eybond_at.setup.run_eybond_harvest_loop"
    with (
        patch.object(EybondAtHub, "start", AsyncMock()),
        patch.object(EybondAtHub, "stop", AsyncMock()),
        patch(loop, new_callable=AsyncMock) as harvest,
        patch(
            "custom_components.svitgrid.run_settings_sync_loop", new_callable=AsyncMock
        ) as settings_loop,
        patch("custom_components.svitgrid.run_command_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.run_sender_loop", new_callable=AsyncMock),
        patch("custom_components.svitgrid.register_views"),
        patch("custom_components.svitgrid.register_panel", new_callable=AsyncMock),
        patch("custom_components.svitgrid.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch("custom_components.svitgrid.SvitgridApiClient") as mock_cls,
    ):
        mock_cls.return_value.get_preset = AsyncMock(return_value=None)
        assert await async_setup_entry(hass, entry) is True
        await hass.async_block_till_done()

    state = hass.data[DOMAIN][entry.entry_id]
    executors = state["executors_by_inverter"]
    assert {k: type(e).__name__ for k, e in executors.items()} == {
        "ha-anenji": "EybondSmgSettingsExecutor",
        "ha-anern": "Pi30RuleExecutor",
    }
    # It is looked at from the start, and no command has to wait for that.
    for _ in range(100):
        hold, _ended = await holds.state("ha-anern", "max_charge_current")
        if hold.reached and await _journalled(hass, "ha-anern"):
            break
        await asyncio.sleep(0.02)
    assert hold.reached and hold.rows == before.rows
    row = (await _journalled(hass, "ha-anern"))[0]
    assert (row["command"], row["status"]) == ("restore_battery_charge_current", "failed")
    assert row["result"]["error"] == "pi30_stick_offline"
    deadlines = state["pi30_deadline_task"]
    assert not deadlines.done()
    # What a write read back is what the app is served next.
    state["settings_snapshots"]["ha-anern"] = {
        "inverter_id": "ha-anern",
        "model_id": "anern_evo_6200",
        "kind": "pi30",
        "body": {"protocol": "pi30", "qpiri": "old", "qflag": "EaDb"},
        "read_at": "2026-12-23T00:00:00Z",
    }
    executors["ha-anern"]._on_read_back("QFLAG", "EDab")
    snapshot = state["settings_snapshots"]["ha-anern"]
    assert snapshot["body"] == {"protocol": "pi30", "qpiri": "old", "qflag": "EDab"}
    assert snapshot["read_at"] > "2026-12-23T00:00:00Z"
    # What a command changed is reported by the loop that reports the rest.
    executors["ha-anern"]._on_changed()
    assert list(settings_loop.call_args.kwargs["reports"]._due) == ["ha-anern"]
    keys = [(c.kwargs["inverter_serial"], c.kwargs["collector_pn"]) for c in harvest.call_args_list]
    assert keys == [("99432604107106", None), (None, "E50000200000000001")]
    # A refresh reaches both loops, and waits for the writes of its inverter.
    triggers = state["read_now"]
    assert set(triggers) == {"ha-anenji", "ha-anern"}
    for call in harvest.call_args_list:
        inverter_id = call.kwargs["inverter_id"]
        assert call.kwargs["read_now"] is triggers[inverter_id]
        assert triggers[inverter_id].writes is executors[inverter_id].writes
        assert triggers[inverter_id].is_here() is False
    # The one that was finished without its stick is asked about.
    from homeassistant.helpers import issue_registry as ir

    assert [i for d, i in ir.async_get(hass).issues if d == DOMAIN] == [
        f"stick_not_chosen_{entry.entry_id}_ha-late"
    ]

    from custom_components.svitgrid import async_unload_entry

    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock()):
        await async_unload_entry(hass, entry)
    await asyncio.gather(deadlines, return_exceptions=True)
    assert deadlines.cancelled()
    assert pi30_hold_store(hass) is holds, "a reload keeps what the file has not taken"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [*sorted(PI30_MODELS), "anern_spi"])
async def test_an_anern_is_written_through_its_own_stick_alone(
    hass, enable_custom_integrations, tmp_path, model
):
    """Without one it would be taken for an Anenji, or for an inverter with a
    register spec (svitgrid D-3743). An SPI is written on no way at all."""
    from custom_components.svitgrid import async_setup_entry
    from custom_components.svitgrid.eybond_at.hub import EybondAtHub

    entry = _make_entry(None)
    base = {**entry.data["inverters"][0], "entity_map": {}}
    serial = {"protocol": "eybond_at", "inverter_serial": "99432604107106", "model_id": model}
    stick = {"protocol": "eybond_at", "collector_pn": "E50000200000000001", "model_id": model}
    direct = {"model_id": model, "host": "127.0.0.1", "port": 8899, "slave_id": 1}
    inverters = [
        {**base, "inverter_id": name, "harvest_config": config}
        for name, config in (("serial", serial), ("stick", stick), ("direct", direct))
    ]
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "inverters": inverters})
    hass.config.config_dir = str(tmp_path)

    init = "custom_components.svitgrid"
    with (
        patch.object(EybondAtHub, "start", AsyncMock()),
        patch.object(EybondAtHub, "stop", AsyncMock()),
        patch(f"{init}.eybond_at.setup.run_eybond_harvest_loop", new_callable=AsyncMock),
        patch(f"{init}.run_direct_harvest_loop", new_callable=AsyncMock),
        patch(f"{init}.run_settings_sync_loop", new_callable=AsyncMock),
        patch(f"{init}.run_command_loop", new_callable=AsyncMock),
        patch(f"{init}.run_mqtt_wake_loop", new_callable=AsyncMock),
        patch(f"{init}.run_sender_loop", new_callable=AsyncMock),
        patch(f"{init}.register_views"),
        patch(f"{init}.register_panel", new_callable=AsyncMock),
        patch(f"{init}.remove_panel"),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch(f"{init}.SvitgridApiClient") as mock_cls,
    ):
        client = mock_cls.return_value
        client.get_register_spec = AsyncMock(return_value=dict(_MINIMAL_SPEC))
        client.get_preset = AsyncMock(return_value=None)
        assert await async_setup_entry(hass, entry) is True
        await hass.async_block_till_done()

        state = hass.data[DOMAIN][entry.entry_id]
        assert {k: type(e).__name__ for k, e in state["executors_by_inverter"].items()} == {
            "serial": "LockedExecutor",
            "stick": "LockedExecutor" if model == "anern_spi" else "Pi30RuleExecutor",
            "direct": "LockedExecutor",
        }
        from custom_components.svitgrid import async_unload_entry

        with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock()):
            await async_unload_entry(hass, entry)
