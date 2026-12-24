"""The SMG identity allowlist, the svitgrid repository's one table (D-4266).

`custom_components/svitgrid/eybond_at/smg_identity_allowlist.json` is a
verbatim copy of `packages/inverter_protocol/smg-identity-allowlist.json`.
The phone harvester, the API and the S3 read the same file.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from custom_components.svitgrid.eybond_at import smg_identity_allowlist as allowlist
from custom_components.svitgrid.eybond_at.smg_identity_allowlist import (
    ALLOWLIST,
    AllowedIdentity,
    AllowedKey,
    allows,
    governs,
    needs_firmware,
    no_public_source,
)
from custom_components.svitgrid.eybond_at.smg_settings import (
    BATTERY_ROWS,
    MANUAL_SMG_BY_KEY,
    smg_settings_for,
)

_VENDORED = (
    Path(__file__).parent.parent
    / "custom_components/svitgrid/eybond_at/smg_identity_allowlist.json"
)
_PRODUCT_PATH = "packages/inverter_protocol/smg-identity-allowlist.json"
_P1 = "3501_A6250322v1"
_P1_NEW = "3501_A6251128v1"
_P2 = "2300_B0250426p1"


def _product_copy() -> bytes | None:
    """The svitgrid file at the checkout's origin/main, else in its working
    tree (SVITGRID_REPO, or ~/git/svitgrid). None without a checkout."""
    root = Path(os.environ.get("SVITGRID_REPO", Path.home() / "git" / "svitgrid"))
    if not root.is_dir():
        return None
    shown = subprocess.run(
        ["git", "-C", str(root), "show", f"origin/main:{_PRODUCT_PATH}"],
        capture_output=True,
        check=False,
    )
    if shown.returncode == 0:
        return shown.stdout
    path = root / _PRODUCT_PATH
    return path.read_bytes() if path.exists() else None


def test_the_vendored_file_matches_the_svitgrid_file():
    product = _product_copy()
    if product is None:
        pytest.skip("skip: no svitgrid checkout with smg-identity-allowlist.json")
    assert _VENDORED.read_bytes() == product, (
        "custom_components/svitgrid/eybond_at/smg_identity_allowlist.json differs from "
        f"svitgrid's {_PRODUCT_PATH} on origin/main: copy it here and make the tests pass"
    )


def test_the_table_holds_every_identity_and_key_of_the_file():
    data = json.loads(_VENDORED.read_text())
    assert data["schemaVersion"] == 1
    assert [i.id for i in ALLOWLIST] == [i["id"] for i in data["identities"]]
    for loaded, raw in zip(ALLOWLIST, data["identities"], strict=True):
        assert (
            loaded.protocol,
            list(loaded.device_types) if loaded.device_types is not None else None,
            list(loaded.except_device_types),
            loaded.firmware,
            loaded.no_public_source,
        ) == (
            raw["protocol"],
            raw["deviceTypes"],
            raw["exceptDeviceTypes"],
            raw["firmware"],
            raw["noPublicSource"],
        )
        assert [(k.key, k.address, k.level) for k in loaded.keys] == [
            (k["key"], k["address"], k["level"]) for k in raw["keys"]
        ]


def test_each_listed_key_names_its_catalogue_address():
    rows = {r.key: r for r in BATTERY_ROWS}
    for identity in ALLOWLIST:
        catalogue = {
            s.key: s
            for pack in (24, 48)
            for s in smg_settings_for(protocol_number=identity.protocol, nominal_pack_voltage=pack)
        }
        for k in identity.keys:
            s = catalogue.get(k.key) or MANUAL_SMG_BY_KEY.get(k.key) or rows.get(k.key)
            assert s is not None, f"{identity.id} {k.key}"
            assert s.address == k.address, f"{identity.id} {k.key}"
            assert k.evidence


def test_the_battery_file_identities_stay_open():
    for row in BATTERY_ROWS:
        if not governs(row.row_protocols[0]):
            continue
        for device in row.row_device_types:
            assert allows(row.row_protocols[0], device, row.spec.firmware, row.key), row.key


def test_opens_a_listed_key_on_its_listed_identity():
    assert allows(1, 0x3501, _P1, "overloadRestartP1").codes == (0, 1)
    assert allows(2, 0x2300, _P2, "secondaryOutputModeP2") is not None
    assert allows(11, 0x7803, None, "outputPriorityP11") is not None
    assert allows(11, None, None, "maxChargeCurrent") is not None
    assert allows(1, None, None, "backlight") is not None


def test_refuses_a_key_the_identity_does_not_list():
    assert allows(1, 0x3501, _P1, "powerSavingP2") is None
    assert allows(11, 0x7801, None, "outputPriorityP11") is None
    assert allows(11, 0x7804, None, "maxChargeCurrent") is None
    assert no_public_source(11, 0x7804, None, "maxChargeCurrent")
    assert not no_public_source(11, 0x7804, None, "outputVoltage")
    assert not no_public_source(11, None, None, "maxChargeCurrent")
    assert not no_public_source(11, 0x7801, None, "maxChargeCurrent")


def test_refuses_every_other_firmware():
    for firmware in (_P1_NEW, None, _P1 + " ", "3501_A6250322v2", _P2):
        assert allows(1, 0x3501, firmware, "overloadRestartP1") is None, firmware
        assert allows(1, 0x3501, firmware, "backlight") is not None, firmware
    assert allows(2, 0x2300, "2300_B0250101p1", "overloadRestartP2") is None
    assert allows(1, 0x3502, _P1, "overloadRestartP1") is None


def test_an_identity_needs_exact_int_words():
    assert allows(True, 0x3501, _P1, "overloadRestartP1") is None
    assert allows(1, True, _P1, "overloadRestartP1") is None
    assert allows(1, "13569", _P1, "overloadRestartP1") is None
    assert allows(1, 0x3501, 3501, "overloadRestartP1") is None
    assert allows(11, 0x7803, None, 301) is None


def test_a_firmware_rule_tells_the_host_to_read_the_firmware():
    assert needs_firmware(1, "overloadRestartP1")
    assert needs_firmware(2, "batteryTypeP2")
    assert not needs_firmware(1, "backlight")
    assert not needs_firmware(11, "outputPriorityP11")
    assert governs(1) and governs(2) and governs(11)
    assert not any(governs(p) for p in (3, 4, 5, 6))


def test_a_value_outside_the_codes_or_bounds_is_refused():
    rating = allows(1, 0x3501, _P1, "outputVoltageP1")
    assert [rating.accepts(r) for r in (2200, 2250, 2300, 2400, 2500)] == [
        True,
        False,
        True,
        True,
        False,
    ]
    current = allows(1, 0x3501, _P1, "maxChargeCurrentP1")
    assert [current.accepts(r) for r in (49, 50, 1000, 1001)] == [False, True, True, False]
    assert allows(11, None, None, "maxChargeVoltage").accepts(123456)


def test_a_pack_rule_bounds_each_pack_and_refuses_an_unnamed_pack():
    key = AllowedKey(
        key="k",
        address=1,
        level="W+R",
        codes=None,
        min=None,
        max=None,
        packs={24: (270, 300), 48: (540, 600)},
        evidence="test",
    )
    assert key.accepts(280, pack=24)
    assert not key.accepts(280, pack=48)
    assert not key.accepts(280, pack=12)
    assert key.accepts(280, pack=None)


def test_a_closed_level_does_not_open_and_a_new_firmware_opens_only_its_keys(monkeypatch):
    def key(name: str, level: str) -> AllowedKey:
        return AllowedKey(name, 301, level, (0, 1), None, None, None, "test")

    table = (
        AllowedIdentity(
            id="p1-new",
            protocol=1,
            device_types=(0x3501,),
            except_device_types=(),
            firmware=_P1_NEW,
            no_public_source=False,
            evidence="test",
            keys=(key("outputPriorityP1", "W+R"), key("chargerPriorityP1", "READ")),
        ),
    )
    monkeypatch.setattr(allowlist, "ALLOWLIST", table)
    assert allows(1, 0x3501, _P1_NEW, "outputPriorityP1") is not None
    assert allows(1, 0x3501, _P1_NEW, "chargerPriorityP1") is None
    assert allows(1, 0x3501, _P1, "outputPriorityP1") is None
