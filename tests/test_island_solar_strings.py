"""The app hands Home Assistant each inverter's string setup (svitgrid D-2155).

The island runs the cloud's string-outage rule, which needs every string's
`peakPowerWp`. The app sends `solarConfig.strings` to
`POST /api/svitgrid/island/solar-strings`, signed as the other true-island
writes are, when the owner saves the strings and when a station moves to Home
Assistant. Home Assistant keeps the id and `peakPowerWp` of each string, and the
status advertises `string_outage` so the app knows it may send them.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.island_lan import (
    CAPABILITIES,
    SvitgridEdgeAdoptView,
    SvitgridIslandSolarStringsView,
    SvitgridIslandStatusView,
)
from custom_components.svitgrid.keystore import SvitgridKeystore
from custom_components.svitgrid.signing import compute_key_id, generate_keypair, sign_payload
from custom_components.svitgrid.solar_strings import (
    SolarStringsStore,
    solar_strings_if_readable,
    solar_strings_store,
)

ISLAND_KEY = "p" * 43
NOW_MS = 1_760_000_000_000
TWO = [{"id": "PV1", "peakPowerWp": 3000}, {"id": "PV2", "peakPowerWp": 2700}]


class _Req:
    def __init__(self, hass, body=None, *, island_key: str | None = ISLAND_KEY):
        self.app = {"hass": hass}
        self.headers = {"X-Island-Key": island_key} if island_key else {}
        self.query: dict = {}
        self._body = body

    async def json(self):
        return self._body


def _body(resp) -> dict:
    return json.loads(resp.body)


class _Admin:
    def __init__(self) -> None:
        self.priv, self.pub = generate_keypair()
        self.key_id = compute_key_id(self.pub)

    def request(self, action="solar_strings", **fields) -> dict:
        signed = {"action": action, "nonce": uuid.uuid4().hex, "ts": NOW_MS, **fields}
        return {
            "signingKeyId": self.key_id,
            "signedData": signed,
            "signature": sign_payload(signed, self.priv),
        }


@pytest.fixture(autouse=True)
def _pinned_clock():
    with patch("custom_components.svitgrid.island_lan._now_ms", return_value=NOW_MS):
        yield


async def _station(hass, *admins: _Admin) -> MockConfigEntry:
    ks = SvitgridKeystore(hass)
    await ks.save(
        api_key="cloud-api-key",
        public_key_hex="04" + "b" * 128,
        private_key_pem="pem",
        signing_key_id="ha-1",
        trusted_key_ids=[a.key_id for a in admins],
        trusted_public_keys_hex={a.key_id: a.pub for a in admins},
    )
    await ks.async_add_island_key("phone-1", ISLAND_KEY, label="Pixel 8")
    hass.data.setdefault(DOMAIN, {})["keystore"] = ks
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            "local_only": True,
            "cloud_ingest_enabled": False,
            "inverters": [{"inverter_id": "inv-1"}],
        },
    )
    entry.add_to_hass(hass)
    return entry


async def _post(hass, body, **kwargs):
    return await SvitgridIslandSolarStringsView().post(_Req(hass, body, **kwargs))


def test_the_status_advertises_string_outage():
    assert "string_outage" in CAPABILITIES


async def test_a_signed_layout_is_kept(hass: HomeAssistant):
    admin = _Admin()
    await _station(hass, admin)

    resp = await _post(
        hass,
        admin.request(
            inverterId="inv-1",
            inverterName="Deye",
            strings=[{**TWO[0], "azimuth": 180, "tilt": 30, "mpptChannel": 1}, TWO[1]],
        ),
    )

    assert resp.status == 200, _body(resp)
    assert _body(resp) == {"ok": True, "stringCount": 2}
    layout = (await solar_strings_store(hass)).layout("inv-1")
    # Only what the string alert and the reading pipeline read is kept.
    assert layout == {"strings": [{**TWO[0], "mpptChannel": 1}, TWO[1]], "inverterName": "Deye"}


async def test_the_layout_survives_a_restart(hass: HomeAssistant, hass_storage):
    admin = _Admin()
    await _station(hass, admin)
    await _post(hass, admin.request(inverterId="inv-1", strings=TWO))
    await (await solar_strings_store(hass)).flush()

    again = SolarStringsStore(hass)
    await again.load()

    assert again.layout("inv-1") == {"strings": TWO, "inverterName": None}


async def test_the_wired_input_survives_a_restart(hass: HomeAssistant, hass_storage):
    admin = _Admin()
    await _station(hass, admin)
    await _post(hass, admin.request(inverterId="inv-1", strings=[{"id": "PV1", "mpptChannel": 3}]))
    await (await solar_strings_store(hass)).flush()

    again = SolarStringsStore(hass)
    await again.load()

    assert again.layout("inv-1")["strings"] == [{"id": "PV1", "mpptChannel": 3}]


@pytest.mark.parametrize("channel", [None, "3", True, 0, 7, -1, 2.5, [3], {}])
async def test_a_wrong_input_reads_as_not_sent(hass: HomeAssistant, channel):
    """As the cloud reads it; the rest of the message counts."""
    admin = _Admin()
    await _station(hass, admin)

    resp = await _post(
        hass, admin.request(inverterId="inv-1", strings=[{**TWO[0], "mpptChannel": channel}])
    )

    assert resp.status == 200, _body(resp)
    assert (await solar_strings_store(hass)).layout("inv-1")["strings"] == [TWO[0]]


async def test_an_input_changed_after_the_signature_is_refused(hass: HomeAssistant):
    admin = _Admin()
    await _station(hass, admin)
    for before, after in (({"mpptChannel": 1}, {"mpptChannel": 3}), ({}, {"mpptChannel": 3})):
        body = admin.request(inverterId="inv-1", strings=[{**TWO[0], **before}])
        body["signedData"]["strings"] = [{**TWO[0], **after}]

        resp = await _post(hass, body)

        assert (resp.status, _body(resp)) == (403, {"error": "signature_invalid"})
    assert (await solar_strings_store(hass)).layout("inv-1") is None


async def test_the_first_callers_get_one_store(hass: HomeAssistant, hass_storage):
    """The first reading after a restart comes beside a message of the app: a
    second store would write over what the message changed."""
    hass_storage["svitgrid_solar_strings"] = {
        "version": 1,
        "key": "svitgrid_solar_strings",
        "data": {"inverters": {"inv-1": {"strings": TWO, "inverterName": None}}},
    }
    load = SolarStringsStore.load

    async def slow(self):
        await asyncio.sleep(0)
        await load(self)

    with patch.object(SolarStringsStore, "load", slow):
        one, two = await asyncio.gather(solar_strings_store(hass), solar_strings_store(hass))
    assert one is two
    assert two.layout("inv-1")["strings"] == TWO


async def test_an_empty_layout_clears_the_inverter(hass: HomeAssistant):
    """No panels, or the owner removed every string: nothing to check."""
    admin = _Admin()
    await _station(hass, admin)
    await _post(hass, admin.request(inverterId="inv-1", strings=TWO))

    resp = await _post(hass, admin.request(inverterId="inv-1", strings=[]))

    assert resp.status == 200
    assert (await solar_strings_store(hass)).layout("inv-1") is None


async def test_an_unsigned_layout_is_refused(hass: HomeAssistant):
    admin = _Admin()
    await _station(hass, admin)
    body = admin.request(inverterId="inv-1", strings=TWO)
    del body["signature"]

    resp = await _post(hass, body)

    assert resp.status == 400
    assert (await solar_strings_store(hass)).layout("inv-1") is None


async def test_a_layout_by_an_untrusted_key_is_refused(hass: HomeAssistant):
    await _station(hass, _Admin())

    resp = await _post(hass, _Admin().request(inverterId="inv-1", strings=TWO))

    assert resp.status == 403
    assert (await solar_strings_store(hass)).layout("inv-1") is None


async def test_a_layout_without_the_island_key_is_unauthorized(hass: HomeAssistant):
    admin = _Admin()
    await _station(hass, admin)

    resp = await _post(hass, admin.request(inverterId="inv-1", strings=TWO), island_key=None)

    assert resp.status == 401


async def test_another_action_is_refused(hass: HomeAssistant):
    admin = _Admin()
    await _station(hass, admin)

    resp = await _post(hass, admin.request(action="bms_report", inverterId="inv-1", strings=TWO))

    assert resp.status == 400


@pytest.mark.parametrize(
    "fields",
    [
        {"strings": TWO},
        {"inverterId": "inv-1"},
        {"inverterId": "inv-1", "strings": "PV1"},
        {"inverterId": "inv-1", "strings": [None]},
        {"inverterId": "inv-1", "strings": [{"id": "PV1", "peakPowerWp": "3000"}]},
        {"inverterId": "inv-1", "strings": [{"id": "PV1", "peakPowerWp": True}]},
        {"inverterId": "inv-1", "strings": [{"id": "PV1", "peakPowerWp": -1}]},
        {"inverterId": "inv-1", "strings": [{"id": 1, "peakPowerWp": 3000}]},
        {"inverterId": "inv-1", "strings": [{"peakPowerWp": 3000}] * 17},
        {"inverterId": "inv-1", "inverterName": 5, "strings": TWO},
    ],
)
async def test_a_malformed_layout_is_bad_request(hass: HomeAssistant, fields):
    admin = _Admin()
    await _station(hass, admin)

    resp = await _post(hass, admin.request(**fields))

    assert resp.status == 400
    assert (await solar_strings_store(hass)).layout("inv-1") is None


async def test_a_string_without_id_or_peak_power_is_kept_as_the_cloud_keeps_it(
    hass: HomeAssistant,
):
    admin = _Admin()
    await _station(hass, admin)

    resp = await _post(hass, admin.request(inverterId="inv-1", strings=[{"id": "PV1"}, {}]))

    assert resp.status == 200
    assert (await solar_strings_store(hass)).layout("inv-1")["strings"] == [{"id": "PV1"}, {}]


async def test_a_layout_for_an_inverter_this_station_does_not_serve_is_refused(
    hass: HomeAssistant,
):
    admin = _Admin()
    await _station(hass, admin)

    resp = await _post(hass, admin.request(inverterId="inv-9", strings=TWO))

    assert resp.status == 404
    assert _body(resp) == {"error": "unknown_inverter"}


async def test_a_corrupt_stored_file_reads_as_no_layout(hass: HomeAssistant, hass_storage):
    hass_storage["svitgrid_solar_strings"] = {
        "version": 1,
        "key": "svitgrid_solar_strings",
        "data": {"inverters": {"inv-1": {"strings": "PV1"}, "inv-2": 7}},
    }
    store = SolarStringsStore(hass)
    await store.load()

    assert store.layout("inv-1") is None
    assert store.layout("inv-2") is None


async def _status(hass, **kwargs):
    return await SvitgridIslandStatusView().get(_Req(hass, **kwargs))


async def test_the_status_tells_the_strings_as_stored(hass: HomeAssistant):
    """Any phone can then see that they are not the cloud's any more."""
    admin = _Admin()
    await _station(hass, admin)
    # None stored is an empty list. An older integration has no such key.
    assert _body(await _status(hass))["inverters"]["inv-1"]["strings"] == []

    strings = [{**TWO[0], "mpptChannel": 3}, {}, TWO[1]]
    await _post(hass, admin.request(inverterId="inv-1", inverterName="Deye", strings=strings))
    assert _body(await _status(hass))["inverters"]["inv-1"]["strings"] == strings

    await _post(hass, admin.request(inverterId="inv-1", strings=[]))
    assert _body(await _status(hass))["inverters"]["inv-1"]["strings"] == []


