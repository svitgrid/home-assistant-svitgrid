"""Protocol 1 shares protocol 11's telemetry layout.

MEASURED 2026-08-29 from a customer's ANJ-5KW (device type 0x3501, serial
99432507102679). Register 184 reports 1; the block at 200 decodes on the same
layout as the bench unit's protocol 11. Captured by the mobile app's
unknown-protocol register sweep, which exists so a user who cannot use the app
can still supply the evidence needed to support their device.
"""

import pytest

from custom_components.svitgrid.eybond_at.register_map import (
    PLATFORMS,
    SMG_II_PROTOCOL_11,
)
from custom_components.svitgrid.eybond_at.smg_settings import smg_settings_for

# The real frame, registers 200-233, exactly as captured.
CAPTURE = [
    0x8480,
    0x0002,
    0x07D5,
    0x138A,
    0x0055,
    0x07CD,
    0x0005,
    0x1388,
    0xFFD3,
    0x0037,
    0x07CD,
    0x0005,
    0x1388,
    0x0027,
    0x0063,
    0x0120,
    0xFFF2,
    0x0000,
    0x1195,
    0x0146,
    0x0000,
    0x0000,
    0x0000,
    0x0000,
    0x0000,
    0x0002,
    0x0018,
    0x001C,
    0x0017,
    0x0064,
    0x0013,
    0x0154,
    0x0000,
    0x0013,
]


def test_protocols_1_2_and_11_select_the_same_map():
    # 2 is a customer's ANJ-6200-48PL (device type 0x2300, 2026-11-06).
    assert PLATFORMS[2] is SMG_II_PROTOCOL_11
    assert PLATFORMS[1] is SMG_II_PROTOCOL_11
    assert PLATFORMS[11] is SMG_II_PROTOCOL_11, "11 must keep working"


def test_unmeasured_protocols_are_still_refused():
    # Widening to 1 must not widen to everything: the 8/11 kW map for
    # protocols 3-6 was refuted against this very frame.
    for protocol in (0, 7, 12):
        assert protocol not in PLATFORMS


@pytest.mark.parametrize(
    "field,expected",
    [
        ("gridVoltageL1", 200.5),
        ("gridFrequency", 50.02),
        ("gridPower", 85),
        ("loadVoltageL1", 199.7),
        ("loadPower", 39),
        ("batteryVoltage", 28.8),
        ("batteryCurrent", -1.4),
        ("batteryPower", 0),
        ("pv1Voltage", 32.6),
        ("pv1Current", 0),
        ("pv1Power", 0),
        ("inverterTemperature", 28),
        ("batterySoc", 100),
    ],
)
def test_decodes_the_customer_capture(field, expected):
    values = PLATFORMS[1].decode_block(200, CAPTURE)
    assert values[field] == pytest.approx(expected, abs=0.01)


# Protocol 2, registers 200-239 of the customer's ANJ-6200W-48PL-WIFI, as
# captured 2026-11-06. Same frame as `protocol_1_test.dart` in svitgrid.
CAPTURE_2 = [
    int(word, 16)
    for word in [
        "8280",
        "0002",
        "08d9",
        "1389",
        "0076",
        "08d9",
        "0007",
        "1388",
        "ffde",
        "0037",
        "08d9",
        "0008",
        "1389",
        "0045",
        "00b5",
        "0235",
        "0000",
        "0000",
        "117e",
        "014d",
        "0004",
        "0000",
        "0000",
        "0000",
        "0000",
        "0002",
        "001b",
        "0025",
        "0017",
        "0064",
        "0009",
        "0954",
        "0000",
        "000a",
        "0000",
        "ffff",
        "fffb",
        "0000",
        "0045",
        "0000",
    ]
]


@pytest.mark.parametrize(
    "field,expected",
    [
        ("gridVoltageL1", 226.5),
        ("gridFrequency", 50.01),
        ("gridPower", 118),
        ("loadVoltageL1", 226.5),
        ("loadPower", 69),
        ("batteryVoltage", 56.5),
        ("batteryCurrent", 0),
        ("batteryPower", 0),
        ("pv1Voltage", 33.3),
        ("pv1Current", 0.4),
        ("pv1Power", 0),
        ("inverterTemperature", 37),
        ("batterySoc", 100),
    ],
)
def test_decodes_the_protocol_2_capture(field, expected):
    values = PLATFORMS[2].decode_block(200, CAPTURE_2)
    assert values[field] == pytest.approx(expected, abs=0.01)


@pytest.mark.parametrize("pack", [24, 48])
@pytest.mark.parametrize("protocol", [1, 2])
def test_classic_protocols_offer_only_lcd_modes(pack, protocol):
    settings = smg_settings_for(protocol_number=protocol, nominal_pack_voltage=pack)
    assert {s.key: s.address for s in settings} == {"backlight": 305, "autoReturn": 306}
