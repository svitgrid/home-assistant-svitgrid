"""An EVO-4200 whose list of grid charge currents is another unit's (svitgrid D-3743).

An FGI-DU4200 can print the ratings of an EVO-4200. `anern_charge_lists.json`
holds the phone, the ED board and the API to the same answers.
"""

import asyncio
import json
from pathlib import Path

import pytest

from custom_components.svitgrid.api_client import SettingsSyncRejected
from custom_components.svitgrid.executors.pi30_rule_executor import Pi30RuleExecutor
from custom_components.svitgrid.executors.pi30_stick_executor import AnotherUnit, SnapshotFailed
from custom_components.svitgrid.eybond_at.pi30_identity import is_another_by_charge_list
from custom_components.svitgrid.eybond_at.pi30_rules import Hold, Row

from .eybond_bench import run_bench
from .eybond_pi30_stick import PN, QPIRI_4200, AnernStick
from .test_anern_rule_vectors import INVERTER, store_at
from .test_anern_rules import HOUR, NOW, OURS, BrokenDisk, current
from .test_anern_settings import CONFIG, Api, Executor, station, tick

pytestmark = pytest.mark.usefixtures("socket_enabled")

FIXTURE = Path(__file__).parent / "fixtures" / "anern_charge_lists.json"
ROWS = json.loads(FIXTURE.read_text())["rows"]
MODEL = "anern_evo_4200"
ANOTHER = "010 020 030 040 050 060"
OWN = "002 010 020 030"
CHANGED = "pi30_identity_changed"
FAMILY = "max_charge_current"


@pytest.mark.parametrize("row", ROWS, ids=lambda r: r["name"])
def test_a_shared_list(row):
    assert is_another_by_charge_list(MODEL, row["qmuchgcr"]) is row["another"]


@pytest.mark.parametrize("model", ["anern_evo_6200", "anern_evo_3200", "anern_fgi_du4200", None])
def test_no_other_model_is_judged(model):
    assert not is_another_by_charge_list(model, ANOTHER)


def on_a_stick(tmp_path, scenario, reply=ANOTHER, *, model=MODEL, qpiri=QPIRI_4200, store=store_at):
    """`scenario(stick, start)`; `start()` is a start of Home Assistant."""
    stick = AnernStick(qpiri=qpiri)
    stick.replies["QMUCHGCR"] = reply

    async def run(bench):
        await bench.until(lambda: bench.hub.session_for_pn(PN) is not None)
        stick.asked.clear()

        def start():
            return Pi30RuleExecutor(
                hub=bench.hub,
                pn=PN,
                model_id=model,
                inverter_id=INVERTER,
                holds=store(tmp_path / "holds.db"),
                now_ms=lambda: NOW,
            )

        await scenario(stick, start)

    run_bench([stick], run, **OURS)
    return stick


async def refused(executor) -> str:
    with pytest.raises(AnotherUnit) as err:
        await executor.read_snapshot()
    return err.value.charge_list


async def closed(executor) -> bool:
    """Whether the owner and a rule are both refused. True and False only."""
    write = await executor.write("buzzer", 0)
    ok, answer = await executor.dispatch_rule("cmd-2", *current(80))
    assert write["ok"] is ok
    if not ok:
        assert (write["error"], answer) == (CHANGED, {"error": CHANGED})
    return not ok


def test_a_list_without_2_a_closes_the_settings(tmp_path):
    async def scenario(stick, start):
        executor = start()
        assert await refused(executor) == ANOTHER
        assert stick.asked == ["QMN", "QPIRI", "QFLAG", "QMOD", "QMCHGCR", "QMUCHGCR"]
        stick.asked.clear()
        assert await closed(executor)
        assert stick.asked == []

    on_a_stick(tmp_path, scenario)


