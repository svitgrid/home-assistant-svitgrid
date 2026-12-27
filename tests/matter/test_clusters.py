"""A Matter socket's units, its endpoints and its setup code."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.svitgrid.matter.clusters import (
    Endpoints,
    choose_endpoints,
    clean_setup_code,
    product_ids,
    read_socket,
)


class Node:
    available = True

    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values

    def has(self, endpoint: int, cluster: int, attribute: int) -> bool:
        return f"{endpoint}/{cluster}/{attribute}" in self.values

    def value(self, endpoint: int, cluster: int, attribute: int) -> Any:
        return self.values.get(f"{endpoint}/{cluster}/{attribute}")


def test_the_units_become_watts_volts_milliamps_and_watt_hours():
    node = Node(
        {
            "1/6/0": True,
            "2/144/4": 230_100,
            "2/144/5": 52,
            "2/144/8": 12_500,
            "2/145/1": SimpleNamespace(energy=1_234_500),
        }
    )
    v = read_socket(node, 1, 2)
    assert v.on is True
    assert (v.voltage_v, v.current_ma, v.power_w, v.energy_wh) == (230.1, 52, 12.5, 1234.5)
    assert v.counts_energy is True


def test_null_reads_as_absent_never_as_zero():
    """The client gives null as None or as its own `Nullable` object."""
    nullable = object()
    node = Node(
        {"1/6/0": True, "1/144/4": None, "1/144/5": nullable, "1/144/8": nullable, "1/145/1": None}
    )
    v = read_socket(node, 1, 1)
    assert (v.power_w, v.voltage_v, v.current_ma, v.energy_wh) == (None, None, None, None)
    assert v.counts_energy is True, "a null count is still the socket's own"


def test_zero_is_a_value():
    v = read_socket(Node({"1/6/0": False, "1/144/8": 0}), 1, 1)
    assert v.on is False and v.power_w == 0 and v.counts_energy is False


def test_a_negative_value_reads_as_zero():
    """The readings route refuses the whole batch for a negative number."""
    assert read_socket(Node({"1/6/0": True, "1/144/8": -300}), 1, 1).power_w == 0


def test_a_socket_without_a_meter_has_no_power():
    v = read_socket(Node({"1/6/0": True}), 1, None)
    assert v.on is True and v.power_w is None and v.counts_energy is False


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        pytest.param({"1/6/0": True, "1/144/8": 1}, Endpoints(1, 1), id="same endpoint"),
        pytest.param({"1/6/0": True, "2/144/8": 1}, Endpoints(1, 2), id="own meter endpoint"),
        pytest.param({"1/6/0": True}, Endpoints(1, None), id="no meter"),
        pytest.param(
            {"2/6/0": True, "10/6/0": True, "1/29/0": []}, Endpoints(2, None), id="first outlet"
        ),
        pytest.param(
            {"1/6/0": True, "2/6/0": True, "2/144/8": 1},
            Endpoints(1, None),
            id="the meter of another outlet",
        ),
        pytest.param(
            {
                "1/6/0": True,
                "2/6/0": True,
                "3/144/8": 1,
                "3/156/0": [2],
                "4/144/8": 1,
                "4/156/0": [1],
            },
            Endpoints(1, 4),
            id="power topology names the outlet",
        ),
        pytest.param({"0/40/2": 1, "1/144/8": 1}, None, id="no On/Off"),
        pytest.param({"1/16/0": True, "1/6/16384": True}, None, id="look-alike paths"),
    ],
)
def test_chooses_the_endpoints(attributes, expected):
    assert choose_endpoints(attributes) == expected


def test_reads_the_vendor_and_product():
    assert product_ids({"0/40/2": 4447, "0/40/4": 9}) == (4447, 9)
    assert product_ids({"0/40/2": None}) == (None, None)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        # The Matter SDK's example device: passcode 20202021, discriminator 3840.
        ("34970112332", "34970112332"),
        (" 3497-011-2332 ", "34970112332"),
        ("MT:Y.K9042C00KA0648G00", "MT:Y.K9042C00KA0648G00"),
        ("mt:Y.K9042C00KA0648G00", "MT:Y.K9042C00KA0648G00"),
        ("34970112333", None),
        ("3497011233", None),
        ("MT:short", None),
        ("", None),
        (None, None),
        (34970112332, None),
    ],
)
def test_checks_the_setup_code(text, code):
    assert clean_setup_code(text) == code
