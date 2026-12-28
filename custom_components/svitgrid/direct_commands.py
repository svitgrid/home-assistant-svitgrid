"""Runs the commands that come inside MQTT messages, and keeps every command
to one run, whatever way it comes (svitgrid P-159).

A port of the board's `direct_command_board.c`. The rules are in
direct_message.py and command_ledger.py. Who does what:

- mqtt_wake.py owns the connection. It asks `admit` whether this entry takes
  direct commands, and hands each message to `receive`.
- command_poller.py owns the checks and the dispatch. It binds a `Runner` once
  the first poll is answered, because only a poll carries `envelopeEnforce`,
  and gives the commands of each poll to `run_polled`.
- `route` stands in for the API client where a command is acked. An ack goes
  back the way its command came: over MQTT, or over HTTP when MQTT does not
  take it or the server does not confirm it.

One command runs at a time, from both ways, as the poller always did it. A
command that the poller lets run beside its loop does not hold up the next one,
and it stays "running" in the list until its own work ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from .command_ledger import Begin, CommandLedger, Record
from .direct_message import (
    CommandRef,
    DirectTrust,
    MessageRefused,
    describe,
    is_number,
    open_message,
    parse_trust,
)

_LOGGER = logging.getLogger(__name__)

# The server confirms a stored answer. Without that, it goes out over HTTP.
CONFIRM_WAIT_S = 5.0
# When the next tries follow a failed one over HTTP.
HTTP_AGAIN_S = (2.0, 10.0, 60.0, 60.0, 60.0)
HTTP_TIMEOUT_S = 30.0
RESULT_MAX = 4096
# Messages that wait for their turn. A further one goes to the poll.
WAITING_MAX = 16

Publish = Callable[[str, str], bool]


@dataclass(frozen=True)
class Runner:
    """What the poller lends. `run` gives True when it left the command alone,
    neither run nor acked, so that it can come again, and a task when the
    command still runs beside the poller's loop. `refusal` builds the ack of a
    command that did not run, from `result` and `reason`."""

    run: Callable[[dict[str, Any]], Awaitable[bool | asyncio.Task]]
    refusal: Callable[..., dict[str, Any]]


class _AckRoute:
    """The API client, with the acks of recorded commands on their own way."""

    def __init__(self, direct: DirectCommands, api_client: Any) -> None:
        self._direct = direct
        self._api = api_client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._api, name)

    async def ack_command(self, api_key: str, command_id: str, body: dict[str, Any]) -> None:
        if not self._direct.answer(command_id, body):
            await self._api.ack_command(api_key=api_key, command_id=command_id, body=body)

    async def ack_charger_command(self, api_key: str, command_id: str, body: dict[str, Any]) -> int:
        if self._direct.answer(command_id, body):
            return 200  # its HTTP tries are this module's from here
        return await self._api.ack_charger_command(api_key, command_id, body)


class DirectCommands:
    """One setup of one config entry. Used only on the event loop."""

    def __init__(
        self,
        *,
        ledger: CommandLedger,
        api_client: Any,
        api_key: str,
        allowed: Callable[[], Awaitable[bool]],
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ledger = ledger
        self._api = api_client
        self._api_key = api_key
        self._allowed = allowed
        self._now_ms = now_ms
        self._monotonic = monotonic
        self.route = _AckRoute(self, api_client)
        self._runner: Runner | None = None
        self._bound_before = False
        self._stopped = False
        self._trust: DirectTrust | None = None
        self._publish: Publish | None = None
        # Both locks are first come, first served, so commands keep their order.
        self._accepting = asyncio.Lock()
        self._running = asyncio.Lock()
        self._waiting = 0
        self._tasks: set[asyncio.Task] = set()
        self._deliveries: dict[str, asyncio.Task] = {}

    # ── the poller's side ────────────────────────────────────────────

    async def bind(self, runner: Runner) -> None:
        """Before the commands of a poll. The first time, the answers that an
        earlier setup or an earlier Home Assistant still owes go out."""
        self._runner = runner
        if self._bound_before:
            return
        self._bound_before = True
        for record in await self._ledger.interrupt():
            _LOGGER.warning("Command %s was not answered before; answering it now", record.id)
            self._deliver(record.id, 0)

    def unbind(self) -> None:
        self._runner = None

    async def run_polled(self, command: dict[str, Any], received_at: float) -> None:
        """Runs one command of a poll that was answered at `received_at`
        (monotonic). A command of a server that sends no `order` and no
        `attempt` runs as it always did, unless its id ran before."""
        runner = self._runner
        if runner is None:
            return
        ref = describe(command)
        if ref is not None and ref.listed:
            await self._ledger.load()
        if (
            ref is None
            or not ref.listed
            or (not ref.numbered and self._ledger.find(ref.id) is None)
        ):
            async with self._running:
                await runner.run(command)
            return
        begin = await self._ledger.begin(ref, direct=False, now_ms=self._now_ms())
        if begin is Begin.KNOWN:
            record = self._ledger.find(ref.id)
            answered = record is not None and not record.running
            _LOGGER.warning(
                "Command %s came again: not run, answer %s",
                ref.id,
                "goes over HTTP" if answered else "still to come",
            )
            if answered:
                self._deliver(ref.id, 0)
        elif begin is Begin.SUPERSEDED:
            self._answer_superseded(ref)
        else:
            if begin is Begin.RUN_UNSAVED:
                _LOGGER.error("Command %s: start not stored, run from the poll", ref.id)
            await self._execute(command, ref, received_at)

    # ── the connection's side ────────────────────────────────────────

    async def admit(self, direct: Any, device_id: Any) -> DirectTrust | None:
        """The trust of a token answer, or None: then nothing is subscribed."""
        trust = parse_trust(direct, device_id)
        return trust if trust is not None and await self._allowed() else None

    def open(self, trust: DirectTrust, publish: Publish) -> None:
        self._trust = trust
        self._publish = publish
        _LOGGER.info("Direct commands open (%d keys)", len(trust.keys))

    def close(self) -> None:
        self._trust = None
        self._publish = None

    def receive(self, message: bytes) -> None:
        """One message of the commands topic."""
        trust = self._trust
        if trust is None or self._stopped:
            return
        try:
            now_ms = self._now_ms()
            opened = open_message(message, trust, now_ms)
        except MessageRefused as refused:
            self._refused(refused.reason)
            return
        if opened.stored_id is not None:
            self._spawn(self._confirmed(opened.stored_id))
            return
        if self._waiting >= WAITING_MAX:
            self._refused("busy")
            return
        # The time in the broker counts as time that the command waited.
        waited_s = max(0, now_ms - opened.issued_at_ms) / 1000
        self._waiting += 1
        task = self._spawn(self._take(opened.command, self._monotonic() - waited_s))
        task.add_done_callback(self._left)

    def _left(self, _task: asyncio.Task) -> None:
        self._waiting -= 1

    @staticmethod
    def _refused(reason: str) -> None:
        # No answer: the server wakes the poller after 3 s, and the poll
        # delivers the command.
        _LOGGER.warning("Direct command refused: %s", reason)

    async def _confirmed(self, command_id: str) -> None:
        record = self._ledger.find(command_id)
        if record is None or record.running:
            return
        self._cancel_delivery(command_id)
        await self._ledger.settle(command_id, self._now_ms())

    async def _take(self, command: dict[str, Any], received_at: float) -> None:
        ref = describe(command)
        if ref is None:
            return
        async with self._accepting:
            # An island can be set up while the connection is open.
            if not await self._allowed():
                self._refused("not_allowed")
                return
            if self._runner is None:
                self._refused("no_poll_yet")
                return
            begin = await self._ledger.begin(ref, direct=True, now_ms=self._now_ms())
            if begin is Begin.NOT_SAVED:
                self._refused("start_not_stored")
                return
            if begin is Begin.KNOWN:
                self._answer_again(ref.id)
                return
            self._publish_stage(ref.id, "received", {})
        if begin is Begin.SUPERSEDED:
            self._answer_superseded(ref)
            return
        await self._execute(command, ref, received_at)

    # ── the run ──────────────────────────────────────────────────────

    async def _execute(self, command: dict[str, Any], ref: CommandRef, received_at: float) -> None:
        async with self._running:
            runner = self._runner
            if runner is None:
                # The poller stopped while the command waited.
                await self._ledger.not_run(ref.id)
                return
            # A newer switch can have come while this one waited.
            if self._ledger.superseded(ref):
                self._answer_superseded(ref)
                return
            held_ms = int((self._monotonic() - received_at) * 1000)
            expires = command.get("expiresInMs")
            if ref.socket and is_number(expires) and held_ms >= expires:
                # An owner's tap is a request about now (the board's
                # toggle_expiry_check).
                _LOGGER.warning("Command %s expired here after %s ms", ref.id, held_ms)
                self._refuse(ref, result={"heldMs": held_ms}, reason="expired_on_device")
                return
            error: str | None = None
            outcome: bool | asyncio.Task = False
            try:
                outcome = await runner.run(command)
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Command %s failed", ref.id)
                error = str(err) or type(err).__name__
            if outcome is True:
                await self._ledger.not_run(ref.id)
                return
            if isinstance(outcome, asyncio.Task):
                # It may still write. An answer now would say "failed", and the
                # server could send the command again.
                outcome.add_done_callback(partial(self._ended_beside, ref))
                return
            # A charger answers later, and the OCPP host acks it then.
            if ref.charger and error is None:
                return
            self._answer_unanswered(ref, error)

    def _ended_beside(self, ref: CommandRef, work: asyncio.Task) -> None:
        # Cut off with the poller: the next setup answers it as interrupted.
        if not work.cancelled():
            self._answer_unanswered(ref, None)

    def _answer_unanswered(self, ref: CommandRef, error: str | None) -> None:
        """A run that ended with no ack. It may have written before it failed,
        so it must not run again."""
        record = self._ledger.find(ref.id)
        if record is not None and record.running:
            self._refuse(ref, reason=f"executor_error: {error or 'no answer'}")

    def _refuse(self, ref: CommandRef, **fields: Any) -> None:
        runner = self._runner
        if runner is None:
            return
        body = runner.refusal(ref.id, ref.charger, **fields)
        if not self.answer(ref.id, body):
            # No record: the list was full, and the command came from the poll.
            self._spawn(self._post(ref.id, ref.charger, body))

    def _answer_superseded(self, ref: CommandRef) -> None:
        _LOGGER.warning("Command %s: a newer command switched this socket, not run", ref.id)
        self._refuse(ref, reason="superseded")

    # ── answers ──────────────────────────────────────────────────────

    def answer(self, command_id: str, body: dict[str, Any]) -> bool:
        """The finished ack of a command. False when it has no record: then
        the caller sends it, as it always did."""
        record = self._ledger.end(command_id, body, self._now_ms())
        if record is None:
            return False
        self._send_answer(record, over_mqtt=record.direct)
        return True

    def _send_answer(self, record: Record, *, over_mqtt: bool) -> None:
        published = (
            over_mqtt
            and record.answer is not None
            and self._publish_stage(record.id, "done", record.answer)
        )
        self._deliver(record.id, CONFIRM_WAIT_S if published else 0)

    def _answer_again(self, command_id: str) -> None:
        record = self._ledger.find(command_id)
        if record is None:
            return
        _LOGGER.warning("Command %s came again over MQTT: not run", command_id)
        if record.running:
            self._publish_stage(command_id, "received", {})
        else:
            self._complete(record)
            self._send_answer(record, over_mqtt=True)

    def _complete(self, record: Record) -> bool:
        """Gives a command that was cut off its answer. It never says
        "success", and it says that the command may have run."""
        if record.answer is None and self._runner is not None:
            record.answer = self._runner.refusal(
                record.id, record.charger, result={"error": "restarted_before_answer"}
            )
        return record.answer is not None

    def _publish_stage(self, command_id: str, stage: str, body: dict[str, Any]) -> bool:
        trust, publish = self._trust, self._publish
        if trust is None or publish is None:
            return False
        text = json.dumps(
            {"commandId": command_id, "stage": stage, **body},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if len(text.encode("utf-8")) > RESULT_MAX:
            return False
        try:
            return publish(trust.results_topic, text)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The %s answer of %s was not published", stage, command_id)
            return False

    def _deliver(self, command_id: str, after_s: float) -> None:
        """Sends the kept answer over HTTP after `after_s`, unless the server
        confirms it before."""
        self._cancel_delivery(command_id)
        if self._stopped:
            return
        task = self._spawn(self._deliver_http(command_id, after_s))
        self._deliveries[command_id] = task

        def _done(done: asyncio.Task) -> None:
            if self._deliveries.get(command_id) is done:
                del self._deliveries[command_id]

        task.add_done_callback(_done)

    def _cancel_delivery(self, command_id: str) -> None:
        task = self._deliveries.pop(command_id, None)
        if task is not None:
            task.cancel()

    async def _deliver_http(self, command_id: str, after_s: float) -> None:
        for wait_s in (after_s, *HTTP_AGAIN_S):
            await asyncio.sleep(wait_s)
            record = self._ledger.find(command_id)
            if record is None or record.running or not self._complete(record):
                return
            status = await self._post(command_id, record.charger, record.answer or {})
            if status is not None and 200 <= status < 300:
                await self._ledger.settle(command_id, self._now_ms())
                return
            # No answer, a server error, or a login that can come back.
            if status is not None and status < 500 and status not in (401, 408, 429):
                break
        _LOGGER.error("The server did not take the answer of command %s", command_id)
        await self._ledger.settle(command_id, self._now_ms(), taken=False)

    async def _post(self, command_id: str, charger: bool, body: dict[str, Any]) -> int | None:
        """The HTTP status, or None without one. It never raises."""
        try:
            async with asyncio.timeout(HTTP_TIMEOUT_S):
                if charger:
                    return await self._api.ack_charger_command(self._api_key, command_id, body)
                await self._api.ack_command(api_key=self._api_key, command_id=command_id, body=body)
                return 200
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Ack of command %s over HTTP failed: %s", command_id, err)
            return getattr(err, "status", None)

    # ── lifecycle ────────────────────────────────────────────────────

    def _spawn(self, work: Any) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(work, name="svitgrid_direct_command")
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.error("Direct command task failed", exc_info=task.exception())

    async def stop(self) -> None:
        """On unload. What still runs is cut off, and the next setup answers it."""
        self._stopped = True
        self.close()
        self.unbind()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait(tasks, timeout=5)
