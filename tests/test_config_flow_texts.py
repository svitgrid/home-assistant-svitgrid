"""Every text of the first pairing, and from "Configure" to the chosen Wi-Fi stick.

(svitgrid D-3743.)

Home Assistant shows the English text for one that a language lacks, and the
bare key for one that English lacks. Neither is an error anywhere.
"""

import inspect
import json
import re
from pathlib import Path

import pytest

from custom_components.svitgrid import config_flow
from custom_components.svitgrid.config_flow import (
    EybondCollectorSteps,
    SvitgridConfigFlow,
    SvitgridOptionsFlow,
)
from custom_components.svitgrid.eybond_at.setup import network_screen

BASE = Path(config_flow.__file__).parent
FILES = ["strings.json", "translations/en.json", "translations/uk.json"]
# Leaves this path: what maps sensors, and what removes an inverter.
OTHER_STEPS = {"add_inverter_entities", "remove_inverter"}
OTHER_REASONS = {"cannot_remove_last_inverter"}
CODE = "".join(map(inspect.getsource, (EybondCollectorSteps, SvitgridOptionsFlow)))
# The manual setup, which no screen leads to since 2026-09-14.
MANUAL = ("/config/step/manual_", "/config/error/no_entities_selected")
PAIRING = "".join(
    inspect.getsource(step)
    for name, step in vars(SvitgridConfigFlow).items()
    if inspect.isfunction(step) and not name.startswith(("async_step_manual", "async_step_harvest"))
)


def flat(node, path="") -> dict[str, str]:
    if not isinstance(node, dict):
        return {path: node}
    return {k: v for name, sub in node.items() for k, v in flat(sub, f"{path}/{name}").items()}


def texts(file: str) -> dict[str, str]:
    return flat(json.loads((BASE / file).read_text(encoding="utf-8")))


def shown_steps() -> set[str]:
    named = re.findall(r'(?:step_id=|_eybond_nothing_fits\()"(\w+)"', CODE)
    network = re.findall(r'"(eybond_network\w*)"', inspect.getsource(network_screen))
    return {*named, *network} - OTHER_STEPS - {"eybond_search"}  # that one is a progress


def on_the_path(key: str) -> bool:
    """Whether a text is one of the pairing, or of the way to the stick."""
    if key.startswith("/config/"):
        return not key.startswith(MANUAL)
    if not key.startswith("/options/"):
        return False
    _, _, section, name, *rest = key.split("/")
    if section == "step":
        sensor = name in ("init", "edit_inverter") and rest[0] == "data"
        return name not in OTHER_STEPS and (not sensor or rest[1] == "inverter_id")
    return name not in OTHER_REASONS


def needed() -> set[str]:
    """What the code of the path asks for."""
    options = "/options"
    menu = re.search(r"options = \[(.*?)\]", inspect.getsource(SvitgridOptionsFlow.async_step_init))
    ways = re.findall(r'"(eybond_\w+)"', inspect.getsource(EybondCollectorSteps._eybond_other_ways))
    keys = {f"{options}/step/{s}/{t}" for s in shown_steps() for t in ("title", "description")}
    keys |= {f"{options}/step/init/menu_options/{o}" for o in re.findall(r'"(\w+)"', menu[1])}
    for step in re.findall(r'_eybond_nothing_fits\("(\w+)"\)', CODE):
        # The options flow has something to keep, and never finishes "later".
        keys |= {
            f"{options}/step/{step}/menu_options/{way}" for way in ways if way != "eybond_later"
        }
    for way in ways:
        keys.add(f"/selector/eybond_other/options/{way.removeprefix('eybond_')}")
    keys |= {
        f"{options}/step/{step}/data/{field}"
        for step in shown_steps()
        if step.startswith("eybond_network")
        for field in ("advertised_ip", "collector_ip")
    }
    keys |= {
        f"{options}/step/eybond_collector/data/{field}"
        for field in ("collector_pn", "inverter_serial", "model_id", "other")
    }
    keys |= {f"{options}/step/edit_inverter/data/inverter_id"}
    keys |= {f"{options}/step/add_collector_inverter/data/preset_id"}
    keys |= {f"{options}/progress/{p}" for p in re.findall(r'progress_action="(\w+)"', CODE)}
    errors = re.findall(r'errors\["\w+"\] = "(\w+)"|: "(required)"', CODE)
    keys |= {f"{options}/error/{a or b}" for a, b in errors}
    keys |= {
        f"{options}/abort/{r}"
        for r in re.findall(r'reason="(\w+)"', CODE)
        if r not in OTHER_REASONS
    }
    return keys


