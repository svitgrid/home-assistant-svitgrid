"""The Matter clusters of a Wi-Fi socket, their units and its setup code."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol

ON_OFF = 0x0006
ON_OFF_STATE = 0x0000

BASIC_INFORMATION = 0x0028
VENDOR_ID = 0x0002
PRODUCT_ID = 0x0004

POWER = 0x0090
POWER_VOLTAGE = 0x0004
POWER_CURRENT = 0x0005
POWER_ACTIVE = 0x0008

ENERGY = 0x0091
ENERGY_IMPORTED = 0x0001

POWER_TOPOLOGY = 0x009C
AVAILABLE_ENDPOINTS = 0x0000


class NodeView(Protocol):
    """One commissioned device, as the adapter shows it."""

    @property
    def available(self) -> bool: ...

    def has(self, endpoint: int, cluster: int, attribute: int) -> bool: ...

    def value(self, endpoint: int, cluster: int, attribute: int) -> Any: ...


@dataclass(frozen=True)
class SocketValues:
    """What a socket reports. A value it does not know is None, never zero."""

    on: bool | None = None
    power_w: float | None = None
    voltage_v: float | None = None
    current_ma: float | None = None
    energy_wh: float | None = None
    # Whether the socket counts energy itself, also while its count is null.
    counts_energy: bool = False


@dataclass(frozen=True)
class Endpoints:
    on_off: int
    power: int | None


def _number(value: Any) -> float | None:
    """A number, or None for null: the client's `Nullable`, None or a bool.
    A negative value reads as 0, because the readings route refuses the whole
    batch for one."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return max(0.0, float(value))


def _scaled(value: Any, divisor: float) -> float | None:
    number = _number(value)
    return None if number is None else number / divisor


def read_socket(node: NodeView, endpoint: int, power_endpoint: int | None) -> SocketValues:
    """The socket's values in the units the API takes: W, V, mA and Wh."""
    on = node.value(endpoint, ON_OFF, ON_OFF_STATE)
    power_w = voltage_v = current_ma = None
    if power_endpoint is not None:
        power_w = _scaled(node.value(power_endpoint, POWER, POWER_ACTIVE), 1000)
        voltage_v = _scaled(node.value(power_endpoint, POWER, POWER_VOLTAGE), 1000)
        current_ma = _number(node.value(power_endpoint, POWER, POWER_CURRENT))
    energy_endpoint = next(
        (
            e
            for e in (power_endpoint, endpoint)
            if e is not None and node.has(e, ENERGY, ENERGY_IMPORTED)
        ),
        None,
    )
    energy_wh = None
    if energy_endpoint is not None:
        measured = node.value(energy_endpoint, ENERGY, ENERGY_IMPORTED)
        energy_wh = _scaled(getattr(measured, "energy", None), 1000)
    return SocketValues(
        on=on if isinstance(on, bool) else None,
        power_w=power_w,
        voltage_v=voltage_v,
        current_ma=current_ma,
        energy_wh=energy_wh,
        counts_energy=energy_endpoint is not None,
    )


def _endpoints_with(attributes: dict[str, Any], cluster: int, attribute: int) -> list[int]:
    suffix = f"/{cluster}/{attribute}"
    return sorted(int(path.split("/")[0]) for path in attributes if path.endswith(suffix))


def choose_endpoints(attributes: dict[str, Any]) -> Endpoints | None:
    """The endpoints to serve, from a device's raw attributes, keyed
    `endpoint/cluster/attribute` in decimal. None without an On/Off cluster.

    A device with several outlets is served by its first one. Its power comes
    from the same endpoint, or else from an endpoint with no On/Off of its own,
    because one that has it measures another outlet. A Power Topology list
    that leaves the outlet out rules the endpoint out too.
    """
    switches = _endpoints_with(attributes, ON_OFF, ON_OFF_STATE)
    if not switches:
        return None
    on_off = switches[0]
    meters = _endpoints_with(attributes, POWER, POWER_ACTIVE)
    if on_off in meters:
        return Endpoints(on_off, on_off)
    for meter in meters:
        measured = attributes.get(f"{meter}/{POWER_TOPOLOGY}/{AVAILABLE_ENDPOINTS}")
        elsewhere = isinstance(measured, list) and measured and on_off not in measured
        if meter not in switches and not elsewhere:
            return Endpoints(on_off, meter)
    return Endpoints(on_off, None)


def product_ids(attributes: dict[str, Any]) -> tuple[int | None, int | None]:
    """The vendor and product id, each None when the device gives none."""

    def number(attribute: int) -> int | None:
        value = attributes.get(f"0/{BASIC_INFORMATION}/{attribute}")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return number(VENDOR_ID), number(PRODUCT_ID)


_QR_TEXT = re.compile(r"MT:[0-9A-Z.\-]{19,}")
_SEPARATORS = re.compile(r"[\s\-]+")

# The Verhoeff check digit's tables: Matter core specification, 5.1.4.1.
_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def clean_setup_code(text: Any) -> str | None:
    """The code as the Matter server takes it: `MT:...`, or 11 or 21 digits
    with no separators. None when it can't be a setup code. The server reports
    a mistyped code like any other failed pairing, so it is caught here."""
    if not isinstance(text, str):
        return None
    code = text.strip()
    if code[:3].upper() == "MT:":
        code = code.upper()
        return code if _QR_TEXT.fullmatch(code) else None
    code = _SEPARATORS.sub("", code)
    if len(code) not in (11, 21) or not (code.isascii() and code.isdigit()):
        return None
    check = 0
    for i, digit in enumerate(reversed(code)):
        check = _D[check][_P[i % 8][int(digit)]]
    return code if check == 0 else None
