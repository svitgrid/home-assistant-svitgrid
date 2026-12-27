"""The only module that touches Home Assistant's `matter` integration.

Every call was checked against these sources:

- `get_matter(hass)` in `homeassistant/components/matter/helpers.py` returns
  the integration's `MatterAdapter`, whose `matter_client` is the client of the
  running Matter server. Core 2024.1.0 to 2026.4.3 keep it in `hass.data`, and
  the 2027.1 development branch keeps it in the entry's `runtime_data`, so this
  module calls the helper and reads neither.
- The client is `matter_server.client.MatterClient`, from the PyPI packages
  python-matter-server (5.1.1 in core 2024.1.0, 8.1.0 in 2025.12.0) and
  matter-python-client (0.4.1 in 2026.4.3, 1.6.2 in the development branch).
  `commission_with_code`, `get_node`, `send_device_command` and
  `subscribe_events` take the arguments used here in all of them.
- `OnOff.Commands.On` and `Off` in `chip.clusters.Objects` are what the
  integration's own `switch.py` sends.

Before core 2024.6.0 the client's data model has no power or energy cluster.
Such a socket switches and reports on or off, with no power.

Nothing is imported until the integration is loaded, because an install
without it may not have its packages. Errors are read by their `error_code`
and `reason`, so no exception class is imported either. An exception's text is
never logged or passed on: the server may quote the setup code in it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from ..tuya.host import SOCKET_NOT_FOUND, SOCKET_TIMEOUT
from .clusters import ON_OFF, ON_OFF_STATE

_LOGGER = logging.getLogger(__name__)

MATTER_DOMAIN = "matter"

# The reasons a pairing fails, as the API takes them.
CODE_INVALID = "code_invalid"
DEVICE_NOT_FOUND = "device_not_found"
PAIRING_REFUSED = "pairing_refused"
TIMEOUT = "timeout"
NO_ON_OFF = "no_on_off"
HOST_NOT_READY = "host_not_ready"

# The server searches for the device for up to 3 minutes, then pairs it.
COMMISSION_TIMEOUT_S = 300.0
SWITCH_TIMEOUT_S = 15.0

# `CommissionFailureReason` of the Matter server (matter-js/matterjs-server),
# set on the exception by matter-python-client 1.6.2. Older clients and the
# Python server give no reason.
_COMMISSION_REASONS = {
    "not-discovered": DEVICE_NOT_FOUND,
    "passcode-mismatch": CODE_INVALID,
    "invalid-payload": CODE_INVALID,
    "attestation-rejected": PAIRING_REFUSED,
    "timeout": TIMEOUT,
    "other": PAIRING_REFUSED,
}

# `error_code` values of `matter_server.common.errors`.
_INTERVIEW_FAILED = 2
_NODE_NOT_READY = 3
_NODE_NOT_RESOLVING = 4
_NODE_NOT_EXISTS = 5
_INVALID_ARGUMENTS = 8


class MatterFailure(Exception):
    """A pairing or a switch that failed. `reason` goes to the API."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ConnectionLost(Exception):
    """The client dropped its connection to the Matter server."""


@dataclass(frozen=True)
class CommissionedNode:
    node_id: int
    # Raw values, keyed `endpoint/cluster/attribute` in decimal.
    attributes: dict[str, Any]


OnChange = Callable[[int, int], None]


async def _bounded(call: Awaitable[Any], seconds: float) -> Any:
    """Awaits a client call. `MatterClient.disconnect` cancels the futures of
    the calls in flight, which would look like the cancellation of our own
    task and end the command poller, so it becomes an ordinary error."""
    try:
        async with asyncio.timeout(seconds):
            return await call
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        raise _ConnectionLost from None


def _commission_reason(err: Exception) -> str:
    if isinstance(err, TimeoutError):
        return TIMEOUT
    code = getattr(err, "error_code", None)
    if not isinstance(code, int):
        # Not an answer of the server: the connection to it failed, or it is
        # too old for a pairing on the network only.
        return HOST_NOT_READY
    reason = _COMMISSION_REASONS.get(getattr(err, "reason", None) or "")
    if reason is not None:
        return reason
    if code == _INVALID_ARGUMENTS:
        return CODE_INVALID
    if code in (_INTERVIEW_FAILED, _NODE_NOT_RESOLVING):
        # The device took the code, then stopped answering.
        return TIMEOUT
    return PAIRING_REFUSED


class HaNode:
    """A `matter_server.client.models.node.MatterNode`."""

    def __init__(self, node: Any) -> None:
        self._node = node

    @property
    def available(self) -> bool:
        return bool(self._node.available)

    def has(self, endpoint: int, cluster: int, attribute: int) -> bool:
        found = self._node.endpoints.get(endpoint)
        return found is not None and bool(found.has_attribute(cluster, attribute))

    def value(self, endpoint: int, cluster: int, attribute: int) -> Any:
        """The value the server's subscription last brought. An attribute the
        device lacks is None: the client would give its default, such as
        False for On/Off."""
        if not self.has(endpoint, cluster, attribute):
            return None
        try:
            return self._node.endpoints[endpoint].get_attribute_value(cluster, attribute)
        except KeyError:
            # Newer than the client's data model.
            return None


