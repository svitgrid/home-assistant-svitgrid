"""The Anenji GES48120M250-500P on the Sumry/GES 0x7530 map (svitgrid D-3840).

The unit refuses every address below 0x7530 with Modbus exception 02, so the
SmartESS identity at 171, 184 and 186 never answers. Its own identity sits at
0xC738 (model code 45, product class 10) and 0xC768 (protocol version 220).

Mirrors `identity_test.dart` (group 'Sumry/GES identity') and
`sumry_ges_7530_test.dart` (group 'live reading') in the svitgrid monorepo's
`packages/inverter_protocol`, so the two decoders stay in parity.

The words at 0xC738, 0xC768, 0x7530, 0x7548 and 0x756A are the owner's FC03
frames from ha-eybond-local issue #49. PV, the second-leg and total load, the
temperature and the serial have no public capture: the values below for them
are synthetic and only exercise the decoder.
"""

import pytest

from custom_components.svitgrid.eybond_at.harvest import poll_once
from custom_components.svitgrid.eybond_at.identity import (
    REG_DEVICE_TYPE,
    REG_FIRMWARE,
    REG_PROTOCOL,
    REG_SERIAL,
    EybondPlatform,
    UnknownPlatform,
    identify,
    resolve_map,
)
from custom_components.svitgrid.eybond_at.reader import EybondAtReader
from custom_components.svitgrid.eybond_at.register_map import (
    PLATFORMS,
    SUMRY_GES_12KW,
    OutputMode,
)
from custom_components.svitgrid.eybond_at.session import TransactionFailed, TransactionRefused

OWNER_REGISTERS = {
    0xC738: 45,  # model code
    0xC739: 10,  # product class
    0xC768: 220,  # protocol version, raw
    # 0x7530, 10 words: battery 51.5 V, 0.0 A, 65 %.
    0x7530: 0x0203, 0x7531: 0x0000, 0x7532: 0x0041, 0x7533: 0x0000,
    0x7534: 0x0000, 0x7535: 0x0000, 0x7536: 0x04CF, 0x7537: 0x04A4,
    0x7538: 0x0217, 0x7539: 0x00FC,
    # 0x7548, 10 words: output L1 122.9 V, 108 W at 0x754C; output L2 119.1 V.
    0x7548: 0x04CD, 0x7549: 0x000E, 0x754A: 0x176E, 0x754B: 0x0003,
    0x754C: 0x006C, 0x754D: 0x00B1, 0x754E: 0x0000, 0x754F: 0x0000,
    0x7550: 0x04A7, 0x7551: 0x001D,
    # 0x756A, 10 words: mains L1 122.7 V, 59.98 Hz; mains L2 119.1 V.
    0x756A: 0x04CB, 0x756B: 0x0015, 0x756C: 0x176E, 0x756D: 0x04A7,
    0x756E: 0x001D, 0x756F: 0x04A7, 0x7570: 0x0000, 0x7571: 0x0101,
    0x7572: 0x0159, 0x7573: 0x0000,
}  # fmt: skip

SERIAL = "GES48120SIM0001"


def _serial_words(serial: str) -> dict[int, int]:
    padded = serial + "\0" * (60 - len(serial))
    return {0xC746 + i: (ord(padded[2 * i]) << 8) | ord(padded[2 * i + 1]) for i in range(30)}


def mock_registers() -> dict[int, int]:
    """The owner's words, plus labelled synthetic words for the rest."""
    return {
        **OWNER_REGISTERS,
        **_serial_words(SERIAL),
        0x753B: 3100,  # synthetic PV1 310.0 V
        0x753C: 40,  # synthetic PV1 4.0 A
        0x753D: 1240,  # synthetic PV1 1240 W
        0x7553: 230,  # synthetic output L2 230 W
        0x755E: 338,  # synthetic total output 338 W
        0x757A: 415,  # synthetic sampling point 2, 41.5 C
        # LinePowerW_A and B, positive = import. Synthetic: no capture of
        # these two registers exists. The same words as the Dart mock.
        0x7574: 240,
        0x7575: 330,
    }


class SumryGesLink:
    """Answers like the owner's unit: exception 02 for every address below 0x7530."""

    def __init__(self, overrides: dict[int, int] | None = None):
        self.registers = {**mock_registers(), **(overrides or {})}
        self.reads: list[tuple[int, int]] = []

    async def read_registers(self, address: int, count: int, timeout_s: float = 5.0):
        self.reads.append((address, count))
        if address < 0x7530:
            raise TransactionRefused(2)
        return [self.registers.get(address + i, 0) for i in range(count)]