@pytest.mark.parametrize("reply", [OWN, "NAK", "010 020 03", "010  020"])
def test_an_own_list_or_none_closes_nothing(tmp_path, reply):
    async def scenario(_stick, start):
        executor = start()
        assert (await executor.read_snapshot())["qpiri"] == QPIRI_4200
        assert not await closed(executor)

    on_a_stick(tmp_path, scenario, reply)


def test_a_lost_list_opens_nothing_and_an_own_one_does(tmp_path):
    async def scenario(stick, start):
        executor = start()
        await refused(executor)
        for lost in ("NAK", "010 02x"):
            stick.replies["QMUCHGCR"] = lost
            assert await refused(executor) == ANOTHER
            assert await closed(executor)
        stick.replies["QMUCHGCR"] = OWN
        assert (await executor.read_snapshot())["qmuchgcr"] == OWN
        assert not await closed(executor)
        assert not await closed(start())

    on_a_stick(tmp_path, scenario)


def test_a_restart_keeps_the_refusal(tmp_path):
    async def scenario(stick, start):
        await refused(start())
        stick.asked.clear()
        assert await closed(start())
        assert stick.asked == []
        stick.replies["QMUCHGCR"] = "NAK"
        assert await refused(start()) == ANOTHER

    on_a_stick(tmp_path, scenario)


def test_the_kept_list_says_nothing_about_another_model(tmp_path):
    async def leaves_a_list(_stick, start):
        await refused(start())

    async def is_open(_stick, start):
        assert not await closed(start())

    on_a_stick(tmp_path, leaves_a_list)
    on_a_stick(tmp_path, is_open, model="anern_evo_6200", qpiri=AnernStick().answer("QPIRI"))


def test_a_file_that_cannot_be_used_still_closes_the_settings(tmp_path):
    disk = BrokenDisk(str(tmp_path / "holds.db"))
    disk.fails = lambda _work: True

    async def scenario(_stick, start):
        executor = start()
        await refused(executor)
        assert (await executor.write("buzzer", 0))["error"] == CHANGED

    on_a_stick(tmp_path, scenario, store=lambda _path: disk)


def test_an_event_that_runs_still_gives_the_owners_value_back(tmp_path):
    async def scenario(stick, start):
        executor = start()
        hold = Hold("cmd-1", NOW - HOUR, {"maxChargeCurrent": Row(60, (80,))})
        await store_at(tmp_path / "holds.db").save(INVERTER, FAMILY, hold, ())
        stick.fields[14] = "80"
        await refused(executor)
        assert (await executor.check_deadline(FAMILY))["ok"]
        assert stick.setters == ["MCHGC060"]

    on_a_stick(tmp_path, scenario)


# ── the inverter goes ──────────────────────────────────────────────────────


@pytest.mark.parametrize("held", [False, True], ids=["no event", "an event"])
@pytest.mark.parametrize("leave", ["drop", "move", "forget_refused"])
async def test_the_list_goes_with_its_inverter(tmp_path, leave, held):
    store = store_at(tmp_path / "holds.db")
    for inverter_id in (INVERTER, "neighbour"):
        await store.keep_refused_list(inverter_id, ANOTHER)
    if held:
        hold = Hold("cmd-1", NOW, {"maxChargeCurrent": Row(60, (80,))})
        await store.save(INVERTER, FAMILY, hold, ())
    how = {"move": (INVERTER, "new"), "forget_refused": (lambda i: i == INVERTER,)}
    await getattr(store, leave)(*how.get(leave, (INVERTER,)))
    for at in (store, store_at(tmp_path / "holds.db")):
        lists = [await at.refused_list(i) for i in (INVERTER, "new", "neighbour")]
        assert lists == [None, None, ANOTHER]


async def test_an_inverter_that_goes_makes_no_file(tmp_path):
    await store_at(tmp_path / "holds.db").forget_refused(lambda _i: True)
    assert not (tmp_path / "holds.db").exists()


