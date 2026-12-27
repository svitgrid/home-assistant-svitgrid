"""The adapter to Home Assistant's `matter` integration.

That integration's packages are not installed here, so the modules the
adapter imports are fakes. Their shapes were checked against the sources that
`matter/adapter.py` names."""

from __future__ import annotations

import asyncio
import logging
import sys
from enum import Enum
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.svitgrid.matter import adapter as adapter_module
from custom_components.svitgrid.matter.adapter import HaMatterAdapter, MatterFailure

CODE = "34970112332"


class FakeEventType(Enum):
    ATTRIBUTE_UPDATED = "attribute_updated"


class OnOff:
    class Commands:
        class On:
            pass

        class Off:
            pass


class ServerError(Exception):
    """`matter_server.common.errors.MatterError`."""

    def __init__(self, error_code: int, reason: str | None = None) -> None:
        super().__init__(f"Commission failed for {CODE}")
        self.error_code = error_code
        if reason is not None:
            self.reason = reason


class FakeClient:
    """`matter_server.client.MatterClient`, as far as the adapter uses it."""

    def __init__(self) -> None:
        self.nodes: dict[int, Any] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.error: BaseException | None = None
        self.subscriptions: dict[tuple[int, str], Any] = {}

    async def commission_with_code(self, code: str, network_only: bool = False):
        self.calls.append((code, network_only))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(node_id=12, attributes={"1/6/0": True})

    def get_node(self, node_id: int):
        if node_id not in self.nodes:
            raise ServerError(5)
        return self.nodes[node_id]

    async def send_device_command(self, node_id: int, endpoint_id: int, command: Any):
        self.calls.append((node_id, endpoint_id, type(command).__name__))
        if self.error is not None:
            raise self.error

    def subscribe_events(
        self, callback, event_filter=None, node_filter=None, attr_path_filter=None
    ):
        assert event_filter is FakeEventType.ATTRIBUTE_UPDATED
        key = (node_filter, attr_path_filter)
        assert key not in self.subscriptions
        self.subscriptions[key] = callback
        return lambda: self.subscriptions.pop(key)


@pytest.fixture
def ha(monkeypatch):
    """A Home Assistant with the `matter` integration loaded."""
    entry = SimpleNamespace(state=ConfigEntryState.LOADED)
    ha = SimpleNamespace(client=FakeClient(), entry=entry, entries=[entry])
    ha.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: ha.entries if domain == "matter" else []
        )
    )
    modules = {
        "homeassistant.components.matter.helpers": {
            "get_matter": lambda _hass: SimpleNamespace(matter_client=ha.client)
        },
        "matter_server.common.models": {"EventType": FakeEventType},
        "chip.clusters.Objects": {"OnOff": OnOff},
    }
    for name, members in modules.items():
        module = ModuleType(name)
        vars(module).update(members)
        monkeypatch.setitem(sys.modules, name, module)
    ha.adapter = HaMatterAdapter(ha.hass)
    return ha


async def _pairing_reason(ha) -> str:
    with pytest.raises(MatterFailure) as err:
        await ha.adapter.commission(CODE)
    assert err.value.__context__ is None, "the server's text may quote the code"
    return err.value.reason


async def _switch_reason(ha) -> str:
    with pytest.raises(MatterFailure) as err:
        await ha.adapter.switch(12, 1, True)
    return err.value.reason


async def test_commissions_a_device_on_the_network(ha):
    node = await ha.adapter.commission(CODE)
    assert (node.node_id, node.attributes) == (12, {"1/6/0": True})
    assert ha.client.calls == [(CODE, True)]


@pytest.mark.parametrize("state", [None, *(s for s in ConfigEntryState if s.name != "LOADED")])
async def test_without_a_loaded_integration_nothing_is_imported(ha, state, monkeypatch):
    for name in ("homeassistant.components.matter.helpers", "chip.clusters.Objects"):
        # None makes an import of it fail.
        monkeypatch.setitem(sys.modules, name, None)
    ha.entries = [] if state is None else [SimpleNamespace(state=state)]
    assert ha.adapter.ready() is False
    assert ha.adapter.node(12) is None
    ha.adapter.watch({(12, 1)}, lambda *_: None)
    assert await _pairing_reason(ha) == "host_not_ready"
    assert await _switch_reason(ha) == "socket_not_found"