class SmgLink:
    """An SMG II unit, which answers 171. Only the identity block."""

    def __init__(self, protocol: int, *, timeout_at_171: bool = False):
        self.protocol = protocol
        self.timeout_at_171 = timeout_at_171
        self.reads: list[tuple[int, int]] = []

    async def read_registers(self, address: int, count: int, timeout_s: float = 5.0):
        self.reads.append((address, count))
        if address == REG_DEVICE_TYPE:
            if self.timeout_at_171:
                raise TransactionFailed("timed out waiting for the collector")
            return [0x7803]
        if address == REG_PROTOCOL:
            return [self.protocol]
        if address == REG_SERIAL:
            return [0x3939, 0x3433] + [0] * 10
        if address == REG_FIRMWARE:
            return [0x3738, 0x3033] + [0] * 6
        raise TransactionFailed(f"unexpected read at {address}")


class MemoryStore:
    def __init__(self):
        self.appended = []

    async def append(self, payload, measured_fields=None):
        self.appended.append(payload)


class TestSumryGesIdentity:
    async def test_a_refused_171_falls_back_to_the_0xc738_identity(self):
        link = SumryGesLink()
        identity = await identify(link, serial_retry_pause_s=0)
        assert identity.platform is EybondPlatform.SUMRY_GES
        assert identity.device_type == 45
        assert identity.protocol_number == 220
        assert identity.serial == SERIAL
        assert identity.firmware == ""
        assert identity.output_mode is OutputMode.UNKNOWN
        assert resolve_map(identity) is SUMRY_GES_12KW
        assert (0xC738, 2) in link.reads
        assert (0xC768, 1) in link.reads
        assert (0xC746, 30) in link.reads

    @pytest.mark.parametrize(
        "overrides",
        [{0xC738: 44}, {0xC739: 20}, {0xC768: 221}],
        ids=["model 44", "class 20", "protocol 221"],
    )
    async def test_another_identity_is_not_this_unit(self, overrides):
        link = SumryGesLink(overrides)
        with pytest.raises(TransactionRefused) as caught:
            await identify(link, serial_retry_pause_s=0)
        # The ORIGINAL refusal at 171 is what the caller sees.
        assert caught.value.code == 2
        assert (0xC746, 30) not in link.reads

    async def test_a_timed_out_171_does_not_try_the_ges_identity(self):
        link = SmgLink(11, timeout_at_171=True)
        with pytest.raises(TransactionFailed):
            await identify(link)
        assert all(address < 0xC738 for address, _ in link.reads)

    async def test_a_blank_ges_serial_is_read_again_then_stays_blank(self):
        link = SumryGesLink({0xC746 + i: 0 for i in range(30)})
        identity = await identify(link, serial_retry_pause_s=0)
        assert identity.serial == ""
        assert [r for r in link.reads if r[0] == 0xC746] == [(0xC746, 30)] * 3

    async def test_an_smg_unit_that_reports_protocol_220_gets_no_map(self):
        identity = await identify(SmgLink(220))
        assert identity.platform is EybondPlatform.SMG_II
        with pytest.raises(UnknownPlatform):
            resolve_map(identity)

    def test_the_ges_map_is_not_selected_by_register_184(self):
        assert SUMRY_GES_12KW not in PLATFORMS.values()
        assert 220 not in PLATFORMS


