"""Every key a step reads is in the form it shows, and the other way round.

`add_inverter` read `connection`, which `manual_meta` offered: nobody could
add a stick inverter that way, and the tests passed the key by hand.
"""

from __future__ import annotations

import ast
import inspect

import pytest

from custom_components.svitgrid import config_flow

_TREE = ast.parse(inspect.getsource(config_flow))
_STEPS = {
    f"{cls.name}.{fn.name}": fn
    for cls in ast.walk(_TREE)
    if isinstance(cls, ast.ClassDef)
    for fn in cls.body
    if isinstance(fn, ast.AsyncFunctionDef) and fn.name.startswith("async_step_")
}


def _text(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _read(fn) -> set[str]:
    """`user_input["key"]`, `user_input.get("key")` and `"key" in user_input`."""

    def is_input(node):
        return isinstance(node, ast.Name) and node.id == "user_input"

    keys = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Subscript) and is_input(node.value):
            keys.add(_text(node.slice))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "get" and is_input(node.func.value):
                keys.add(_text(node.args[0]))
        elif isinstance(node, ast.Compare) and is_input(node.comparators[0]):
            keys.add(_text(node.left))
    return keys - {None}


def _offered(fn) -> set[str]:
    return {
        _text(node.args[0])
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("Required", "Optional")
        and node.args
    } - {None}


def test_the_steps_with_a_form_are_seen():
    forms = [name for name, fn in _STEPS.items() if _offered(fn)]
    assert len(forms) >= 9
    assert "SvitgridOptionsFlow.async_step_add_inverter" in forms


@pytest.mark.parametrize("name", [n for n, fn in _STEPS.items() if _read(fn) or _offered(fn)])
def test_a_step_reads_what_it_offers(name):
    fn = _STEPS[name]
    assert _read(fn) <= _offered(fn)
    takes_all = any(isinstance(n, ast.Attribute) and n.attr == "items" for n in ast.walk(fn))
    assert takes_all or _offered(fn) <= _read(fn)
