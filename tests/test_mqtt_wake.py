"""Tests for mqtt_wake.run_loop.

Strategy: mock paho.mqtt.client.Client at the module level so we can:
- Drive the on_connect / on_message / on_disconnect callbacks synthetically
- Assert subscribe was called with the right topic
- Verify wake_event.set is invoked on message arrival
- Verify get_mqtt_token is re-called on reconnect (JWT re-mint)
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid.mqtt_control import MqttControlState

# ─── paho.mqtt stub ────────────────────────────────────────────────────
#
# Inject a minimal fake paho package so mqtt_wake's lazy `import
# paho.mqtt.client` resolves without installing the real lib. The fake's
# Client class captures callbacks + exposes triggers the tests use.


def _install_paho_stub():
    """Returns (fake_module, FakeClient)."""

    class FakeClient:
        instances = []

        def __init__(self, client_id=None, protocol=None):
            self.client_id = client_id
            self.protocol = protocol
            self.username = None
            self.password = None
            self.tls_set_called = False
            self.connect_args = None
            self.loop_started = False
            self.loop_stopped = False
            self.subscriptions = []
            self.on_connect = None
            self.on_message = None
            self.on_disconnect = None
            FakeClient.instances.append(self)

        def username_pw_set(self, username=None, password=None):
            self.username = username
            self.password = password

        def tls_set(self, *args, **kwargs):
            self.tls_set_called = True

        def connect_async(self, host, port, keepalive=60):
            self.connect_args = (host, port, keepalive)

        def loop_start(self):
            self.loop_started = True

        def loop_stop(self):
            self.loop_stopped = True

        def subscribe(self, topic, qos=1):
            self.subscriptions.append((topic, qos))

        def disconnect(self):
            pass

        # Triggers used by tests:
        def trigger_connect(self, rc=0):
            self.on_connect(self, None, {}, rc)

        def trigger_message(self, topic="devices/abc/wake", payload=b"x"):
            msg = MagicMock()
            msg.topic = topic
            msg.payload = payload
            self.on_message(self, None, msg)

        def trigger_disconnect(self, rc=0):
            self.on_disconnect(self, None, rc)

    paho_mod = types.ModuleType("paho")
    paho_mqtt_mod = types.ModuleType("paho.mqtt")
    paho_client_mod = types.ModuleType("paho.mqtt.client")
    paho_client_mod.Client = FakeClient
    paho_client_mod.MQTTv311 = 4
    paho_mod.mqtt = paho_mqtt_mod
    paho_mqtt_mod.client = paho_client_mod
    sys.modules["paho"] = paho_mod
    sys.modules["paho.mqtt"] = paho_mqtt_mod
    sys.modules["paho.mqtt.client"] = paho_client_mod
    return paho_client_mod, FakeClient


@pytest.fixture
def paho_fake():
    """Install the fake paho stub for each test, clean up after."""
    paho_mod, FakeClient = _install_paho_stub()
    FakeClient.instances.clear()
    yield FakeClient
    sys.modules.pop("paho.mqtt.client", None)
    sys.modules.pop("paho.mqtt", None)
    sys.modules.pop("paho", None)


def _mock_hass_stops_after(reads: int) -> MagicMock:
    """hass mock whose is_stopping returns False for `reads` calls then True.

    Also emulates HA's ``async_add_executor_job`` by genuinely running the
    callable off the event loop, and records every callable dispatched to it so
    tests can assert that blocking work went through the pool rather than being
    called inline (see test_blocking_work_is_dispatched_to_the_executor).
    """
    hass = MagicMock()
    counter = {"n": 0}

    def _is_stopping(_self):
        counter["n"] += 1
        return counter["n"] > reads

    type(hass).is_stopping = property(_is_stopping)

    hass.executor_jobs = []

    async def _executor(func, *args):
        hass.executor_jobs.append(func)
        return await asyncio.get_running_loop().run_in_executor(None, func, *args)

    hass.async_add_executor_job = _executor
    return hass


@pytest.fixture
def token_payload():
    return {
        "token": "eyJfake.jwt.payload",
        "expiresAt": "2026-05-23T12:00:00Z",
        "broker": {
            "host": "mqtt.svitgrid.app",
            "port": 8883,
            "topic": "devices/abc123/wake",
        },
    }


@pytest.mark.asyncio
async def test_connects_subscribes_and_signals_wake_on_message(paho_fake, token_payload):
    """Happy path: connect → subscribe → message arrives → wake_event set."""
    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(1)  # one iteration
    wake_event = asyncio.Event()

    async def _drive():
        # Wait briefly for the FakeClient to exist, then drive callbacks.
        for _ in range(40):
            # Wait for the client to be fully wired, not merely constructed:
            # tls_set() now goes through the executor, so there is an await
            # between Client() and the callbacks being attached.
            if paho_fake.instances and paho_fake.instances[-1].on_connect:
                break
            await asyncio.sleep(0.01)
        client = paho_fake.instances[-1]
        client.trigger_connect(rc=0)
        await asyncio.sleep(0)  # let connected.set propagate
        client.trigger_message()
        await asyncio.sleep(0)
        client.trigger_disconnect(rc=0)  # exit the inner wait
        await asyncio.sleep(0)

    await asyncio.gather(
        run_loop(hass=hass, api_client=api, api_key="k", wake_event=wake_event),
        _drive(),
    )

    api.get_mqtt_token.assert_awaited_once_with("k")
    assert paho_fake.instances, "paho Client never instantiated"
    client = paho_fake.instances[0]
    assert client.tls_set_called is True
    assert client.connect_args == ("mqtt.svitgrid.app", 8883, 60)
    # The broker (mosquitto-go-auth, parse_token=true, userfield=Subject) reads
    # the JWT from the MQTT USERNAME field and parses it locally. The token MUST
    # be the username — sending username="edge-device" with the JWT in the
    # password made the broker try to parse "edge-device" as a JWT ("token
    # contains an invalid number of segments") and drop the CONNECT (rc=7), so
    # the wake-bell never connected. Matches the ESP32 firmware (username=token).
    assert client.username == "eyJfake.jwt.payload"
    assert client.password != "eyJfake.jwt.payload"
    assert client.subscriptions == [
        ("devices/abc123/wake", 1),
        ("devices/abc123/config", 1),
    ]
    assert client.loop_started is True
    assert client.loop_stopped is True
    assert wake_event.is_set(), "wake_event should be set after on_message"


@pytest.mark.asyncio
async def test_config_message_updates_control_state_and_does_not_wake(paho_fake, token_payload):
    """A message on the config topic updates the shared MqttControlState via
    apply_config and must NOT set wake_event."""
    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(1)
    wake_event = asyncio.Event()
    control = MqttControlState()

    async def _drive():
        for _ in range(40):
            # Wait for the client to be fully wired, not merely constructed:
            # tls_set() now goes through the executor, so there is an await
            # between Client() and the callbacks being attached.
            if paho_fake.instances and paho_fake.instances[-1].on_connect:
                break
            await asyncio.sleep(0.01)
        client = paho_fake.instances[-1]
        client.trigger_connect(rc=0)
        await asyncio.sleep(0)
        client.trigger_message(
            topic="devices/abc123/config",
            payload=json.dumps({"mqttPublishReadings": True, "ingestIntervalMs": 30000}).encode(),
        )
        await asyncio.sleep(0)
        client.trigger_disconnect(rc=0)
        await asyncio.sleep(0)

    await asyncio.gather(
        run_loop(
            hass=hass,
            api_client=api,
            api_key="k",
            wake_event=wake_event,
            control=control,
        ),
        _drive(),
    )

    assert control.mqtt_primary is True
    assert control.interval_s == 30
    assert not wake_event.is_set(), "a config message must not also fire the wake event"


@pytest.mark.asyncio
async def test_wake_message_still_fires_event_when_control_present(paho_fake, token_payload):
    """A message on the wake topic still sets wake_event, even when a shared
    MqttControlState is supplied (config subscription must not eat wakes)."""
    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(1)
    wake_event = asyncio.Event()
    control = MqttControlState()

    async def _drive():
        for _ in range(40):
            # Wait for the client to be fully wired, not merely constructed:
            # tls_set() now goes through the executor, so there is an await
            # between Client() and the callbacks being attached.
            if paho_fake.instances and paho_fake.instances[-1].on_connect:
                break
            await asyncio.sleep(0.01)
        client = paho_fake.instances[-1]
        client.trigger_connect(rc=0)
        await asyncio.sleep(0)
        client.trigger_message()  # default topic="devices/abc/wake" — irrelevant, only checked for wake
        await asyncio.sleep(0)
        client.trigger_disconnect(rc=0)
        await asyncio.sleep(0)

    await asyncio.gather(
        run_loop(
            hass=hass,
            api_client=api,
            api_key="k",
            wake_event=wake_event,
            control=control,
        ),
        _drive(),
    )

    assert wake_event.is_set()
    # No config payload was sent, so control state stays at defaults.
    assert control.mqtt_primary is False
    assert control.interval_s is None


@pytest.mark.asyncio
async def test_control_none_wake_message_still_fires_event(paho_fake, token_payload):
    """Backward compatibility: run_loop works with no control state supplied
    (control=None / omitted) — existing behavior is unchanged."""
    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(1)
    wake_event = asyncio.Event()

    async def _drive():
        for _ in range(40):
            # Wait for the client to be fully wired, not merely constructed:
            # tls_set() now goes through the executor, so there is an await
            # between Client() and the callbacks being attached.
            if paho_fake.instances and paho_fake.instances[-1].on_connect:
                break
            await asyncio.sleep(0.01)
        client = paho_fake.instances[-1]
        client.trigger_connect(rc=0)
        await asyncio.sleep(0)
        client.trigger_message()
        await asyncio.sleep(0)
        client.trigger_disconnect(rc=0)
        await asyncio.sleep(0)

    await asyncio.gather(
        run_loop(hass=hass, api_client=api, api_key="k", wake_event=wake_event),
        _drive(),
    )

    assert wake_event.is_set()


@pytest.mark.asyncio
async def test_remints_token_on_reconnect(paho_fake, token_payload):
    """Disconnect → reconnect path calls get_mqtt_token AGAIN with a fresh JWT."""
    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(
        side_effect=[
            token_payload,  # first mint
            {**token_payload, "token": "eyJ_second_jwt"},  # re-mint
        ]
    )
    hass = _mock_hass_stops_after(2)  # two iterations
    wake_event = asyncio.Event()

    async def _drive():
        # First connect + disconnect
        for _ in range(40):
            # Wait for the client to be fully wired, not merely constructed:
            # tls_set() now goes through the executor, so there is an await
            # between Client() and the callbacks being attached.
            if paho_fake.instances and paho_fake.instances[-1].on_connect:
                break
            await asyncio.sleep(0.01)
        client1 = paho_fake.instances[-1]
        client1.trigger_connect(rc=0)
        await asyncio.sleep(0)
        client1.trigger_disconnect(rc=0)
        # Wait for second Client to be instantiated by the reconnect.
        for _ in range(100):
            if len(paho_fake.instances) >= 2:
                break
            await asyncio.sleep(0.01)
        client2 = paho_fake.instances[-1]
        client2.trigger_connect(rc=0)
        await asyncio.sleep(0)
        client2.trigger_disconnect(rc=0)
        await asyncio.sleep(0)

    await asyncio.gather(
        run_loop(hass=hass, api_client=api, api_key="k", wake_event=wake_event),
        _drive(),
    )

    # Token was minted twice (initial + on reconnect)
    assert api.get_mqtt_token.await_count == 2
    # Second client used the re-minted token — carried in the USERNAME field
    # (the broker parses the JWT from the username; see happy-path test).
    assert paho_fake.instances[1].username == "eyJ_second_jwt"


@pytest.mark.asyncio
async def test_token_mint_failure_backs_off(paho_fake, monkeypatch):
    """If get_mqtt_token raises, the loop logs + sleeps (exp backoff) and retries."""
    from custom_components.svitgrid import mqtt_wake
    from custom_components.svitgrid.api_client import SvitgridApiError

    sleeps: list[float] = []

    async def _record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(side_effect=SvitgridApiError("503 unavailable"))
    hass = _mock_hass_stops_after(2)
    wake_event = asyncio.Event()

    await mqtt_wake.run_loop(
        hass=hass,
        api_client=api,
        api_key="k",
        wake_event=wake_event,
    )

    # Two failed iterations → two backoff sleeps (initial 5s, then 10s)
    assert sleeps[:2] == [
        float(mqtt_wake.BACKOFF_INITIAL_S),
        float(mqtt_wake.BACKOFF_INITIAL_S * 2),
    ]


@pytest.mark.asyncio
async def test_client_torn_down_before_backoff_sleep(paho_fake, token_payload, monkeypatch):
    """On a failed connect, the paho client's network loop MUST be stopped
    BEFORE the backoff sleep.

    Regression: previously `loop_stop()`/`disconnect()` lived in a `finally`
    that ran AFTER the `except` block's `await asyncio.sleep(backoff)`, so
    paho's `connect_async`/`loop_start` network thread kept auto-reconnecting
    to a dead broker for the ENTIRE backoff window — flooding the log with
    `on_disconnect rc=7` every few seconds (observed 2026-07-03 against the
    torn-down staging broker). The client must be torn down before we sleep.
    """
    from custom_components.svitgrid import mqtt_wake

    # Make the CONNECT handshake time out fast (we never trigger on_connect).
    monkeypatch.setattr(mqtt_wake, "CONNECT_TIMEOUT_S", 0.02)

    loop_stopped_at_sleep: list[bool] = []

    async def _record_sleep(delay):
        # Capture whether the paho client was already torn down at the moment
        # we enter the backoff sleep. (Do not actually sleep.)
        client = paho_fake.instances[-1] if paho_fake.instances else None
        loop_stopped_at_sleep.append(bool(client is not None and client.loop_stopped))

    monkeypatch.setattr(asyncio, "sleep", _record_sleep)

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(1)  # one failing iteration
    wake_event = asyncio.Event()

    # Never trigger_connect → the CONNECT wait times out → except → backoff.
    await mqtt_wake.run_loop(
        hass=hass,
        api_client=api,
        api_key="k",
        wake_event=wake_event,
    )

    assert loop_stopped_at_sleep, "expected a backoff sleep after the connect timeout"
    assert loop_stopped_at_sleep[0] is True, (
        "paho client network loop must be stopped BEFORE backing off, "
        "otherwise it reconnect-floods the dead broker during the whole backoff"
    )


@pytest.mark.asyncio
async def test_returns_silently_if_paho_unavailable(monkeypatch, token_payload):
    """No paho-mqtt installed → log error and return without crashing."""
    # Ensure paho is NOT importable.
    for k in list(sys.modules):
        if k.startswith("paho"):
            sys.modules.pop(k)
    # Force ImportError for paho.mqtt.client
    real_import = (
        __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__
    )

    def fake_import(name, *args, **kwargs):
        if name == "paho.mqtt.client" or name.startswith("paho.mqtt"):
            raise ImportError("paho not installed (test stub)")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)

    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(99)  # would loop forever if not for ImportError exit
    wake_event = asyncio.Event()

    # Should return without error, without calling get_mqtt_token.
    await run_loop(hass=hass, api_client=api, api_key="k", wake_event=wake_event)
    api.get_mqtt_token.assert_not_awaited()


# ─── Event-loop hygiene ────────────────────────────────────────────────
#
# Regression: HA's blocking-call detector fired on every integration setup —
#   "Detected blocking call to listdir ... inside the event loop by custom
#    integration 'svitgrid' at mqtt_wake.py, line 113: import paho.mqtt.client"
#   "Detected blocking call to load_default_certs ... at line 148: tls_set()"
#
# `run_loop` is started with hass.async_create_background_task, which uses an
# EAGER task — the coroutine body runs synchronously on the event loop until its
# first suspending await. So the lazy paho import ran inline during
# async_setup_entry, stat-ing site-packages; and tls_set() reads the system
# trust store off disk. Both stall the whole event loop, which is why the
# warnings coincided with adding the integration.


@pytest.mark.asyncio
async def test_blocking_work_is_dispatched_to_the_executor(paho_fake, token_payload):
    """The paho import and tls_set must not run on the event loop."""
    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(1)
    wake_event = asyncio.Event()

    async def _drive():
        for _ in range(40):
            # Wait for the client to be fully wired, not merely constructed:
            # tls_set() now goes through the executor, so there is an await
            # between Client() and the callbacks being attached.
            if paho_fake.instances and paho_fake.instances[-1].on_connect:
                break
            await asyncio.sleep(0.01)
        if paho_fake.instances:
            client = paho_fake.instances[-1]
            client.trigger_connect(rc=0)
            await asyncio.sleep(0.05)
            client.trigger_disconnect(rc=0)
            await asyncio.sleep(0)

    await asyncio.gather(
        run_loop(hass=hass, api_client=api, api_key="k", wake_event=wake_event),
        _drive(),
    )

    client = paho_fake.instances[-1]
    assert client.tls_set_called, "precondition: TLS still configured"

    dispatched = hass.executor_jobs
    assert dispatched, "no blocking work was handed to the executor at all"

    # The import: dispatched as importlib.import_module(...).
    assert any(getattr(f, "__name__", "") == "import_module" for f in dispatched), (
        f"the paho import must go through the executor; got {dispatched}"
    )

    # tls_set: dispatched as the bound method of this iteration's client.
    assert any(getattr(f, "__name__", "") == "tls_set" for f in dispatched), (
        f"tls_set must go through the executor; got {dispatched}"
    )


@pytest.mark.asyncio
async def test_missing_paho_still_disables_wake_bell_gracefully(token_payload):
    """A genuinely absent paho must log and return, not raise.

    The import moved into the executor, so the ImportError now surfaces from an
    awaited call rather than an inline statement — it must still be caught.
    """
    from custom_components.svitgrid import mqtt_wake

    for name in ("paho.mqtt.client", "paho.mqtt", "paho"):
        sys.modules.pop(name, None)
    sys.modules["paho"] = None  # forces ImportError on import_module

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token_payload)
    hass = _mock_hass_stops_after(1)

    try:
        await mqtt_wake.run_loop(hass=hass, api_client=api, api_key="k", wake_event=asyncio.Event())
    finally:
        sys.modules.pop("paho", None)

    api.get_mqtt_token.assert_not_awaited()


# ─── direct commands (svitgrid P-159) ──────────────────────────────────


async def _drive_direct(paho_fake, token, direct, messages=(), during=None):
    """One session of run_loop with `direct`; returns the fake client."""
    from custom_components.svitgrid.mqtt_wake import run_loop

    api = MagicMock()
    api.get_mqtt_token = AsyncMock(return_value=token)
    wake_event = asyncio.Event()

    async def _drive():
        for _ in range(40):
            if paho_fake.instances and paho_fake.instances[-1].on_connect:
                break
            await asyncio.sleep(0.01)
        client = paho_fake.instances[-1]
        client.trigger_connect(rc=0)
        await asyncio.sleep(0)
        for topic, payload, retain in messages:
            client.on_message(
                client, None, types.SimpleNamespace(topic=topic, payload=payload, retain=retain)
            )
        await asyncio.sleep(0)
        if during is not None:
            during(client)
        client.trigger_disconnect(rc=0)

    await asyncio.gather(
        run_loop(
            hass=_mock_hass_stops_after(1),
            api_client=api,
            api_key="k",
            wake_event=wake_event,
            direct=direct,
        ),
        _drive(),
    )
    assert not wake_event.is_set()
    return paho_fake.instances[-1]


def _direct(allowed=True):
    from custom_components.svitgrid.direct_commands import DirectCommands

    direct = DirectCommands(
        ledger=MagicMock(),
        api_client=MagicMock(),
        api_key="k",
        allowed=AsyncMock(return_value=allowed),
    )
    direct.receive = MagicMock()
    return direct


def _with_keys(token_payload):
    from .direct_support import TOKEN

    broker = {**token_payload["broker"], "deviceId": "device-1"}
    return {**token_payload, "broker": broker, "directCommands": TOKEN}


_COMMANDS = "devices/device-1/commands"


@pytest.mark.asyncio
async def test_direct_commands_use_the_same_connection(paho_fake, token_payload):
    direct = _direct()
    sent = []

    def _during(client):
        client.is_connected = lambda: True
        client.publish = lambda *a, **k: (sent.append((a, k)), types.SimpleNamespace(rc=0))[1]
        assert direct._publish_stage("c", "received", {}) is True
        client.is_connected = lambda: False
        assert direct._publish_stage("c", "received", {}) is False

    client = await _drive_direct(
        paho_fake,
        _with_keys(token_payload),
        direct,
        [(_COMMANDS, b"good", False), (_COMMANDS, b"old", True), (_COMMANDS, b"x" * 4097, False)],
        _during,
    )
    assert (_COMMANDS, 1) in client.subscriptions
    direct.receive.assert_called_once_with(b"good")
    ((args, kwargs),) = sent
    assert args[0] == "devices/device-1/results" and kwargs == {"qos": 1}
    assert json.loads(args[1]) == {"commandId": "c", "stage": "received"}
    # Closed with the connection.
    assert direct._publish_stage("c", "received", {}) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_keys", "island", "no_device_id"])
async def test_without_keys_or_on_an_island_no_direct_topic(paho_fake, token_payload, case):
    token = _with_keys(token_payload)
    if case == "no_keys":
        del token["directCommands"]
    if case == "no_device_id":
        del token["broker"]["deviceId"]
    client = await _drive_direct(paho_fake, token, _direct(allowed=case != "island"))
    assert len(client.subscriptions) == 2
    assert not any(topic.endswith("/commands") for topic, _ in client.subscriptions)