class TestLiveReading:
    async def test_decodes_the_owner_frames(self):
        reading = await EybondAtReader(SumryGesLink()).read()
        values = reading.values
        assert reading.register_map is SUMRY_GES_12KW
        assert reading.complete
        assert values["batteryVoltage"] == pytest.approx(51.5)
        assert values["batteryCurrent"] == 0.0
        assert values["batterySoc"] == 65
        assert values["batteryPower"] == 0
        assert values["loadPowerL1"] == 108
        assert values["gridVoltageL1"] == pytest.approx(122.7)
        assert values["gridFrequency"] == pytest.approx(59.98)
        assert values["gridVoltageL2"] == pytest.approx(119.1)
        assert values["gridPowerL1"] == 240
        assert values["gridPowerL2"] == 330
        assert values["gridPower"] == 570
        assert "runningState" not in values

    async def test_decodes_the_synthetic_words(self):
        values = (await EybondAtReader(SumryGesLink()).read()).values
        assert values["pv1Voltage"] == pytest.approx(310.0)
        assert values["pv1Current"] == pytest.approx(4.0)
        assert values["pv1Power"] == 1240
        assert values["pv2Power"] == 0
        assert values["loadPowerL2"] == 230
        assert values["loadPower"] == 338
        assert values["inverterTemperature"] == pytest.approx(41.5)

    async def test_reads_telemetry_only_from_the_0x7530_map(self):
        link = SumryGesLink()
        await EybondAtReader(link).read()
        telemetry = [r for r in link.reads if r[0] < 0xC000]
        assert all(address >= 0x7530 for address, _ in telemetry[1:])

    @pytest.mark.parametrize(
        ("native", "volts_raw", "amps", "watts"),
        [
            (-200 & 0xFFFF, 520, 20.0, 1040),  # wire -20.0 A = charging
            (15, 510, -1.5, -77),  # wire +1.5 A = discharging; -76.5 rounds away from 0
        ],
    )
    async def test_battery_sign_is_positive_for_charge(self, native, volts_raw, amps, watts):
        link = SumryGesLink({0x7530: volts_raw, 0x7531: native})
        values = (await EybondAtReader(link).read()).values
        assert values["batteryCurrent"] == pytest.approx(amps)
        assert values["batteryPower"] == watts

    async def test_the_payload_carries_grid_power_and_both_legs(self):
        store = MemoryStore()
        payload = await poll_once(
            reader=EybondAtReader(SumryGesLink()), inverter_id="i", store=store
        )
        assert payload is not None
        assert store.appended == [payload]
        assert payload["gridPower"] == 570
        # The API folds gridPowerL1..L3 into phaseGridPowers at ingest.
        assert payload["gridPowerL1"] == 240
        assert payload["gridPowerL2"] == 330
        assert payload["pvPower"] == 1240
        assert payload["gridVoltageL1"] == pytest.approx(122.7)
        assert payload["gridVoltageL2"] == pytest.approx(119.1)
        assert payload["loadPowerL1"] == 108
        assert payload["loadPowerL2"] == 230
        assert payload["loadPower"] == 338
        assert payload["batteryPower"] == 0

    async def test_a_reading_without_load_power_is_gated(self):
        class NoLoadLink(SumryGesLink):
            async def read_registers(self, address, count, timeout_s=5.0):
                if address <= 0x755E < address + count:
                    raise TransactionFailed("synthetic failure")
                return await super().read_registers(address, count, timeout_s)

        store = MemoryStore()
        payload = await poll_once(reader=EybondAtReader(NoLoadLink()), inverter_id="i", store=store)
        assert payload is None
        assert store.appended == []


class TestGridPower:
    async def test_grid_power_is_the_signed_sum_of_both_legs(self):
        link = SumryGesLink({0x7574: (-1200) & 0xFFFF, 0x7575: 150})
        values = (await EybondAtReader(link).read()).values
        assert values["gridPowerL1"] == -1200
        assert values["gridPowerL2"] == 150
        assert values["gridPower"] == -1050

    def test_the_read_plan_never_covers_the_unsettled_registers(self):
        plan = SUMRY_GES_12KW.read_plan()
        assert plan == [
            (0x7530, 3),
            (0x753B, 6),
            (0x754C, 1),
            (0x7553, 1),
            (0x755E, 1),
            (0x756A, 4),
            (0x7574, 2),
            (0x757A, 1),
        ]
        covered = {a for start, count in plan for a in range(start, start + count)}
        assert not covered & {0x7533, 0x7576, 0x7584, 0x7585}

    async def test_a_lost_grid_block_gates_the_reading(self):
        class NoGridLink(SumryGesLink):
            async def read_registers(self, address, count, timeout_s=5.0):
                if address <= 0x7574 < address + count:
                    raise TransactionFailed("synthetic failure")
                return await super().read_registers(address, count, timeout_s)

        reading = await EybondAtReader(NoGridLink()).read()
        assert "gridPower" not in reading.values
        store = MemoryStore()
        payload = await poll_once(reader=EybondAtReader(NoGridLink()), inverter_id="i", store=store)
        assert payload is None
        assert store.appended == []

    async def test_battery_power_stays_volts_times_amps_not_0x7533(self):
        # 0x7533 is charge power only and reads 0 while discharging.
        link = SumryGesLink({0x7530: 510, 0x7531: 15, 0x7533: 999})
        values = (await EybondAtReader(link).read()).values
        assert values["batteryPower"] == -77

    def test_grid_power_is_a_core_field(self):
        assert SUMRY_GES_12KW.core_fields == {
            "batteryPower",
            "batteryVoltage",
            "gridPower",
            "loadPower",
        }


@pytest.mark.parametrize(("value", "expected"), [(-76.5, -77), (76.5, 77), (2.5, 3), (-0.4, 0)])
def test_battery_power_rounds_half_away_from_zero_like_dart(value, expected):
    # Python's round() would give -76, 76 and 2 here, and the phone -77, 77, 3.
    from custom_components.svitgrid.eybond_at.reader import _round_half_away

    result = _round_half_away(value)
    assert result == expected
    assert str(result) != "-0.0"