def pairing() -> set[str]:
    """What the code of the first pairing asks for."""
    keys = set()
    for step in set(re.findall(r'step_id="(pair\w*)"', PAIRING)) - {
        "pair_finalize",
        "pair_aborted",
    }:
        keys.add(f"/config/step/{step}/title")
    for step, menu in re.findall(r'step_id="(\w+)",\s+menu_options=\[(.*?)\]', PAIRING):
        keys.add(f"/config/step/{step}/description")
        keys |= {f"/config/step/{step}/menu_options/{o}" for o in re.findall(r'"(\w+)"', menu)}
    keys |= {f"/config/progress/{p}" for p in re.findall(r'"(waiting_for_\w+)"', PAIRING)}
    reasons = re.findall(r'reason(?: = |=|=self\._pair_abort_reason or )"(\w+)"', PAIRING)
    keys |= {f"/config/abort/{r}" for r in reasons}
    keys |= {
        f"/config/step/{step}/{text}"
        for step in shown_steps()
        if step.startswith("eybond_")
        for text in ("title", "description")
    }
    return keys


def path_texts() -> set[str]:
    return needed() | pairing() | set(filter(on_the_path, texts(FILES[1])))


def test_the_code_is_still_read_right():
    """The patterns above find nothing in code that was written another way."""
    assert {
        "init",
        "add_inverter",
        "add_collector_inverter",
        "edit_inverter",
        "eybond_collector",
        "eybond_wrong_battery",
        "eybond_no_pn",
        "eybond_nothing",
        "eybond_network",
        "eybond_network_container",
    } <= shown_steps()
    assert {
        "/options/step/init/menu_options/edit_inverter",
        "/options/step/eybond_nothing/menu_options/eybond_keep",
        "/options/progress/eybond_search",
        "/options/error/no_collector_selected",
        "/options/abort/addon_too_old",
        "/options/abort/inverter_not_found",
    } <= needed()
    assert {
        "/config/step/pair/title",
        "/config/step/pair_approval/menu_options/pair_approve",
        "/config/step/pair_approval_add/menu_options/pair_approve_view",
        "/config/step/pair_cloud_approval/menu_options/pair_cloud_reject",
        "/config/progress/waiting_for_mobile",
        "/config/progress/waiting_for_mobile_after_refusal",
        "/config/progress/waiting_for_phone",
        "/config/abort/pairing_expired",
        "/config/abort/pairing_failed",
        "/config/abort/claim_not_buildable",
        "/config/abort/phone_added",
        "/config/abort/already_in_progress",
        "/config/step/eybond_collector/title",
    } <= pairing()


@pytest.mark.parametrize("file", FILES)
def test_every_text_of_the_path_exists(file):
    have = texts(file)
    lacking = {k for k in path_texts() if not have.get(k, "").strip()}
    assert not lacking


@pytest.mark.parametrize("file", [FILES[0], FILES[2]])
def test_each_text_has_the_values_of_the_english_one(file):
    english, have = texts(FILES[1]), texts(file)
    for key in filter(have.get, path_texts()):
        assert set(re.findall(r"{(\w+)}", have[key])) == set(re.findall(r"{(\w+)}", english[key]))


def test_the_ukrainian_ones_are_ukrainian():
    have = texts(FILES[2])
    for key in path_texts():
        assert re.search("[а-яіїєґ]", have[key]), key
        assert not re.search("[ыэъё]|модул", have[key], re.IGNORECASE), key


@pytest.mark.parametrize("file", FILES)
def test_the_edit_step_speaks_of_both_kinds(file):
    """It chooses the inverter, and leads to its stick or to its sensors."""
    have = texts(file)
    for step in ("init", "edit_inverter"):
        text = have[f"/options/step/{step}/description"]
        assert re.search("Wi-Fi[ -](stick|стік)", text) and re.search("sensor|датчик", text)
