"""Rules and events on an Anern EVO, held to the monorepo's contract.

`anern_rule_commands.json` has the rules and `anern_rule_vectors.json` the
traffic. The phone, the ED board and the API replay the same files (svitgrid
D-3743). `comparison` in the first one says what must be equal.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.svitgrid.executors.edge_box import EDGE_SIGNED_COMMANDS
from custom_components.svitgrid.executors.pi30_rule_executor import Pi30RuleExecutor
from custom_components.svitgrid.executors.pi30_stick_executor import WAITS_S
from custom_components.svitgrid.eybond_at import pi30_rules
from custom_components.svitgrid.eybond_at.pi30_line import CollectorFraming
from custom_components.svitgrid.eybond_at.pi30_settings import REFUSAL_CODES
from custom_components.svitgrid.eybond_at.session import (
    Pi30Garbled,
    Pi30Refused,
    Pi30Unanswered,
)
from custom_components.svitgrid.pi30_holds import Pi30HoldStore

from .eybond_bench import VirtualLoop

FIXTURES = Path(__file__).parent / "fixtures"
CONTRACT = json.loads((FIXTURES / "anern_rule_commands.json").read_text())
VECTORS = json.loads((FIXTURES / "anern_rule_vectors.json").read_text())["vectors"]
FAMILIES = CONTRACT["families"]
INVERTER = "inv-anern"


def is_setter(line: str) -> bool:
    return not line.startswith("Q")


def cut(lines, send=lambda line: line) -> list[list]:
    parts: list[list] = [[]]
    for line in lines:
        if is_setter(send(line)):
            parts.append([])
        parts[-1].append(line)
    return parts


class ScriptedSession:
    """Answers from a vector's `lines`, by the rules of `comparison`."""

    framing = CollectorFraming.BINARY
    answer_timeout_ms = 1000
    late_s = 0.0
    connected = True

    def __init__(self, lines) -> None:
        self._script = cut(lines, lambda line: line["send"])
        self._asked: dict[str, int] = {}
        self._good: dict[str, str] = {}
        self._part = 0
        self.sent: list[str] = []

    def _next(self, command: str) -> dict | None:
        if is_setter(command):
            self._part += 1
            self._asked.clear()
            line = self._script[self._part][0] if self._part < len(self._script) else {}
            assert line.get("send") == command, f"sent {command}, the vector has {line}"
            return line
        nth = self._asked.get(command, 0)
        self._asked[command] = nth + 1
        lines = [line for line in self._script[self._part] if line["send"] == command]
        if nth < len(lines):
            return lines[nth]
        return {"reply": self._good[command]} if command in self._good else None

    async def pi30_command(self, command, timeout_s=None, *, turn_s=None, after_late=False):
        self.sent.append(command)
        line = self._next(command)
        if line is None or line.get("fault") == "lost":
            raise Pi30Unanswered(command)
        if line.get("fault") == "garbled":
            raise Pi30Garbled(command)
        if not is_setter(command):
            self._good[command] = line["reply"]
        if line["reply"] == "NAK":
            raise Pi30Refused(command)
        return line["reply"]


class ScriptedHub:
    def __init__(self, session) -> None:
        self.session = session

    def session_for_pn(self, _pn):
        return self.session

    def away_for(self, _pn):
        return None


class InlineHass:
    """Virtual time does not wait for a thread."""

    async def async_add_executor_job(self, job, *args):
        return job(*args)


def store_at(path) -> Pi30HoldStore:
    return Pi30HoldStore(str(path), InlineHass())


def family_of(vector) -> str:
    command = vector["command"]
    if command and command["name"] != "set_inverter_setting":
        return next(f for f, x in FAMILIES.items() if command["name"] in (x["set"], x["restore"]))
    held = vector["host"]["saved"]["values"]
    return next(f for f, x in FAMILIES.items() if set(held) <= set(x["keys"]))


def replay(vector, path):
    """What the add-on sent, its result in the contract's parts, and its record."""
    host, command, family = vector["host"], vector["command"], family_of(vector)
    session = ScriptedSession(vector["lines"])

    async def main():
        holds = store_at(path)
        saved = host["saved"] and pi30_rules.Hold.of_json(host["saved"])
        await holds.save(INVERTER, family, saved, tuple(host["endedCmdIds"]))
        executor = Pi30RuleExecutor(
            hub=ScriptedHub(session if host["link"] == "up" else None),
            pn="PN",
            model_id=vector["modelId"],
            inverter_id=INVERTER,
            holds=store_at(path),  # as after a restart
            now_ms=lambda: host["nowMs"],
        )
        if tries := host.get("tries"):
            now = loop.time()
            executor.tries[family] = pi30_rules.Tries(
                saved.cmd_id,
                now - tries["sinceFirstMs"] / 1000,
                now - tries["sinceLastMs"] / 1000,
            )
        if command is None:
            result = await executor.check_deadline(family)
        elif command["name"] == "set_inverter_setting":
            result = await executor.dispatch(command["name"], command["payload"])
        else:
            result = await executor.run_rule(command["id"], command["name"], command["payload"])
        hold, ended = await store_at(path).state(INVERTER, family)
        return result, hold and hold.to_json(), list(ended)

    loop = VirtualLoop()
    try:
        result, saved, ended = loop.run_until_complete(main())
        assert loop.time() < 100 + 4 * WAITS_S
    finally:
        loop.close()
    return session.sent, result, saved, ended


