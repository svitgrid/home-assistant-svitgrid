"""The operator probe's unsigned settings dump (svitgrid D-4285).

The probe asks a Home Assistant add-on for an unsigned
``read_inverter_settings``. No owner signed it, so the add-on reads only the
identity (171, 184, 626-633) and the settings spans of the unit's protocol,
with reads only, at most once an hour per inverter.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.eybond_at.session import TransactionRefused
from custom_components.svitgrid.settings_dump import (
    DUMP_IDENTITY_SPANS,
    DumpLimiter,
    ReadOnlyWindow,
    read_settings_dump,
)
from custom_components.svitgrid.settings_read_plan import SMG_SYNC_SPANS
from custom_components.svitgrid.signing import generate_keypair


class RecordingLink:
    """A link that can also write, so a test can prove the dump never does."""

    def __init__(self, words: dict[int, int], refused: set[int] = frozenset()):
        self.words = words
        self.refused = refused
        self.reads: list[tuple[int, int]] = []
        self.writes: list[tuple[int, int]] = []

    async def read_registers(self, address, count, timeout_s=None):
        self.reads.append((address, count))
        if any(a in self.refused for a in range(address, address + count)):
            raise TransactionRefused(2)
        return [self.words.get(a, 0) for a in range(address, address + count)]

    async def write_register(self, address, value, timeout_s=None):
        self.writes.append((address, value))

    async def write_register_verified(self, address, value, timeout_s=None):
        self.writes.append((address, value))


def _identity(protocol: int) -> dict[int, int]:
    # "3700_A6250424v1" packed two characters to a word.
    firmware = [0x3337, 0x3030, 0x5F41, 0x3632, 0x3530, 0x3432, 0x3476, 0x3100]
    return {171: 0x3700, 184: protocol, **{626 + i: w for i, w in enumerate(firmware)}}


def _inside(read, spans) -> bool:
    start, count = read
    return any(start >= s and start + count <= s + c for s, c in spans)


@pytest.mark.parametrize("protocol", sorted(SMG_SYNC_SPANS))
async def test_dump_reads_identity_and_spans_only(protocol):
    words = {
        a: a & 0xFF
        for span in SMG_SYNC_SPANS[protocol]
        for a in range(span.start, span.start + span.count)
    }
    words.update(_identity(protocol))
    link = RecordingLink(words)

    dump = await read_settings_dump(link, timeout_s=1)

    assert link.writes == []
    allowed = [*DUMP_IDENTITY_SPANS, *((s.start, s.count) for s in SMG_SYNC_SPANS[protocol])]
    for read in link.reads:
        assert _inside(read, allowed), read
    assert dump["protocolNumber"] == protocol
    assert dump["deviceType"] == 0x3700
    assert dump["firmware"] == "3700_A6250424v1"
    assert dump["identityRegisters"]["171"] == [0x3700]
    assert [b["startRegister"] for b in dump["blocks"]] == [
        s.start for s in SMG_SYNC_SPANS[protocol]
    ]


async def test_unknown_protocol_reads_only_the_identity():
    link = RecordingLink(_identity(99))
    with pytest.raises(Exception, match="unknown_protocol"):
        await read_settings_dump(link, timeout_s=1)
    assert all(_inside(r, DUMP_IDENTITY_SPANS) for r in link.reads)


async def test_required_block_refused_fails_optional_is_skipped():
    optional = await read_settings_dump(RecordingLink(_identity(11), {344}), timeout_s=1)
    assert 344 not in [b["startRegister"] for b in optional["blocks"]]
    with pytest.raises(Exception, match="required_block_failed"):
        await read_settings_dump(RecordingLink(_identity(11), {313}), timeout_s=1)


async def test_window_cannot_write_and_refuses_other_ranges():
    link = RecordingLink({})
    window = ReadOnlyWindow(link, DUMP_IDENTITY_SPANS)
    assert not hasattr(window, "write_register")
    assert not hasattr(window, "write_register_verified")
    with pytest.raises(PermissionError):
        await window.read_registers(300, 3)
    with pytest.raises(PermissionError):
        await window.read_registers(626, 9)
    assert link.reads == []


def test_limiter_allows_one_dump_an_hour():
    now = [1000.0]
    limiter = DumpLimiter(now_fn=lambda: now[0])
    assert limiter.refusal("i1") is None
    limiter.record("i1")
    now[0] += 3599
    assert limiter.refusal("i1") == {"rejected": True, "reason": "rate_limited", "retryAfterS": 1}
    assert limiter.refusal("i2") is None
    now[0] += 1
    assert limiter.refusal("i1") is None


# --- the command poller's arm -------------------------------------------


async def _process(command: dict, executors: dict, hass=None) -> MagicMock:
    priv, _ = generate_keypair()
    api_client = MagicMock()
    api_client.ack_command = AsyncMock()
    await process_command(
        command=command,
        api_client=api_client,
        api_key="k",
        trusted_public_keys_hex={},
        our_private_key=priv,
        our_signing_key_id="ours",
        executor_version="0.39.0",
        keystore=None,
        executors_by_inverter=executors,
        hass=hass,
        entry=None,
    )
    return api_client


def _smg_executor(dump: dict | Exception):
    from custom_components.svitgrid.executors.smg_settings_executor import (
        EybondSmgSettingsExecutor,
    )

    executor = EybondSmgSettingsExecutor(hub=MagicMock(), inverter_serial="S1", inverter_id="i1")
    executor.read_settings_dump = AsyncMock(
        side_effect=dump if isinstance(dump, Exception) else None,
        return_value=None if isinstance(dump, Exception) else dump,
    )
    executor.dispatch = AsyncMock()
    return executor


def _cmd(cid: str, inverter_id: str = "i1", **extra) -> dict:
    return {
        "commandId": cid,
        "command": "read_inverter_settings",
        "payload": {"inverterId": inverter_id},
        **extra,
    }


@pytest.fixture(autouse=True)
def _fresh_limiter():
    from custom_components.svitgrid import command_poller

    command_poller.SETTINGS_DUMP_LIMITER.reset()
    yield
    command_poller.SETTINGS_DUMP_LIMITER.reset()


async def test_unsigned_read_acks_the_dump_with_the_model():
    dump = {"protocolNumber": 1, "deviceType": 0x3700, "blocks": [], "identityRegisters": {}}
    executor = _smg_executor(dump)
    hass = MagicMock()
    hass.data = {
        "svitgrid": {
            "e1": {
                "entry_data": {
                    "inverters": [
                        {"inverter_id": "i1", "harvest_config": {"model_id": "anenji_anj_6200"}}
                    ]
                }
            }
        }
    }
    api_client = await _process(_cmd("c1"), {"i1": executor}, hass=hass)

    body = api_client.ack_command.await_args.kwargs["body"]
    assert body["success"] is True
    assert body["result"] == {"modelId": "anenji_anj_6200", **dump}
    executor.dispatch.assert_not_awaited()


async def test_second_unsigned_read_within_the_hour_is_rate_limited():
    executor = _smg_executor({"protocolNumber": 11, "blocks": []})
    await _process(_cmd("c1"), {"i1": executor})
    api_client = await _process(_cmd("c2"), {"i1": executor})

    body = api_client.ack_command.await_args.kwargs["body"]
    assert body["success"] is False
    assert body["result"]["reason"] == "rate_limited"
    assert executor.read_settings_dump.await_count == 1


async def test_unsigned_read_on_a_non_smg_executor_is_refused():
    other = MagicMock()
    other.dispatch = AsyncMock()
    api_client = await _process(_cmd("c1"), {"i1": other})
    body = api_client.ack_command.await_args.kwargs["body"]
    assert body["success"] is False
    assert body["result"] == {"rejected": True, "reason": "unsupported_inverter"}
    other.dispatch.assert_not_awaited()


async def test_unsigned_read_for_an_unknown_inverter_is_refused():
    api_client = await _process(_cmd("c1", inverter_id="nope"), {})
    body = api_client.ack_command.await_args.kwargs["body"]
    assert body["result"] == {"rejected": True, "reason": "unknown_inverter"}


async def test_a_failed_dump_acks_its_reason():
    from custom_components.svitgrid.settings_dump import SettingsDumpError

    executor = _smg_executor(SettingsDumpError("required_block_failed"))
    api_client = await _process(_cmd("c1"), {"i1": executor})
    body = api_client.ack_command.await_args.kwargs["body"]
    assert body["success"] is False
    assert body["result"]["error"] == "required_block_failed"


async def test_a_signed_read_still_goes_to_the_signature_gate():
    executor = _smg_executor({"protocolNumber": 11, "blocks": []})
    api_client = await _process(
        _cmd("c1", signature="sig", signingKeyId="k1", signedEventData={}), {"i1": executor}
    )
    # Not trusted: skipped without an ack, and no dump was read.
    api_client.ack_command.assert_not_awaited()
    executor.read_settings_dump.assert_not_awaited()
