"""Which stick Home Assistant read, told to the cloud (svitgrid D-4281).

The cloud continues the old inverter when the owner adds it again through the
same stick. The number comes from a connected stick, never from the setup.
"""

from __future__ import annotations

import pytest

from custom_components.svitgrid.stick_number import stick_number

from .test_anern_settings import BODY, CONFIG, MODEL, PN, Api, Executor, station, tick
from .test_settings_island import (
    DeviceIdentity,
    _FakeApiClient,
    _FakeHass,
    _Hub,
    _native_smg,
    _Session,
    settings_sync_tick,
)


@pytest.mark.parametrize(
    ("field", "value", "sent"),
    [
        ("collectorPn", PN, PN),
        ("collectorPn", f" {PN}\r", PN),
        ("collectorPn", PN[:-1], None),
        ("collectorPn", PN + "1", None),
        ("collectorPn", PN[:9] + " " + PN[10:], None),
        ("collectorPn", PN[:9] + "é" + PN[10:], None),
        ("collectorPn", PN[:9] + "\x7f" + PN[10:], None),
        ("collectorPn", None, None),
        ("collectorPn", "", None),
        ("collectorSerial", "1", "1"),
        ("collectorSerial", "9" * 31, "9" * 31),
        ("collectorSerial", "9" * 32, None),
        ("collectorSerial", "9 9", None),
        ("collectorSerial", 99432604107106, None),
    ],
)
def test_only_a_number_that_the_cloud_takes(field, value, sent):
    assert stick_number(field, value) == ({field: sent} if sent else {})


async def test_an_anern_is_sent_with_the_pn_that_its_session_told():
    api, cache = Api(), {}
    hass, entry = station(Executor(snapshot=BODY | {"collectorPn": PN}))
    snapshot = await tick(hass, entry, api, cache=cache)
    assert [s["body"] for s in api.sent] == [BODY | {"collectorPn": PN}]
    assert snapshot["body"] == BODY, "nothing new is kept or served here"
    await tick(hass, entry, api, cache=cache)
    assert len(api.sent) == 1, "today's rhythm"


async def test_the_pn_of_the_setup_is_never_sent():
    api = Api()
    hass, entry = station(Executor())
    assert entry.data["inverters"][0]["harvest_config"]["collector_pn"] == PN
    await tick(hass, entry, api)
    assert [s["body"] for s in api.sent] == [BODY]


async def test_a_number_that_the_cloud_refuses_holds_nothing_up():
    api = Api()
    config = CONFIG | {"collector_pn": "R001"}
    hass, entry = station(Executor(snapshot=BODY | {"collectorPn": "R001"}), config)
    await tick(hass, entry, api)
    assert [(s["model_id"], s["body"]) for s in api.sent] == [(MODEL, BODY)]


async def test_an_anern_without_the_cloud_copy():
    api = Api()
    hass, entry = station(Executor(snapshot=BODY | {"collectorPn": PN}))
    assert (await tick(hass, entry, api, cloud=False))["body"] == BODY
    assert api.sent == []


@pytest.mark.parametrize("serial", ["SN1", None])
async def test_an_anenji_is_sent_with_the_serial_of_its_session(serial):
    """A test hub answers for SN1 also when the session tells no serial."""
    session = _Session({184: 4})
    session.identity = DeviceIdentity(4, 0x8401, "SN1", "bench")
    session.serial = serial
    api, snapshots, cache = _FakeApiClient(), {}, {}
    for _ in range(2):
        await settings_sync_tick(
            _FakeHass(),
            api,
            "key",
            [_native_smg()],
            cache,
            snapshots=snapshots,
            eybond_hub=_Hub(session),
        )
    (call,) = api.calls
    assert call["body"].get("collectorSerial") == serial
    assert "collectorSerial" not in snapshots["inv-smg"]["body"]