def comparable(saved):
    """`written` is a set."""
    if saved is None:
        return None
    rows = {k: {**row, "written": sorted(row["written"])} for k, row in saved["values"].items()}
    return {**saved, "values": rows}


def differences(vector, sent, result, saved, ended) -> list[str]:
    out = []
    want_lines = [line["send"] for line in vector["lines"]]
    setters = [s for s in sent if is_setter(s)]
    if setters != [s for s in want_lines if is_setter(s)]:
        out.append(f"setters {setters}")
    parts, sent_parts = cut(vector["lines"], lambda line: line["send"]), cut(sent)
    for part, asked in list(zip(parts, sent_parts, strict=False))[: len(parts) - 1]:
        for query in {line["send"] for line in part}:
            lines = [line for line in part if line["send"] == query]
            replied = [n for n, line in enumerate(lines, 1) if "reply" in line]
            if any("fault" in line for line in lines) and asked.count(query) < max(
                replied, default=0
            ):
                out.append(f"asked {query} too few times")
    for here, following in zip(sent, [*sent, None][1:], strict=True):
        if is_setter(here) and following not in ("QPIRI", "QMCHGCR") and (result or {}).get("ok"):
            out.append(f"no read-back after {here}")

    want = vector["result"]
    if (want is None) != (result is None):
        out.append(f"result {result}")
    elif want is not None:
        if result["ok"] != want["ok"]:
            out.append(f"ok {result['ok']}")
        if result.get("error") not in (want.get("error"), *want.get("errorAlso", ())):
            out.append(f"error {result.get('error')}")
        for part in ("skipped", "dropped", "windowCmdId", "left"):
            if result.get(part) != want.get(part):
                out.append(f"{part} {result.get(part)}")
        for part in ("key", "held"):
            if part in want and result.get(part) != want[part]:
                out.append(f"{part} {result.get(part)}")
        for part in ("settings", "prev"):
            for key, value in want.get(part, {}).items():
                if (result.get(part) or {}).get(key) != value:
                    out.append(f"{part} {result.get(part)}")
    if comparable(saved) != comparable(vector["after"]["saved"]):
        out.append(f"saved {saved}")
    if ended != vector["after"]["endedCmdIds"]:
        out.append(f"ended {ended}")
    return out


def test_the_whole_contract_is_here():
    assert len(VECTORS) == 396


@pytest.mark.parametrize("vector", VECTORS, ids=lambda v: v["name"])
def test_replays_the_vector(vector, tmp_path):
    assert differences(vector, *replay(vector, tmp_path / "holds.db")) == []


# ── the comparison itself ─────────────────────────────────────────────────
def named(name):
    return next(v for v in VECTORS if v["name"] == name)


def test_the_comparison_sees_a_wrong_record_and_a_wrong_result(tmp_path):
    vector = named("max_charge_current_set_48")
    sent, result, saved, ended = replay(vector, tmp_path / "holds.db")
    assert differences(vector, sent, result, None, ended) == ["saved None"]
    assert differences(vector, sent, result, saved, ["cmd-1"]) == ["ended ['cmd-1']"]
    assert differences(vector, [*sent, "MCHGC080", "QPIRI"], result, saved, ended)
    assert differences(vector, sent[:-1], result, saved, ended) == ["no read-back after MCHGC080"]
    assert differences(vector, sent, result | {"prev": {"maxChargeCurrent": 80}}, saved, ended)


# ── the constants that the add-on keeps itself ────────────────────────────
def test_the_cloud_queue_takes_exactly_the_signed_commands():
    signed = {c for commands in CONTRACT["signed"]["actions"].values() for c in commands}
    in_modes = {c for commands in CONTRACT["signed"]["modes"].values() for c in commands}
    assert signed == pi30_rules.RULE_COMMANDS
    assert in_modes <= signed <= EDGE_SIGNED_COMMANDS


def test_the_families_are_those_of_the_contract():
    assert {f.name: list(f.keys) for f in pi30_rules.FAMILIES} == {
        name: family["keys"] for name, family in FAMILIES.items()
    }
    for family in pi30_rules.FAMILIES:
        want = FAMILIES[family.name]
        assert (family.set_command, family.restore_command) == (want["set"], want["restore"])
        for name in (family.set_command, family.restore_command):
            assert CONTRACT["commands"][name].get("setting") == family.setting
    assert CONTRACT["profiles"] == pi30_rules.PROFILES


def test_the_intervals_are_those_of_the_contract():
    tries = CONTRACT["tries"]
    assert tries["minIntervalMs"] == pi30_rules.TRY_GAP_S * 1000
    assert tries["laterAfterMs"] == pi30_rules.LATER_AFTER_S * 1000
    assert tries["laterIntervalMs"] == pi30_rules.LATER_GAP_S * 1000


def test_every_code_is_known_to_the_contract():
    assert set(CONTRACT["refusalCodes"]) == REFUSAL_CODES
    for vector in VECTORS:
        error = (vector["result"] or {}).get("error")
        assert error in (None, *CONTRACT["refusalCodes"], *CONTRACT["otherCodes"])


def test_no_rule_writes_solar_first_only_or_full():
    sends = {line["send"] for v in VECTORS for line in v["lines"]}
    assert "PCP02" in sends
    assert not sends & {"PCP00", "PBDV00.0"}