async def test_the_strings_are_told_to_the_island_key_only(hass: HomeAssistant):
    await _station(hass, _Admin())
    for key in (None, "wrong"):
        assert (await _status(hass, island_key=key)).status == 401


@pytest.fixture
def broken_store():
    """The file cannot be read. `stop()` ends that."""
    patcher = patch.object(SolarStringsStore, "load", side_effect=OSError("disk"))
    patcher.start()
    yield patcher
    patcher.stop()


async def test_an_adopt_answers_when_the_strings_cannot_be_kept(
    hass: HomeAssistant, broken_store, caplog
):
    """The box is kept by then, and the answer carries its pairing code."""
    admin = _Admin()
    await _station(hass, admin)
    inverter = {"inverterId": "inv-2", "modelId": "deye_sg05lp1", "strings": TWO}

    resp = await SvitgridEdgeAdoptView().post(
        _Req(hass, admin.request("edge_adopt", deviceId="EC-1", inverters=[inverter]))
    )

    assert resp.status == 200, _body(resp)
    assert _body(resp)["pairCode"]
    # What is stored is not known, which is not the same as none.
    for _ in range(2):
        adverts = _body(await _status(hass))["inverters"]
        assert "strings" not in adverts["inv-1"]
        assert "strings" not in adverts["inv-2"]
    told = [r.levelname for r in caplog.records if "solar strings" in r.getMessage()]
    assert told == ["WARNING"]

    broken_store.stop()
    hass.data[DOMAIN]["solar_strings"].retry_at = 0
    assert _body(await _status(hass))["inverters"]["inv-2"]["strings"] == []


