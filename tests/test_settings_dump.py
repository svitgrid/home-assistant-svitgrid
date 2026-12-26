"""The operator probe's unsigned read-only commands (svitgrid D-4285).

The probe asks a Home Assistant add-on for ``read_inverter_settings``,
``scan_registers`` or ``register_dump`` with no signature. No owner signed
them, so the add-on runs them only on an SMG II inverter on an EyBond
collector, through a window that sends holding-register reads (FC03) and has
no write method, at most 12 times an hour per inverter. The answers have the
ED-1 board's shape, so the probe reads every host the same way.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid import command_poller
from custom_components.svitgrid.command_poller import process_command
from custom_components.svitgrid.executors.smg_settings_executor import EybondSmgSettingsExecutor
from custom_components.svitgrid.eybond_at.register_map import PLATFORMS
from custom_components.svitgrid.eybond_at.session import TransactionFailed, TransactionRefused
from custom_components.svitgrid.settings_dump import (
    PROBE_SCAN_MAX_COUNT,
    CollectorDumpError,
    ProbeLimiter,
    ReadOnlyWindow,
    dump_collector_registers,
    scan_collector_registers,
)
from custom_components.svitgrid.signing import generate_keypair


class RecordingLink:
    """A link that can also write, so a test can prove the probe never does."""

    def __init__(self, words=None, refused=(), silent=()):
        self.words = words or {}
        self.refused = set(refused)
        self.silent = set(silent)
        self.reads: list[tuple[int, int]] = []
        self.writes: list[tuple[int, int]] = []
        self.identity = None

    async def read_registers(self, address, count, timeout_s=None):
        self.reads.append((address, count))
        span = range(address, address + count)
        if any(a in self.refused for a in span):
            raise TransactionRefused(2)
        if any(a in self.silent for a in span):
            raise TransactionFailed("no reply")
        return [self.words.get(a, 0) for a in span]

    async def write_register(self, address, value, timeout_s=None):
        self.writes.append((address, value))

    async def write_register_verified(self, address, value, timeout_s=None):
        self.writes.append((address, value))


# --- the window ---------------------------------------------------------


async def test_window_cannot_write_and_refuses_other_ranges():
    link = RecordingLink()
    window = ReadOnlyWindow(link, ((171, 1), (626, 8)))
    assert not hasattr(window, "write_register")
    assert not hasattr(window, "write_register_verified")
    with pytest.raises(PermissionError):
        await window.read_registers(300, 3)
    with pytest.raises(PermissionError):
        await window.read_registers(626, 9)
    assert link.reads == []
    await window.read_registers(626, 8)
    assert link.reads == [(626, 8)]


def test_window_shows_the_session_identity():
    link = RecordingLink()
    link.identity = object()
    assert ReadOnlyWindow(link, ((0, 1),)).identity is link.identity


# --- scan_registers, as eybond_register_scan.c ---------------------------


async def test_scan_reads_fc03_in_chunks_capped_at_50():
    link = RecordingLink({a: a for a in range(300, 400)})
    result = await scan_collector_registers(link, 300, 80, None, timeout_s=1)
    assert link.reads == [(300, 32), (332, 18)]
    assert link.writes == []
    assert PROBE_SCAN_MAX_COUNT == 50
    assert result["startRegister"] == 300
    assert result["count"] == 50
    assert result["functionCode"] == 3
    assert result["transport"] == "eybond_at"
    assert result["registers"] == [{"reg": a, "value": a} for a in range(300, 350)]
    assert "error" not in result


async def test_scan_refuses_fc04_and_a_range_past_65535():
    link = RecordingLink()
    fc4 = await scan_collector_registers(link, 300, 4, 4, timeout_s=1)
    assert "FC03" in fc4["error"]
    assert fc4["registers"] == []
    past = await scan_collector_registers(link, 65530, 10, 3, timeout_s=1)
    assert "65535" in past["error"]
    assert link.reads == []


async def test_scan_reads_a_refused_chunk_one_register_at_a_time():
    link = RecordingLink({300: 1, 301: 2, 303: 4}, refused={302})
    result = await scan_collector_registers(link, 300, 4, None, timeout_s=1)
    assert result["batchException"] is True
    assert result["registers"] == [
        {"reg": 300, "value": 1},
        {"reg": 301, "value": 2},
        {"reg": 302, "error": -3, "errorKind": "exception"},
        {"reg": 303, "value": 4},
    ]


async def test_scan_silence_ends_it_and_the_rest_is_no_response():
    link = RecordingLink({a: a for a in range(64)}, silent={40})
    result = await scan_collector_registers(link, 0, 50, None, timeout_s=1)
    assert link.reads == [(0, 32), (32, 18)]
    assert result["registers"][:32] == [{"reg": a, "value": a} for a in range(32)]
    assert result["registers"][32:] == [
        {"reg": a, "error": -1, "errorKind": "no_response"} for a in range(32, 50)
    ]
    assert "no reply" in result["error"]


# --- register_dump, as eybond_register_dump ------------------------------


async def test_dump_reads_every_block_of_the_map():
    plan = PLATFORMS[11].read_plan()
    link = RecordingLink({a: a for start, count in plan for a in range(start, start + count)})
    pairs = await dump_collector_registers(link, 11, timeout_s=1)
    assert link.reads == plan
    assert link.writes == []
    assert len(pairs) == sum(count for _, count in plan)


async def test_dump_skips_a_refused_block_and_stops_at_silence():
    protocol = next(p for p, m in PLATFORMS.items() if len(m.read_plan()) > 2)
    plan = PLATFORMS[protocol].read_plan()
    pairs = await dump_collector_registers(
        RecordingLink(refused={plan[0][0]}), protocol, timeout_s=1
    )
    assert plan[0][0] not in pairs
    assert plan[1][0] in pairs
    silent = RecordingLink(silent={plan[1][0]})
    some = await dump_collector_registers(silent, protocol, timeout_s=1)
    assert len(silent.reads) == 2
    assert len(some) == plan[0][1]


async def test_dump_fails_with_the_board_codes():
    with pytest.raises(CollectorDumpError) as no_map:
        await dump_collector_registers(RecordingLink(), 99, timeout_s=1)
    assert no_map.value.code == -1
    plan = PLATFORMS[11].read_plan()
    with pytest.raises(CollectorDumpError) as nothing:
        await dump_collector_registers(RecordingLink(refused={s for s, _ in plan}), 11, timeout_s=1)
    assert nothing.value.code == -5


# --- the limit ------------------------------------------------------------


def test_limiter_allows_twelve_probes_an_hour():
    now = [1000.0]
    limiter = ProbeLimiter(now_fn=lambda: now[0])
    for _ in range(12):
        assert limiter.take("i1") is None
        now[0] += 60
    # Twelve from 1000 s to 1660 s; the clock reads 1720 s.
    assert limiter.take("i1") == {"rejected": True, "reason": "rate_limited", "retryAfterS": 2880}
    assert limiter.take("i2") is None
    now[0] = 1000.0 + 3600
    assert limiter.take("i1") is None


# --- the command poller's arm -------------------------------------------


def _smg_executor(link: RecordingLink):
    from custom_components.svitgrid.executors.smg_settings_executor import (
        EybondSmgSettingsExecutor,
    )

    hub = MagicMock()
    hub.session_for = MagicMock(return_value=link)
    executor = EybondSmgSettingsExecutor(hub=hub, inverter_serial="S1", inverter_id="i1")
    executor.dispatch = AsyncMock()
    return executor


def _hass():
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
    return hass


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


def _cmd(cid: str, command: str, inverter_id: str = "i1", payload=None, **extra) -> dict:
    return {
        "commandId": cid,
        "command": command,
        "payload": {"inverterId": inverter_id, **(payload or {})},
        **extra,
    }


def _body(api_client):
    return api_client.ack_command.await_args.kwargs["body"]


@pytest.fixture(autouse=True)
def _fresh_limiter():
    from custom_components.svitgrid import command_poller

    command_poller.PROBE_LIMITER.reset()
    yield
    command_poller.PROBE_LIMITER.reset()


def _p11_words() -> dict[int, int]:
    words = dict.fromkeys(range(700), 1)
    words.update({171: 0x3700, 184: 11})
    return words


async def test_unsigned_settings_read_answers_as_the_signed_read_without_writing():
    link = RecordingLink(_p11_words())
    executor = _smg_executor(link)
    api_client = await _process(_cmd("c1", "read_inverter_settings"), {"i1": executor}, _hass())

    body = _body(api_client)
    assert body["success"] is True, body
    assert body["result"]["modelId"] == "anenji_anj_6200"
    assert body["result"]["protocolNumber"] == 11
    assert isinstance(body["result"]["settings"], dict)
    assert [b["startRegister"] for b in body["result"]["blocks"]][:2] == [303, 313]
    assert link.reads
    assert link.writes == []
    executor.dispatch.assert_not_awaited()


async def test_unsigned_scan_answers_as_the_board():
    link = RecordingLink({a: a for a in range(300, 360)})
    api_client = await _process(
        _cmd("c1", "scan_registers", payload={"startRegister": 300, "count": 60}),
        {"i1": _smg_executor(link)},
    )
    body = _body(api_client)
    assert body["success"] is True
    assert body["result"]["count"] == 50
    assert body["result"]["registers"][0] == {"reg": 300, "value": 300}
    assert link.writes == []


async def test_unsigned_scan_without_a_range_is_refused():
    link = RecordingLink()
    api_client = await _process(_cmd("c1", "scan_registers"), {"i1": _smg_executor(link)})
    assert _body(api_client)["result"] == {"rejected": True, "reason": "bad_payload"}
    assert link.reads == []


async def test_unsigned_register_dump_answers_as_the_board():
    plan = PLATFORMS[11].read_plan()
    link = RecordingLink({184: 11})
    api_client = await _process(_cmd("c1", "register_dump"), {"i1": _smg_executor(link)}, _hass())
    body = _body(api_client)
    assert body["success"] is True, body
    result = body["result"]
    assert result["transport"] == "eybond_at"
    assert result["inverterId"] == "i1"
    assert result["modelId"] == "anenji_anj_6200"
    assert result["count"] == sum(count for _, count in plan)
    assert str(plan[0][0]) in result["registers"]
    assert link.writes == []


async def test_a_thirteenth_probe_within_the_hour_is_rate_limited():
    link = RecordingLink({a: a for a in range(300, 360)})
    executor = _smg_executor(link)
    for i in range(12):
        await _process(
            _cmd(f"c{i}", "scan_registers", payload={"startRegister": 300, "count": 1}),
            {"i1": executor},
        )
    link.reads.clear()
    api_client = await _process(
        _cmd("c13", "scan_registers", payload={"startRegister": 300, "count": 1}),
        {"i1": executor},
    )
    body = _body(api_client)
    assert body["success"] is False
    assert body["result"]["reason"] == "rate_limited"
    assert link.reads == []


async def test_an_unsigned_probe_on_a_non_smg_executor_is_refused():
    other = MagicMock()
    other.dispatch = AsyncMock()
    api_client = await _process(_cmd("c1", "register_dump"), {"i1": other})
    assert _body(api_client)["result"] == {"rejected": True, "reason": "unsupported_inverter"}
    other.dispatch.assert_not_awaited()


async def test_an_unsigned_probe_for_an_unknown_inverter_is_refused():
    api_client = await _process(_cmd("c1", "scan_registers", inverter_id="nope"), {})
    assert _body(api_client)["result"] == {"rejected": True, "reason": "unknown_inverter"}


async def test_no_collector_acks_the_reason():
    executor = _smg_executor(RecordingLink())
    executor._hub.session_for = MagicMock(return_value=None)
    api_client = await _process(_cmd("c1", "register_dump"), {"i1": executor})
    body = _body(api_client)
    assert body["success"] is False
    assert "no collector" in body["result"]["error"]


async def test_a_signed_read_still_goes_to_the_signature_gate():
    link = RecordingLink()
    executor = _smg_executor(link)
    api_client = await _process(
        _cmd(
            "c1", "read_inverter_settings", signature="sig", signingKeyId="k1", signedEventData={}
        ),
        {"i1": executor},
    )
    # Not trusted: skipped without an ack, and nothing was read.
    api_client.ack_command.assert_not_awaited()
    assert link.reads == []


async def test_a_long_probe_does_not_hold_up_the_next_command(monkeypatch):
    """An Anern's values go back with the next one (svitgrid D-3743)."""
    monkeypatch.setattr(command_poller, "_PROBE_HOLDS_S", 0.01)
    may_end = asyncio.Event()

    class Slow(EybondSmgSettingsExecutor):
        async def run_probe(self, _command, _payload):
            await may_end.wait()
            return True, {"registers": []}

    slow = Slow(hub=None, inverter_id="slow", inverter_serial="1")
    scan = _cmd("c1", "scan_registers", "slow", {"startRegister": 1, "count": 5})
    api = await _process(scan, {"slow": slow})
    api.ack_command.assert_not_awaited()
    may_end.set()
    await asyncio.sleep(0.01)
    api.ack_command.assert_awaited_once()