async def test_a_list_that_the_disk_did_not_let_go_goes_later(tmp_path):
    disk = BrokenDisk(str(tmp_path / "holds.db"))
    await disk.keep_refused_list(INVERTER, ANOTHER)
    disk.fails = lambda _work: True
    await disk.drop(INVERTER)
    assert await disk.refused_list(INVERTER) is None
    disk.fails = lambda _work: False
    await disk.flush()
    assert await store_at(tmp_path / "holds.db").refused_list(INVERTER) is None


def test_a_read_that_was_going_on_does_not_bring_the_list_back(tmp_path):
    async def scenario(stick, start):
        disk = store_at(tmp_path / "holds.db")
        old = start()
        old._holds = disk
        reading = asyncio.ensure_future(refused(old))
        for _ in range(1000):
            if not stick.asked:
                await asyncio.sleep(0.001)
        assert stick.asked and not reading.done()
        await disk.drop(INVERTER)
        assert await reading == ANOTHER
        for at in (disk, store_at(tmp_path / "holds.db")):
            assert await at.refused_list(INVERTER) is None
        # The inverter comes back, and is read by a new setup.
        new = start()
        await refused(new)
        assert await store_at(tmp_path / "holds.db").refused_list(INVERTER) == ANOTHER

    on_a_stick(tmp_path, scenario)


# ── what the cloud is told ─────────────────────────────────────────────────


class Refusing(Api):
    status = 409

    async def sync_pi30_settings(self, **kw):
        self.sent.append(kw)
        if "qpiri" not in kw["body"]:
            raise SettingsSyncRejected(self.status, "model_mismatch")
        return True


def a_4200(executor):
    hass, entry = station(executor, CONFIG | {"model_id": MODEL}, model_id=MODEL)
    entry.data["inverters"][0]["model_id"] = MODEL
    return hass, entry


async def test_the_cloud_gets_the_list_alone_and_once():
    api, cache = Refusing(), {}
    hass, entry = a_4200(Executor(snapshot=AnotherUnit(ANOTHER)))
    old = hass.data["svitgrid"]["e"]["settings_snapshots"]["i"] = {"read_at": "before"}
    for _ in range(2):
        assert await tick(hass, entry, api, cache=cache) is old
    body = {"protocol": "pi30", "qmuchgcr": ANOTHER}
    assert api.sent == [{"api_key": "key", "inverter_id": "i", "model_id": MODEL, "body": body}]


async def test_the_settings_go_up_again_right_after_the_own_list():
    """The answer to the refused list is a 409. It must not hold back the next copy."""
    api, cache, backoff = Refusing(), {}, {}
    hass, entry = a_4200(Executor(snapshot=AnotherUnit(ANOTHER)))
    await tick(hass, entry, api, cache=cache, backoff_until=backoff)
    executor = hass.data["svitgrid"]["e"]["executors_by_inverter"]["i"]
    executor.snapshot = {"protocol": "pi30", "qpiri": QPIRI_4200, "qmuchgcr": OWN}
    await tick(hass, entry, api, cache=cache, backoff_until=backoff)
    assert [("qpiri" in sent["body"]) for sent in api.sent] == [False, True]


async def test_an_api_that_does_not_know_the_list_is_left_alone():
    api, backoff = Refusing(), {}
    api.status = 400
    hass, entry = a_4200(Executor(snapshot=AnotherUnit(ANOTHER)))
    for _ in range(2):
        await tick(hass, entry, api, backoff_until=backoff)
    assert len(api.sent) == 1


async def test_an_island_tells_nobody():
    api = Refusing()
    hass, entry = a_4200(Executor(snapshot=AnotherUnit(ANOTHER)))
    await tick(hass, entry, api, cloud=False)
    assert api.sent == []


async def test_another_failure_sends_no_list():
    api = Refusing()
    hass, entry = a_4200(Executor(snapshot=SnapshotFailed("no stick")))
    await tick(hass, entry, api)
    assert api.sent == []
