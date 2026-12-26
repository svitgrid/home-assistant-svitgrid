"""Which inverters the cloud's list lets an island let go (svitgrid D-3743).

A healthy inverter that is taken out by mistake is worse than a stick that is
let go late, so most of these tests are about what changes nothing."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.svitgrid import cloud_inverters
from custom_components.svitgrid.cloud_inverters import FORGET_S, async_note_answer, compare

POLL = 300
ALL = ["deye", "stick", "stick-2"]
STICKS = ["stick", "stick-2"]


class Island:
    """Answers come one poll apart unless `at` says otherwise."""

    def __init__(self):
        self.state, self.now, self.configured = None, 1000.0, list(ALL)

    def hears(self, listed, *, after=POLL):
        self.now += after
        sticks = [i for i in STICKS if i in self.configured]
        self.state, gone = compare(self.state, listed, self.configured, sticks, self.now)
        self.configured = [i for i in self.configured if i not in gone]
        return gone


@pytest.fixture
def island():
    """One that has just heard a complete list."""
    made = Island()
    assert made.hears(ALL) == set()
    return made


def test_a_stick_goes_with_the_second_answer_without_it(island):
    assert island.hears(["deye", "stick-2"]) == set()
    assert island.hears(["deye", "stick-2"]) == {"stick"}
    assert island.hears(["deye", "stick-2"]) == set()


def test_two_sticks_go_together(island):
    assert island.hears(["deye"]) == set()
    assert island.hears(["deye"]) == {"stick", "stick-2"}


def test_another_inverter_never_goes(island):
    for _ in range(4):
        assert island.hears(STICKS) == set()


def test_a_stick_that_the_list_never_named_stays():
    island = Island()
    for _ in range(4):
        assert island.hears(["deye"]) == set()


def test_an_answer_that_names_it_again_starts_over(island):
    for _ in range(3):
        assert island.hears(["deye", "stick-2"]) == set()
        assert island.hears(ALL) == set()


def test_two_answers_within_one_poll_are_one(island):
    island.hears(["deye", "stick-2"])
    assert island.hears(["deye", "stick-2"], after=20) == set()
    assert island.hears(["deye", "stick-2"], after=POLL - 20) == {"stick"}


def test_a_sleep_that_ends_a_little_early_is_one_poll(island):
    island.hears(["deye", "stick-2"])
    assert island.hears(["deye", "stick-2"], after=POLL - 0.01) == {"stick"}


@pytest.mark.parametrize("pause", [FORGET_S + 1, -5000], ids=["long offline", "clock set back"])
def test_an_answer_from_another_time_does_not_count(island, pause):
    island.hears(["deye", "stick-2"])
    assert island.hears(["deye", "stick-2"], after=pause) == set()
    assert island.hears(["deye", "stick-2"]) == {"stick"}


@pytest.mark.parametrize(
    "listed",
    [None, [], "stick", {"stick": 1}, ["deye", 7], [None], ["somebody-else"]],
)
def test_an_answer_without_a_usable_list_changes_nothing(island, listed):
    """An older API sends no list. One that names no inverter of this setup is
    about something else, and the last inverter goes with the key (410)."""
    before = island.state
    for _ in range(3):
        assert island.hears(listed) == set()
    assert island.state == before


def test_an_added_inverter_starts_the_count_again(island):
    island.configured.remove("stick-2")
    island.hears(["deye"])
    island.configured.append("stick-2")
    assert island.hears(["deye"]) == set(), "right after it was added"
    assert island.hears(["deye"]) == set(), "the first answer without the other one"
    assert island.hears(["deye"]) == {"stick"}, "the added one was never named since"


def test_a_stick_that_was_deleted_and_added_again_is_new(island):
    island.hears(["deye", "stick-2"])
    assert island.hears(["deye", "stick-2"]) == {"stick"}
    island.configured.append("stick")
    for _ in range(4):
        assert island.hears(["deye", "stick-2"]) == set()


@pytest.fixture
def setup(monkeypatch):
    entry = MagicMock(data={"inverters": [{"inverter_id": i} for i in ALL]})
    store = MagicMock(get_cloud_inverters=AsyncMock(return_value=None))
    store.set_cloud_inverters = AsyncMock()
    remove = AsyncMock()
    monkeypatch.setattr(cloud_inverters, "apply_remove_inverter", remove)

    async def note(listed, now_s=1000.0):
        await async_note_answer("hass", entry, store, STICKS, {"inverterIds": listed}, now_s)

    return note, store, remove


async def test_what_is_known_is_saved_before_a_stick_goes(setup):
    note, store, remove = setup
    await note(ALL)
    store.get_cloud_inverters.return_value = known = store.set_cloud_inverters.await_args.args[0]
    await note(ALL)
    store.set_cloud_inverters.assert_awaited_once()  # nothing new, nothing written
    store.get_cloud_inverters.return_value = known | {"missing": {"stick": 1000.0}}
    store.set_cloud_inverters.side_effect = OSError("no space left on device")
    with pytest.raises(OSError):
        await note(["deye", "stick-2"], 1300.0)
    remove.assert_not_awaited()
    store.set_cloud_inverters.side_effect = None
    await note(["deye", "stick-2"], 1600.0)
    assert remove.await_args.args[2:] == ("stick",)