class HaMatterAdapter:
    """Commissions, reads and switches devices through Home Assistant."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._warned = False
        self._watched_client: Any = None
        self._watches: dict[tuple[int, int], Callable[[], None]] = {}

    def _client(self) -> Any | None:
        """The running client, or None while the integration isn't loaded. It
        is looked up each time, because a reload replaces it."""
        entries = self._hass.config_entries.async_entries(MATTER_DOMAIN)
        if not any(e.state is ConfigEntryState.LOADED for e in entries):
            return None
        try:
            from homeassistant.components.matter.helpers import get_matter

            return get_matter(self._hass).matter_client
        except Exception as err:  # noqa: BLE001 - another integration's internals
            if not self._warned:
                self._warned = True
                _LOGGER.warning(
                    "Home Assistant's Matter client is unavailable: %s", type(err).__name__
                )
            return None

    def ready(self) -> bool:
        return self._client() is not None

    async def commission(self, code: str) -> CommissionedNode:
        """Pairs a device that is on the network already. Raises
        `MatterFailure` with a pairing reason."""
        client = self._client()
        if client is None:
            raise MatterFailure(HOST_NOT_READY)
        try:
            data = await _bounded(
                client.commission_with_code(code, network_only=True), COMMISSION_TIMEOUT_S
            )
            return CommissionedNode(int(data.node_id), dict(data.attributes))
        except Exception as err:  # noqa: BLE001
            reason = _commission_reason(err)
            _LOGGER.warning("Matter pairing failed: %s (%s)", reason, type(err).__name__)
        # Outside the handler, so the exception that may quote the code is not
        # chained to this one.
        raise MatterFailure(reason)

    def node(self, node_id: int) -> HaNode | None:
        client = self._client()
        if client is None:
            return None
        try:
            return HaNode(client.get_node(node_id))
        except Exception:  # noqa: BLE001 - NodeNotExists, which is not imported
            return None

    async def switch(self, node_id: int, endpoint: int, on: bool) -> None:
        """Sends On or Off. Raises `MatterFailure` with a `set_state` reason."""
        client = self._client()
        if client is None:
            raise MatterFailure(SOCKET_NOT_FOUND)
        try:
            from chip.clusters.Objects import OnOff

            await _bounded(
                client.send_device_command(
                    node_id=node_id,
                    endpoint_id=endpoint,
                    command=OnOff.Commands.On() if on else OnOff.Commands.Off(),
                ),
                SWITCH_TIMEOUT_S,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Matter switch of node %s failed", node_id, exc_info=True)
            absent = getattr(err, "error_code", None) in (
                _NODE_NOT_READY,
                _NODE_NOT_RESOLVING,
                _NODE_NOT_EXISTS,
            )
            raise MatterFailure(SOCKET_NOT_FOUND if absent else SOCKET_TIMEOUT) from err

    def watch(self, sockets: set[tuple[int, int]], on_change: OnChange) -> None:
        """Calls `on_change(node_id, endpoint)` when one of `sockets` turns on
        or off. Call it again after any change: it subscribes only what is
        missing, and starts over on the new client after a reload."""
        client = self._client()
        if client is not self._watched_client:
            self._unwatch(set(self._watches))
            self._watched_client = client
        self._unwatch(set(self._watches) - sockets)
        if client is None:
            return
        try:
            self._subscribe(client, sockets - set(self._watches), on_change)
        except Exception:  # noqa: BLE001
            # The readings still carry the state every 30 seconds, and the
            # poll that applies the config must go on to its commands.
            _LOGGER.debug("Matter subscription failed", exc_info=True)

    def _subscribe(self, client: Any, sockets: set[tuple[int, int]], on_change: OnChange) -> None:
        if not sockets:
            return
        from matter_server.common.models import EventType

        for node_id, endpoint in sockets:

            def changed(
                _event: Any, _data: Any, node_id: int = node_id, endpoint: int = endpoint
            ) -> None:
                on_change(node_id, endpoint)

            self._watches[(node_id, endpoint)] = client.subscribe_events(
                changed,
                event_filter=EventType.ATTRIBUTE_UPDATED,
                node_filter=node_id,
                attr_path_filter=f"{endpoint}/{ON_OFF}/{ON_OFF_STATE}",
            )

    def unwatch(self) -> None:
        self._unwatch(set(self._watches))
        self._watched_client = None

    def _unwatch(self, sockets: set[tuple[int, int]]) -> None:
        for key in sockets:
            # The client drops its subscriptions by itself when it closes.
            with contextlib.suppress(Exception):
                self._watches.pop(key)()