async def test_an_integration_that_changed_its_interface_is_not_ready(ha, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "homeassistant.components.matter.helpers", None)
    assert ha.adapter.ready() is False
    assert ha.adapter.ready() is False
    assert caplog.text.count("Matter client is unavailable") == 1


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerError(1, "not-discovered"), "device_not_found"),
        (ServerError(1, "passcode-mismatch"), "code_invalid"),
        (ServerError(1, "invalid-payload"), "code_invalid"),
        (ServerError(1, "attestation-rejected"), "pairing_refused"),
        (ServerError(1, "timeout"), "timeout"),
        (ServerError(1, "other"), "pairing_refused"),
        # The servers that give no reason, or one added later.
        (ServerError(1), "pairing_refused"),
        (ServerError(1, "something-new"), "pairing_refused"),
        (ServerError(2), "timeout"),
        (ServerError(4), "timeout"),
        (ServerError(8), "code_invalid"),
        (TimeoutError(), "timeout"),
        # The client's own errors: not connected, or the server is too old.
        (RuntimeError(CODE), "host_not_ready"),
        # The client cancels its calls when its connection closes.
        (asyncio.CancelledError(), "host_not_ready"),
    ],
)
async def test_maps_a_failed_pairing(ha, error, reason, caplog):
    caplog.set_level(logging.DEBUG)
    ha.client.error = error
    assert await _pairing_reason(ha) == reason
    assert CODE not in caplog.text


async def test_a_pairing_that_never_answers_times_out(ha, monkeypatch):
    monkeypatch.setattr(adapter_module, "COMMISSION_TIMEOUT_S", 0.01)

    async def silent(_code, network_only=False):
        await asyncio.Event().wait()

    ha.client.commission_with_code = silent
    assert await _pairing_reason(ha) == "timeout"


async def test_cancelling_our_own_task_still_cancels_it(ha):
    async def silent(_code, network_only=False):
        await asyncio.Event().wait()

    ha.client.commission_with_code = silent
    task = asyncio.create_task(ha.adapter.commission(CODE))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_sends_on_and_off(ha):
    await ha.adapter.switch(12, 1, True)
    await ha.adapter.switch(12, 1, False)
    assert ha.client.calls == [(12, 1, "On"), (12, 1, "Off")]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerError(3), "socket_not_found"),
        (ServerError(4), "socket_not_found"),
        (ServerError(5), "socket_not_found"),
        (ServerError(7), "socket_timeout"),
        (TimeoutError(), "socket_timeout"),
        # Must not end the command poller, whose task runs the switch.
        (asyncio.CancelledError(), "socket_timeout"),
    ],
)
async def test_maps_a_failed_switch(ha, error, reason):
    ha.client.error = error
    assert await _switch_reason(ha) == reason


async def test_reads_an_attribute_only_when_the_device_has_it(ha):
    """The client gives a missing attribute its default, such as False."""

    def get_attribute_value(cluster, attribute):
        if attribute == 99:
            raise KeyError
        return {(6, 0): True}.get((cluster, attribute), False)

    endpoint = SimpleNamespace(
        has_attribute=lambda cluster, attribute: (cluster, attribute) in {(6, 0), (6, 99)},
        get_attribute_value=get_attribute_value,
    )
    ha.client.nodes[12] = SimpleNamespace(available=True, endpoints={1: endpoint})
    node = ha.adapter.node(12)
    assert node.available is True
    assert node.value(1, 6, 0) is True
    assert node.value(1, 6, 1) is None
    assert node.value(1, 6, 99) is None, "newer than the client's data model"
    assert node.value(2, 6, 0) is None
    assert ha.adapter.node(13) is None


async def test_watches_each_socket_once_and_again_after_a_reload(ha):
    changes = []

    def on_change(node_id, endpoint):
        changes.append((node_id, endpoint))

    ha.adapter.watch({(12, 1), (13, 2)}, on_change)
    ha.adapter.watch({(12, 1), (13, 2)}, on_change)
    assert set(ha.client.subscriptions) == {(12, "1/6/0"), (13, "2/6/0")}
    ha.client.subscriptions[(13, "2/6/0")](FakeEventType.ATTRIBUTE_UPDATED, True)
    assert changes == [(13, 2)]

    ha.adapter.watch({(12, 1)}, on_change)
    assert set(ha.client.subscriptions) == {(12, "1/6/0")}

    old, ha.client = ha.client, FakeClient()
    ha.adapter.watch({(12, 1)}, on_change)
    assert old.subscriptions == {}
    assert set(ha.client.subscriptions) == {(12, "1/6/0")}

    ha.adapter.unwatch()
    assert ha.client.subscriptions == {}


async def test_a_failed_subscription_does_not_reach_the_poll(ha, monkeypatch):
    monkeypatch.setitem(sys.modules, "matter_server.common.models", None)
    ha.adapter.watch({(12, 1)}, lambda *_: None)
    assert ha.client.subscriptions == {}