async def test_each_outage_of_the_strings_is_logged_once(hass: HomeAssistant, caplog):
    def told():
        return len([r for r in caplog.records if "cannot be read" in r.getMessage()])

    with patch.object(SolarStringsStore, "load", side_effect=OSError("disk")):
        for _ in range(3):
            assert await solar_strings_if_readable(hass) is None
    assert told() == 1
    hass.data[DOMAIN]["solar_strings"].retry_at = 0
    assert (await solar_strings_if_readable(hass)).layout("inv-1") is None


async def test_a_file_that_cannot_be_read_is_left_alone_for_a_minute(hass: HomeAssistant):
    """Home Assistant logs a traceback at each try, and each reading was one."""
    clock = patch("custom_components.svitgrid.solar_strings.time.monotonic", return_value=1000.0)
    disk = patch.object(SolarStringsStore, "load", side_effect=OSError("disk"))
    with clock as now, disk as load:
        for _ in range(3):
            assert await solar_strings_if_readable(hass) is None
        with pytest.raises(OSError):  # a save by the app is refused, not lost
            await solar_strings_store(hass)
        now.return_value += 59
        assert await solar_strings_if_readable(hass) is None
        assert load.call_count == 1
        now.return_value += 1
        assert await solar_strings_if_readable(hass) is None
        assert load.call_count == 2
