"""Device tests against the fake socket: port of `device_test.dart` (packages/tuya_local)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket

import pytest

from custom_components.svitgrid.tuya import (
    TuyaClosedError,
    TuyaCmd,
    TuyaDevice,
    TuyaError,
    TuyaKeyRefusedError,
    TuyaTimeoutError,
    TuyaUnreachableError,
    TuyaVersion,
)

from .fake_socket import FAKE_DEVICE_ID, FAKE_LOCAL_KEY, FakeTuyaSocket

pytestmark = pytest.mark.usefixtures("socket_enabled")

WRONG_KEY = "k" * 16
SHORT = 0.4
VERSIONS = list(TuyaVersion)


@contextlib.asynccontextmanager
async def _fake(version, **kwargs):
    f = await FakeTuyaSocket.start(version, **kwargs)
    try:
        yield f
    finally:
        await f.close()


@contextlib.asynccontextmanager
async def _connected(f, *, version=None, key=FAKE_LOCAL_KEY, timeout=3.0, **kwargs):  # noqa: ASYNC109
    d = await TuyaDevice.connect(
        "127.0.0.1", FAKE_DEVICE_ID, key, version, port=f.port, timeout=timeout, **kwargs
    )
    try:
        yield d
    finally:
        await d.close()


async def _connect(f, *, version=None, key=FAKE_LOCAL_KEY, timeout=3.0):  # noqa: ASYNC109
    d = await TuyaDevice.connect(
        "127.0.0.1", FAKE_DEVICE_ID, key, version, port=f.port, timeout=timeout
    )
    await d.close()
    return d


@pytest.mark.parametrize("version", VERSIONS)
async def test_status_switch_pushes_and_heartbeat(version):
    async with _fake(version) as f, _connected(f, version=version) as d:
        assert d.version == version
        assert await d.status() == {"1": True, "18": 52, "19": 125, "20": 2301}

        pushes: list[dict] = []
        d.add_push_listener(pushes.append)
        stream = d.pushes()

        await d.set_switch(False)
        assert f.dps["1"] is False
        assert (await d.status())["1"] is False
        await d.set_switch(True)
        assert f.dps["1"] is True
        await d.heartbeat()

        f.push({"19": 1234})
        got = [await asyncio.wait_for(anext(stream), 2) for _ in range(3)]
        assert got == [{"1": False}, {"1": True}, {"19": 1234}]
        assert pushes == got


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_wrong_key_is_refused_when_the_device_stays_silent(version):
    async with _fake(version) as f:
        with pytest.raises(TuyaKeyRefusedError):
            await _connect(f, version=version, key=WRONG_KEY, timeout=SHORT)


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_wrong_key_is_refused_when_the_device_hangs_up(version):
    async with _fake(version, close_on_bad_frame=True) as f:
        with pytest.raises(TuyaKeyRefusedError):
            await _connect(f, version=version, key=WRONG_KEY)


@pytest.mark.parametrize("version", VERSIONS)
async def test_auto_detect_finds_the_version(version):
    async with _fake(version) as f, _connected(f, timeout=1.0) as d:
        assert d.version == version
        assert (await d.status())["1"] is True


async def test_version_accepts_a_string():
    async with _fake("3.4") as f, _connected(f, version="3.4") as d:
        assert d.version == TuyaVersion.V34
        assert d.version == "3.4"


async def test_commands_run_one_at_a_time_on_one_connection():
    async with _fake(TuyaVersion.V35) as f, _connected(f, version=TuyaVersion.V35) as d:
        results = await asyncio.gather(d.status(), d.status(), d.set_switch(False), d.status())
        assert results[0]["1"] is True
        assert results[3]["1"] is False


async def test_a_closed_port_is_unreachable():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(TuyaUnreachableError):
        await TuyaDevice.connect("127.0.0.1", FAKE_DEVICE_ID, FAKE_LOCAL_KEY, port=port)


async def test_silence_after_tcp_connect_counts_as_a_refused_key():
    # The J17 plug kept the connection open and said nothing to a wrong key.
    async with _fake(TuyaVersion.V35, silent=True) as f:
        with pytest.raises(TuyaKeyRefusedError):
            await _connect(f, version=TuyaVersion.V35, timeout=SHORT)


async def test_auto_detect_tries_35_34_and_33_then_reports_a_refused_key():
    async with _fake(TuyaVersion.V35, silent=True) as f:
        with pytest.raises(TuyaKeyRefusedError):
            await _connect(f, timeout=SHORT)
        assert f.connections == 3


async def test_auto_detect_against_a_hanging_up_device_is_refused():
    async with _fake(TuyaVersion.V34, close_on_bad_frame=True) as f:
        with pytest.raises(TuyaKeyRefusedError):
            await _connect(f, key=WRONG_KEY, timeout=SHORT)


async def test_a_command_with_no_answer_after_the_handshake_times_out():
    async with (
        _fake(TuyaVersion.V35, ignore_cmds={TuyaCmd.HEART_BEAT}) as f,
        _connected(f, version=TuyaVersion.V35, timeout=SHORT) as d,
    ):
        with pytest.raises(TuyaTimeoutError):
            await d.heartbeat()
        # The connection still works.
        assert (await d.status())["1"] is True


async def test_a_request_after_close_fails_with_closed():
    async with _fake(TuyaVersion.V33) as f:
        d = await _connect(f, version=TuyaVersion.V33)
        assert d.is_closed
        with pytest.raises(TuyaClosedError):
            await d.status()
        await d.close()  # A second close does nothing.


async def test_the_device_closing_the_connection_fails_the_waiting_request():
    async with _fake(TuyaVersion.V35) as f, _connected(f, version=TuyaVersion.V35) as d:
        stream = d.pushes()
        await f.close()
        with pytest.raises(TuyaError):
            await d.status()
        # The push stream ends with the connection.
        async with asyncio.timeout(2):
            assert [p async for p in stream] == []
        assert d.is_closed


async def test_heartbeat_interval_keeps_sending_heartbeats():
    async with (
        _fake(TuyaVersion.V34) as f,
        _connected(f, version=TuyaVersion.V34, heartbeat_interval=0.05),
    ):
        async with asyncio.timeout(2):
            while f.received_cmds.count(TuyaCmd.HEART_BEAT) < 2:  # noqa: ASYNC110
                await asyncio.sleep(0.02)


async def test_no_key_reaches_the_log(caplog):
    # The shared fake key is a substring of the device id, so use another.
    key = "Qz7vQz7vQz7vQz7v"
    caplog.set_level(logging.DEBUG, logger="custom_components.svitgrid.tuya")
    async with _fake(TuyaVersion.V34, local_key=key) as f:
        with pytest.raises(TuyaKeyRefusedError):
            await _connect(f, key=WRONG_KEY, timeout=SHORT)
        async with _connected(f, key=key, timeout=SHORT) as d:
            await d.status()
    assert "did not answer" in caplog.text
    assert WRONG_KEY not in caplog.text
    assert key not in caplog.text


async def test_a_local_key_of_the_wrong_length_is_rejected():
    with pytest.raises(ValueError):
        await TuyaDevice.connect("127.0.0.1", FAKE_DEVICE_ID, "short")
