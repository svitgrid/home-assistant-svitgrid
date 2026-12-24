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
_P1_NEW = "3501_A6260601v1"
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
    assert not needs_firmware(11, "outputPriorityP11", 0x7803)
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


# ── the rows the evidence of 2026-12-24 opens (svitgrid D-4266) ───────────


def test_the_evidence_opens_0x3501_a6250424v1_with_its_codes_and_packs():
    fw = "3501_A6250424v1"
    assert allows(1, 0x3501, fw, "outputPriorityP1").codes == (0, 1, 2, 3, 4)
    assert allows(1, 0x3501, fw, "chargerPriorityP1").codes == (1, 2, 3)
    assert allows(1, 0x3501, fw, "batteryTypeP1").codes == (0, 1, 2, 4, 6, 8)
    assert allows(1, 0x3501, fw, "maxDischargeCurrentP1").max == 500
    bulk = allows(1, 0x3501, fw, "maxChargeVoltageP1")
    assert bulk.accepts(280, pack=24)
    assert not bulk.accepts(280, pack=48)
    assert allows(1, 0x3501, fw, "maxChargeCurrentP1") is None
    assert allows(1, 0x3501, _P1_NEW, "outputPriorityP1") is None


def test_the_evidence_opens_0x3700_mains_current_on_its_build_only():
    assert allows(1, 0x3700, "3700_A6250424v1", "maxMainsChargeCurrentP1").max == 800
    assert allows(1, 0x3700, "3700_A6251127v1", "maxMainsChargeCurrentP1") is None
    assert allows(1, 0x3700, None, "maxMainsChargeCurrentP1") is None


def test_the_evidence_opens_the_p11_priorities_on_the_builds_it_names():
    # 301 stops at 3 on protocol 11: svitgrid's profiles never wrote 4 (SUF),
    # and the vendor Protocol No. 11 v1.1 (2025-09) lists 0-3 only.
    opened = (
        (0x7801, "7801_A6260126v1"),
        (0x7801, "7801_A6251208v1"),
        (0x7901, "7901_A6260126v1"),
        (0x7901, "7901_A6251208v1"),
        (0x7903, "7903_A6260126v1"),
        (0x7904, "7904_A6260424v1"),
    )
    for device, fw in opened:
        priority = allows(11, device, fw, "outputPriorityP11")
        assert priority.codes == (0, 1, 2, 3), fw
        assert not priority.accepts(4), fw
    assert allows(11, 0x7901, "7901_A6260126v1", "chargerPriorityP11").codes == (1, 2, 3)
    assert allows(11, 0x7801, "7801_A6260126v1", "chargerPriorityP11") is None
    for device, fw in (
        (0x7801, "7801_A6250708v1"),
        (0x7801, None),
        (0x7901, "7901_A6250521v2"),
        (0x7903, "7903_A6260424v1"),
        (0x7904, "7904_A6260126v1"),
    ):
        assert allows(11, device, fw, "outputPriorityP11") is None, fw
    assert allows(11, 0x7904, "7904_A6260424v1", "op2OverloadWarningP11").max == 100


def test_an_entry_for_one_build_asks_for_the_firmware_on_its_own_type_only():
    assert needs_firmware(11, "outputPriorityP11", 0x7801)
    assert needs_firmware(11, "outputPriorityP11")
    assert not needs_firmware(11, "outputPriorityP11", 0x7803)
    assert not needs_firmware(11, "batteryTypeP11", 0x7801)
    assert needs_firmware(11, "batteryTypeP11", 0x7804)


def test_0x7804_keeps_no_public_source_on_every_build_but_the_named_one():
    fw = "7804_A6260126v1"
    for key in ("buzzerMode", "batteryTypeP11"):
        assert not no_public_source(11, 0x7804, fw, key)
        assert no_public_source(11, 0x7804, "7804_A6251208v1", key)
        assert no_public_source(11, 0x7804, None, key)
    assert allows(11, 0x7804, fw, "batteryTypeP11").codes == (0, 1, 2, 4, 6, 8)
    assert no_public_source(11, 0x7804, fw, "maxChargeCurrent")


def test_round_4_opens_3501_A6251128v1_without_its_soc_rows():
    fw = "3501_A6251128v1"
    assert allows(1, 0x3501, fw, "outputPriorityP1").codes == (0, 1, 2, 3, 4)
    assert allows(1, 0x3501, fw, "batteryTypeP1").codes == (0, 1, 2, 4, 6, 8)
    assert allows(1, 0x3501, fw, "maxDischargeCurrentP1").max == 500
    for closed in ("socBackToUtilityP1", "socBackToBatteryP1", "socLowDcCutoffP1"):
        assert allows(1, 0x3501, fw, closed) is None, closed
    bulk = allows(1, 0x3501, fw, "bulkTimeP1")
    assert [bulk.accepts(v) for v in (0, 2, 900, 901)] == [True, True, True, False]
    assert not allows(1, 0x3501, fw, "chargerPriorityP1").accepts(0)
    volts = allows(1, 0x3501, fw, "maxChargeVoltageP1")
    assert volts.accepts(282, pack=24) and not volts.accepts(564, pack=48)


def test_round_4_opens_the_p2_output_priority_on_2300_B0260313p1_only():
    assert allows(2, 0x2300, "2300_B0260313p1", "outputPriorityP2").codes == (1, 2, 3, 4)
    assert allows(2, 0x2300, "2300_B0260313p1", "chargerPriorityP2") is None
    assert allows(2, 0x2300, "2300_B0260313p1", "pvGridMaxPowerP2") is None
    assert allows(2, 0x2300, "2300_B0251127p1", "outputPriorityP2") is None
