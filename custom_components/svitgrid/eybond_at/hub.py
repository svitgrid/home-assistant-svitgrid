"""One listener, many collectors, routed by what each one says it is.

── Why a hub and not one link per inverter ───────────────────────────────
A household can have three Anenji. One `EybondAtLink` per inverter does not
work, and fails in two ways at once:

* **Port collision.** Every link defaults to TCP 8899, so the second and third
  raise `OSError: address already in use`. Verified, not assumed.
* **Announce collision.** Each link broadcasts `set>server=<ip>:<its port>` to
  the whole LAN, so all three collectors hear all three announces and each
  dials whichever it heard last. They would flap between servers indefinitely.

Giving each inverter its own port and a unicast announce would need every
collector's IP up front, and would break on a DHCP change.

So: **one listener, one announcer, N sessions.** The protocol's "one
transaction at a time" rule is per collector, not per network — three
collectors are three independent serialized lines, and `CollectorSession`
owns one each.

── How we decide which inverter a connection is ──────────────────────────
The collector says so. Every connection is identified before it is used:

    AT+DTUPN?    -> collector part number, e.g. I20000282044487591
    register 186 -> inverter serial, e.g. 99432604107106

An inverter's `harvest_config` records the serial it belongs to, and the hub
routes on that. A connection whose serial matches no configured inverter is
closed once it identifies, and gets no heartbeat: it is someone else's, or one
the user has not paired yet. Only while a pairing form searches
(`open_for_pairing`), or when no serial is configured at all (discovery, and
older entries), is it kept, so the user can pick it.

A second connection that claims the serial of a collector we already serve
does not replace it while the first one still answers, unless it comes from
the same address: that is the collector redialling before its old socket died
(svitgrid D-2914).

**Never route by connection order or by IP.** Order is whatever the collectors
happen to do after a power cut, and a DHCP lease can move.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass

from .at_codec import PREFIX
from .identity import identify
from .line_gate import LineGate
from .session import CollectorSession, TransactionFailed

_LOGGER = logging.getLogger(__name__)

DEFAULT_LISTEN_PORT = 8899
ANNOUNCE_UDP_PORT = 58899
DEFAULT_ANNOUNCE_TARGET = "255.255.255.255"
RECALLS_BEFORE_BROADCAST = 10
RECOVERY_BROADCAST_INTERVAL_S = 60.0
# How long a pairing form's search keeps collectors that are not paired yet.
PAIRING_WINDOW_S = 300.0
# How long it calls them even with every paired collector here. Each call
# makes the paired ones redial too, so only for about one discovery settle.
PAIRING_CALL_S = 15.0


def default_local_ip() -> str:
    """Best-effort local address, re-read on every announce so DHCP self-heals."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 53))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def is_dialable_peer(address: str, *, advertised_ip: str | None) -> bool:
    """Can we send a unicast announce back to the address a collector came from?

    On a NAT'd container the answer is no, and silently so. Docker Desktop
    rewrites the source of every inbound connection to its gateway, so all 11
    of the bench unit's connections on 2026-08-21 appeared to come from
    192.168.65.1. Storing that as the collector's "known address" meant a
    re-announce for a missing collector was unicast into the NAT -- and worse,
    having "seen" a collector switched the subnet sweep off, so nothing else
    would look for it either.

    With no `advertised_ip` there is no NAT to reason about (host networking),
    and the peer address is real.
    """
    if not advertised_ip:
        return True
    return address.rsplit(".", 1)[0] == advertised_ip.rsplit(".", 1)[0]


@dataclass
class HubConfig:
    listen_host: str = "0.0.0.0"
    listen_port: int = DEFAULT_LISTEN_PORT
    announce_target: str = DEFAULT_ANNOUNCE_TARGET
    announce_port: int = ANNOUNCE_UDP_PORT
    announce_interval_s: float = 3.0
    # Overrides the auto-detected local address in the announce. REQUIRED when
    # Home Assistant runs in a bridge-mode container: `default_local_ip` then
    # returns the CONTAINER's address, which the collector cannot reach, and
    # the only symptom is that nothing ever connects.
    advertised_ip: str | None = None
    upstream_host: str | None = None
    upstream_port: int | None = None
    upstream_backoff_initial_s: float = 5.0
    upstream_backoff_max_s: float = 60.0
    tick_interval_s: float = 0.25
    slave_id: int = 1
    txn_timeout_ms: int = 3000
    # The least time between two requests to one collector.
    request_pause_s: float = 0.1
    # How long a collector that identifies holds the announce, counted from
    # its connection and from each answer.
    identify_hold_s: float = 15.0
    # The longest gap between announces to collectors that were here before.
    announce_backoff_max_s: float = 60.0
    # A collector that was here this recently is called at twice the interval
    # at most, and this recently at five times. Most come back within minutes.
    recent_loss_s: float = 120.0
    aged_loss_s: float = 600.0
    # How many collectors we expect. A LAN with more than this is a
    # misconfiguration worth reporting rather than silently serving.
    max_sessions: int = 8
    # How many we are configured to serve. Once that many are connected the
    # announce goes QUIET -- see `_send_announce` for why that is not optional.
    # 0 means "unknown", which keeps broadcasting; discovery uses that.
    expected_collectors: int = 0
    # The serials we are configured to serve. The announce gate counts these,
    # not raw sessions: a second, UNPAIRED collector on the LAN dialling in
    # first would otherwise silence the announce for the paired one for ever,
    # because the heartbeat keeps the unpaired session alive and the slot never
    # frees. Empty means "unknown" -- discovery, and older entries that carry
    # no serial -- and then the raw count applies as before.
    expected_serials: tuple[str, ...] = ()
    # With some of our collectors here and others missing, how long the
    # announce keeps its normal interval, and how often it goes out after
    # that. See `_slow_for_missing`. The phone uses the same values.
    partial_fast_for_s: float = 30.0
    partial_announce_interval_s: float = 60.0


class EybondAtHub:
    def __init__(
        self,
        config: HubConfig,
        *,
        ip_provider: Callable[[], str] = default_local_ip,
        clock: Callable[[], float] = time.monotonic,
        on_diag: Callable[[str], None] | None = None,
    ) -> None:
        self._config = config
        self._ip_provider = ip_provider
        self._clock = clock
        self._on_diag = on_diag
        self._server: asyncio.AbstractServer | None = None
        self._udp: asyncio.DatagramTransport | None = None
        self._sessions: dict[str, CollectorSession] = {}
        self._last_address_by_serial: dict[str, str] = {}
        self._recall_attempts: dict[str, int] = {}
        self._next_recovery_search = float("-inf")
        # Fired whenever a session is identified or lost. A harvest loop with
        # nothing to read waits on this instead of polling, so the FIRST
        # reading lands as soon as the collector is identified rather than a
        # poll cadence later.
        self._changed = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._actual_port: int | None = None
        self._lines: dict[str, LineGate] = {}
        # Connections waiting to be identified, by address, oldest first.
        self._to_identify: dict[str, list[CollectorSession]] = {}
        self._identifying: dict[str, CollectorSession] = {}
        self._identify_tasks: dict[CollectorSession, asyncio.Task] = {}
        self._accepted_order: dict[CollectorSession, int] = {}
        self._accepted_at: dict[CollectorSession, float] = {}
        self._accepts = 0
        self._heartbeats: set[asyncio.Task] = set()
        # Serials that were here on this run. Only these are backed off for.
        self._seen_serials: set[str] = set()
        self._seen_at: dict[str, float] = {}
        self._hold_since: float | None = None
        self._backoff_passes = 0
        self._next_announce = float("-inf")
        self._way = 0
        self._partial_since: float | None = None
        self._last_partial_announce: float | None = None
        self._none_here_since: float | None = None
        self._next_sparing = float("-inf")
        self._pairing_until = float("-inf")
        self._pairing_calls_until = float("-inf")
        # Serials already let go of, so a neighbour's collector that redials
        # all day logs once.
        self._let_go: set[str] = set()

    # ── properties ────────────────────────────────────────────────────────
    @property
    def listen_port(self) -> int | None:
        return self._actual_port

    @property
    def sessions(self) -> list[CollectorSession]:
        return list(self._sessions.values())

    @property
    def collector_count(self) -> int:
        return len(self._sessions)

    @property
    def upstream_target(self) -> tuple[str, int] | None:
        if self._config.upstream_host and self._config.upstream_port:
            return self._config.upstream_host, self._config.upstream_port
        return None

    def session_for(self, serial: str | None) -> CollectorSession | None:
        """The session belonging to this inverter serial, if it is connected."""
        if not serial:
            return None
        for session in self._sessions.values():
            if session.serial == serial:
                return session
        return None

    async def wait_for_change(self, limit_s: float) -> bool:
        """Block until a session is identified or lost, or `timeout` elapses.

        Returns True when something changed. Lets a caller react to a
        collector arriving instead of discovering it on the next poll tick --
        the difference between a first reading in seconds and one a full
        cadence later.
        """
        self._changed.clear()
        try:
            await asyncio.wait_for(self._changed.wait(), limit_s)
            return True
        except TimeoutError:
            return False

    def _signal_change(self) -> None:
        self._changed.set()

    @property
    def pairing(self) -> bool:
        """True while a pairing form searches, see `open_for_pairing`."""
        return self._clock() < self._pairing_until

    def open_for_pairing(self, seconds: float = PAIRING_WINDOW_S) -> None:
        """Keep and announce to collectors that are not paired, for `seconds`.

        A pairing form on a running hub offers what is connected and not yet
        configured. Outside this window such a collector is closed.
        """
        now = self._clock()
        self._pairing_until = max(self._pairing_until, now + seconds)
        self._pairing_calls_until = max(
            self._pairing_calls_until, now + min(seconds, PAIRING_CALL_S)
        )
        self._next_announce = float("-inf")

    def _is_paired(self, serial: str | None) -> bool:
        wanted = self._config.expected_serials
        return not wanted or serial in wanted

    def unclaimed(self) -> list[CollectorSession]:
        """Identified sessions that no configured inverter has claimed.

        These are what a pairing flow offers the user to choose from.
        """
        return [s for s in self._sessions.values() if s.identity is not None]

    def _diag(self, reason: str) -> None:
        _LOGGER.debug("eybond_at hub: %s", reason)
        if self._on_diag:
            self._on_diag(reason)

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def start(self) -> None:
        self._server = await self._listen()
        self._actual_port = self._server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, family=socket.AF_INET, allow_broadcast=True
        )
        self._udp = transport
        self._tasks.append(asyncio.create_task(self._announce_loop()))
        self._tasks.append(asyncio.create_task(self._tick_loop()))
        _LOGGER.info("EyBond hub listening on port %s", self._actual_port)

    async def _listen(self) -> asyncio.AbstractServer:
        """Listen on the advertised address where we can, else on every address.

        Collectors are told to dial `advertised_ip`, so nothing else needs the
        listener. In a bridge-mode container that address is the host's and
        cannot be bound; the published port reaches the container's own, so
        the listener falls back to every address. A `listen_host` the user
        typed wins.
        """
        host, advertised = self._config.listen_host, self._config.advertised_ip
        if host == "0.0.0.0" and advertised:
            try:
                return await asyncio.start_server(
                    self._on_connection, advertised, self._config.listen_port
                )
            except OSError as err:
                _LOGGER.info(
                    "cannot listen on the advertised address %s (%s); listening on every address",
                    advertised,
                    err,
                )
        return await asyncio.start_server(self._on_connection, host, self._config.listen_port)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        for task in (*self._heartbeats, *self._identify_tasks.values()):
            task.cancel()
        self._to_identify.clear()
        for session in list(self._sessions.values()):
            await session.close("hub stopped")
        self._sessions.clear()
        if self._udp:
            self._udp.close()
            self._udp = None
        if self._server:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    # ── announce ──────────────────────────────────────────────────────────
    async def _announce_loop(self) -> None:
        while True:
            self._send_announce()
            await asyncio.sleep(self._config.announce_interval_s)

    def _send_announce(self) -> None:
        """Announce only while a collector we expect is missing.

        ── Why this is not "announce continuously" ───────────────────────
        MEASURED 2026-08-20 on real hardware: a collector that receives
        `set>server=` while already connected **redials**. Announcing every
        3 s produced **18 reconnects in 45 seconds**; announcing only while
        disconnected produced **one**, held for the whole window.

        An earlier version of this docstring asserted the opposite -- that a
        connected collector "re-reads the same address and stays put" -- which
        was an assumption, and wrong.

        ── Why it is not "stop after the first" either ───────────────────
        With three on the LAN, going quiet after one connects leaves the other
        two unable to find us. So:

        * fewer connected than expected, and someone has never been seen ->
          BROADCAST, because an unknown collector has no address to unicast to;
        * fewer connected than expected, but every address is known ->
          UNICAST to just the missing ones. After repeated unanswered calls,
          use a rate-limited broadcast to find a collector whose IP changed;
        * all expected connected -> silence.
        """
        if self._udp is None or self._actual_port is None:
            return

        expected = self._config.expected_collectors
        connected = {s.address for s in self._sessions.values()}
        wanted = self._config.expected_serials
        if wanted:
            # A session counts only once it has identified itself AS one of
            # ours. Mid-identification it may yet turn out to be someone else's.
            here = sum(1 for s in self._sessions.values() if s.serial in wanted)
        else:
            here = len(self._sessions)
        pairing = self._clock() < self._pairing_calls_until
        if expected and here >= expected and not pairing:
            self._partial_since = None
            self._last_partial_announce = None
            return  # everyone is here; announcing would only cause redials
        if self._hold_for_identification():
            return
        now = self._clock()
        slow = bool(wanted) and not pairing and self._slow_for_missing(here, now)
        if slow and now < self._next_sparing:
            return
        if now < self._next_announce:
            return

        our_ip = self._config.advertised_ip or self._ip_provider()
        command = f"set>server={our_ip}:{self._actual_port};".encode()

        # Only addresses we can actually dial. On a NAT'd container every
        # peer looks like the Docker gateway, and unicasting there reaches
        # nothing -- see is_dialable_peer.
        dialable = {
            a
            for a in self._last_address_by_serial.values()
            if is_dialable_peer(a, advertised_ip=self._config.advertised_ip)
        }
        missing_known = dialable - connected
        # Broadcast (or sweep the configured list) while someone we have never
        # met is still missing. Counting UNDIALABLE addresses here is what
        # switched the sweep off after one NAT'd connection, leaving a
        # collector that forgot us with nothing to find.
        broadcast_needed = pairing or not expected or len(dialable) < expected
        targets = list(missing_known)
        configured_targets = [
            a.strip() for a in self._config.announce_target.split(",") if a.strip()
        ]
        recalling = {
            serial: address
            for serial, address in self._last_address_by_serial.items()
            if (not wanted or serial in wanted)
            and address in missing_known
            and self.session_for(serial) is None
        }
        recovery_search = False
        if broadcast_needed:
            # announce_target may name SEVERAL addresses. Where broadcast
            # cannot reach the LAN, onboarding scans for candidates and we
            # unicast to all of them rather than making the user identify
            # which one is the collector.
            targets.extend(a for a in configured_targets if a not in targets)
        elif now >= self._next_recovery_search and any(
            self._recall_attempts.get(serial, 0) >= RECALLS_BEFORE_BROADCAST for serial in recalling
        ):
            recovery_targets = [a for a in configured_targets if a.endswith(".255")]
            if not recovery_targets:
                # Docker cannot broadcast to the LAN. Retry its configured
                # unicast sweep without disturbing collectors connected to us.
                recovery_targets = [
                    a for a in configured_targets if a not in connected and a not in missing_known
                ]
            if recovery_targets:
                targets = recovery_targets
                recovery_search = True

        if slow:
            # Between the slow announces, only hosts that no connected
            # collector of ours sits on: a broadcast reaches the healthy one.
            ways = self._sparing(targets)
            if not ways:
                return
            self._next_sparing = now + 5 * self._config.announce_interval_s
        else:
            ways = None
        self._back_off(now)
        if ways is None:
            ways = self._one_way(targets)

        for target in ways:
            try:
                self._udp.sendto(command, (target, self._config.announce_port))
            except OSError as err:
                # Never suppressed. A collector that cannot hear us looks
                # exactly like a collector that is switched off, and the
                # difference is only visible here.
                _LOGGER.warning(
                    "announce to %s:%s failed: %s",
                    target,
                    self._config.announce_port,
                    err,
                )
            else:
                if recovery_search:
                    self._next_recovery_search = now + RECOVERY_BROADCAST_INTERVAL_S
                for serial, address in recalling.items():
                    if target == address:
                        self._recall_attempts[serial] = min(
                            RECALLS_BEFORE_BROADCAST, self._recall_attempts.get(serial, 0) + 1
                        )

    def _slow_for_missing(self, here: int, now: float) -> bool:
        """True while this pass should stay quiet: some of ours are here, others
        are missing, and the slow interval has not passed.

        Every announce makes every collector that hears it redial, the
        connected ones too. With one of two paired sticks missing since the
        start, the hub broadcast every 3 s for good, and the healthy stick
        reconnected 100 times in 300 s (svitgrid D-4229, simulated). The back
        off in `_back_off` does not help there: it waits only for collectors
        that were here on this run. So after `partial_fast_for_s` at the
        normal interval, the announce goes out once per
        `partial_announce_interval_s`.

        A moment with none of ours here, such as the healthy stick redialling
        on a slow announce, does not reset this. Only none here for longer
        than `identify_hold_s` does, or all of ours here. The same rule as the
        phone's `_slowForMissing` in svitgrid's `eybond_at/hub.dart`.
        """
        if here == 0:
            if self._none_here_since is None:
                self._none_here_since = now
            if now - self._none_here_since >= self._config.identify_hold_s:
                self._partial_since = None
                self._last_partial_announce = None
        else:
            self._none_here_since = None
            if self._partial_since is None:
                self._partial_since = now
        since = self._partial_since
        if since is None or now - since < self._config.partial_fast_for_s:
            return False
        last = self._last_partial_announce
        if last is not None and now - last < self._config.partial_announce_interval_s:
            return True
        self._last_partial_announce = now
        return False

    def _sparing(self, targets: list[str]) -> list[str]:
        """The hosts among `targets` that reach no connected collector.

        No broadcast, and no address a session came from. Behind NAT every
        session seems to come from the gateway, so a host in the list can be
        a connected collector we cannot recognise: then nothing goes out
        between the slow announces.
        """
        connected = {s.address for s in self._sessions.values()}
        if any(
            not is_dialable_peer(a, advertised_ip=self._config.advertised_ip) for a in connected
        ):
            return []
        return [t for t in targets if not t.endswith(".255") and t not in connected]

    def _came_or_went(self, serial: str) -> None:
        """The next announce waits for nothing: the gap had grown for another."""
        self._seen_at[serial] = self._clock()
        self._recall_attempts.pop(serial, None)
        self._backoff_passes = 0
        self._next_announce = float("-inf")

    def _one_way(self, targets: list[str]) -> list[str]:
        """One way to reach every collector; passes take turns over them.

        Each host on its own, or one broadcast. A collector redials on every
        copy it hears, and one pass over every way reaches it more than once.
        """
        hosts = [t for t in targets if not t.endswith(".255")]
        ways = ([hosts] if hosts else []) + [[t] for t in targets if t.endswith(".255")]
        if not ways:
            return []
        self._way += 1
        return ways[(self._way - 1) % len(ways)]

    def _hold_for_identification(self) -> bool:
        """Stay quiet while a connected collector identifies.

        An announce makes it redial, which cuts the identification and starts
        it again: a collector slower than the announce interval never finished.
        Bounded, so one that never identifies cannot silence the announce.
        """
        now, hold = self._clock(), self._config.identify_hold_s
        progress = [
            self._progress(s) for s in self._sessions.values() if s.identity is None and s.connected
        ]
        if not progress or now - max(progress) >= hold:
            self._hold_since = None
            return False
        if self._hold_since is None:
            self._hold_since = now
        answered = [
            s.last_answer_ms / 1000
            for s in self._sessions.values()
            if s.identity is None and s.last_answer_ms is not None
        ]
        if now - max([self._hold_since, *answered]) < hold:
            return True
        self._hold_since = None
        return False

    def _progress(self, session: CollectorSession) -> float:
        if session.last_answer_ms is not None:
            return session.last_answer_ms / 1000
        return self._accepted_at.get(session, self._clock())

    def _back_off(self, now: float) -> None:
        """After a loss each further announce waits twice as long: 3, 6 ... 60 s.

        Only while every missing collector was here before. One never seen is
        still being found, and pairing looks for nothing else.
        """
        missing = [s for s in self._config.expected_serials if self.session_for(s) is None]
        if not missing or any(s not in self._seen_serials for s in missing):
            self._backoff_passes = 0
            self._next_announce = float("-inf")
            return
        base = self._config.announce_interval_s
        lost_for = min(now - self._seen_at.get(s, float("-inf")) for s in missing)
        longest = self._config.announce_backoff_max_s
        if lost_for < self._config.recent_loss_s:
            longest = min(longest, 2 * base)
        elif lost_for < self._config.aged_loss_s:
            longest = min(longest, 5 * base)
        gap = min(base * 2 ** min(self._backoff_passes, 16), max(base, longest))
        self._backoff_passes += 1
        # Half an interval early, so the loop's jitter cannot skip a pass.
        self._next_announce = now + gap - base / 2

    # ── connections ───────────────────────────────────────────────────────
    async def _on_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        address = peer[0] if peer else "unknown"
        key = f"{address}:{peer[1]}" if peer else str(id(writer))

        if len(self._sessions) >= self._config.max_sessions:
            _LOGGER.warning(
                "refusing collector %s: already serving %d, max_sessions=%d",
                address,
                len(self._sessions),
                self._config.max_sessions,
            )
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return

        # Deliberately NO dedupe here. We cannot know which collector this is
        # until it has been identified, and two collectors can share a source
        # address -- they do on loopback, and they would behind NAT. Dedupe
        # happens in `_identify`, keyed on the serial the DEVICE reports.

        session = CollectorSession(
            writer=writer,
            address=address,
            slave_id=self._config.slave_id,
            txn_timeout_ms=self._config.txn_timeout_ms,
            clock=self._clock,
            on_diag=self._on_diag,
            line=self._lines.setdefault(address, LineGate(self._config.request_pause_s)),
        )
        self._sessions[key] = session
        self._accepted(session)
        self._diag(f"collector connected from {address}")

        if self._config.upstream_host and self._config.upstream_port:
            session._upstream_task = asyncio.create_task(self._upstream_loop(session))
        self._to_identify.setdefault(address, []).append(session)
        self._identify_next(address)
        try:
            await self._pump(reader, session)
        finally:
            identify_task = self._identify_tasks.pop(session, None)
            if identify_task is not None:
                identify_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await identify_task
            await session.close("collector disconnected")
            # A session that a newer one replaced is gone from the table already.
            if self._sessions.pop(key, None) is not None and session.serial in (
                self._config.expected_serials or ()
            ):
                self._came_or_went(session.serial)
            self._accepted_order.pop(session, None)
            self._accepted_at.pop(session, None)
            if self._identifying.get(address) is session:
                del self._identifying[address]
            self._identify_next(address)
            self._signal_change()

    def _accepted(self, session: CollectorSession) -> None:
        self._accepts += 1
        self._accepted_order[session] = self._accepts
        self._accepted_at[session] = self._clock()

    def _identify_next(self, address: str) -> None:
        """Identify the connections of `address` one at a time, newest first.

        A collector that redialled is on the newest connection, and the older
        one is dead or about to be. One that says nothing at all stops holding
        the others after its grace: its peer may be gone, or be another
        collector behind the same address.
        """
        queue = self._to_identify.get(address)
        if not queue:
            return
        queue[:] = [s for s in queue if s.connected]
        if not queue or self._server is None:
            return
        active = self._identifying.get(address)
        if active is not None and active.connected:
            quiet = self._clock() - self._progress(active)
            left = active.line_grace_ms / 1000 - quiet
            if left > 0:
                asyncio.get_running_loop().call_later(left + 0.01, self._identify_next, address)
                return
        session = queue.pop()
        self._identifying[address] = session
        self._accepted_at[session] = self._clock()

        def done(_task) -> None:
            self._identify_tasks.pop(session, None)
            if self._identifying.get(address) is session:
                del self._identifying[address]
                self._identify_next(address)

        task = asyncio.create_task(self._identify(session))
        self._identify_tasks[session] = task
        task.add_done_callback(done)

    async def _identify(self, session: CollectorSession) -> None:
        """Read the identity block so the hub can route this connection.

        Runs concurrently with the pump, because the pump is what feeds the
        responses this needs.
        """
        try:
            identity = await identify(session)
            session.identity = identity
            _LOGGER.info(
                "collector %s is inverter %s (protocol %d, firmware %s)",
                session.address,
                identity.serial,
                identity.protocol_number,
                identity.firmware or "unknown",
            )
            if not self._is_paired(identity.serial) and not self.pairing:
                await self._let_go_of(session)
                self._signal_change()
                return
            await self._drop_stale_duplicates(session)
            wanted = self._config.expected_serials
            if session.connected and (not wanted or identity.serial in wanted):
                self._last_address_by_serial[identity.serial] = session.address
                self._seen_serials.add(identity.serial)
                self._came_or_went(identity.serial)
            self._signal_change()
        except asyncio.CancelledError:
            raise
        except TransactionFailed as err:
            # A collector that cannot be identified stays connected and simply
            # routes nowhere. Raising here would surface as an unhandled
            # background-task exception and tell the user nothing useful.
            _LOGGER.warning("collector %s did not answer identification: %s", session.address, err)
        except Exception:
            _LOGGER.exception("identify failed for collector %s", session.address)

    async def _let_go_of(self, session: CollectorSession) -> None:
        """Close a collector whose serial is not paired here.

        Serving it would hold a neighbour's inverter off its own app, and its
        heartbeat would keep the connection alive for ever.
        """
        serial = session.serial
        if serial not in self._let_go:
            self._let_go.add(serial)
            _LOGGER.info(
                "collector %s is inverter %s, which is not paired here; closing it",
                session.address,
                serial,
            )
        await session.close("not one of our inverters")

    async def _close_unpaired(self) -> None:
        """Close the collectors a pairing search kept, once it is over."""
        if self.pairing:
            return
        for session in list(self._sessions.values()):
            identified = session.identity is not None and session.connected
            if identified and not self._is_paired(session.serial):
                await self._let_go_of(session)

    async def _still_answers(self, session: CollectorSession) -> bool:
        try:
            await session.at_query("HTBT", timeout_s=self._config.txn_timeout_ms / 1000)
        except (TransactionFailed, ConnectionError):
            return False
        return session.connected

    async def _drop_stale_duplicates(self, session: CollectorSession) -> None:
        """Close any OTHER session reporting the same inverter serial.

        A collector that redials before we noticed the old socket die leaves
        two connections claiming one inverter. Keeping both would let two
        harvest loops poll the same serialized line, and the newer connection
        is the live one.

        Keyed on the serial the DEVICE reports, never on its address alone:
        two collectors can share a source address, and one collector's address
        can change under DHCP. But a claim from ANOTHER address replaces the
        session we serve only once that session stops answering: a serial is
        only what a device says, and a second device saying it must not take
        a working collector over (svitgrid D-2914). Behind NAT every
        connection has the gateway's address, so there this proof is lost.
        """
        for key, other in list(self._sessions.items()):
            if other is session or other.serial != session.serial:
                continue
            if (
                other.connected
                and other.address != session.address
                and await self._still_answers(other)
            ):
                _LOGGER.warning(
                    "a connection from %s claims inverter %s, which %s serves and "
                    "still answers; refusing it",
                    session.address,
                    session.serial,
                    other.address,
                )
                await session.close("another collector serves this inverter")
                return
            if other.address != session.address:
                _LOGGER.info(
                    "inverter %s moved from %s to %s; the old connection stopped answering",
                    session.serial,
                    other.address,
                    session.address,
                )
                await other.close("superseded by a newer connection")
                self._sessions.pop(key, None)
                continue
            # The newest connection is identified first, so the one that just
            # finished can be the older of the two.
            if self._accepted_order.get(other, 0) > self._accepted_order.get(session, 0):
                await session.close("a newer connection serves this inverter")
                return
            _LOGGER.info(
                "inverter %s redialled from %s; dropping the older session",
                session.serial,
                session.address,
            )
            await other.close("superseded by a newer connection")
            self._sessions.pop(key, None)

    async def _pump(self, reader: asyncio.StreamReader, session) -> None:
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    return
                if not await session.feed(data):
                    return
        except (ConnectionError, asyncio.CancelledError):
            return

    # ── upstream, best-effort and isolated per session ────────────────────
    async def _upstream_loop(self, session: CollectorSession) -> None:
        """A dead vendor cloud must NEVER tear down a collector session.

        See `docs/anenji-eybond-at.md`. With three collectors this matters
        more, not less: one unreachable cloud must not take the other two
        inverters down with it.
        """
        backoff = self._config.upstream_backoff_initial_s
        while session.connected:
            try:
                reader, writer = await asyncio.open_connection(
                    self._config.upstream_host, self._config.upstream_port
                )
            except OSError as err:
                self._diag(f"upstream connect failed ({err}); collector unaffected")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self._config.upstream_backoff_max_s)
                continue
            session.attach_upstream(writer)
            backoff = self._config.upstream_backoff_initial_s
            self._diag("upstream connected")
            with contextlib.suppress(ConnectionError, asyncio.CancelledError):
                while True:
                    data = await reader.read(4096)
                    if not data:
                        break
                    if not await session.feed_upstream(data):
                        break
            self._diag("upstream closed; collector unaffected")
            session.attach_upstream(None)
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
            await asyncio.sleep(backoff)

    # ── tick ──────────────────────────────────────────────────────────────
    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self._config.tick_interval_s)
            await self._close_unpaired()
            for session in list(self._sessions.values()):
                await session.tick()
                # A collector that is not paired gets no heartbeat.
                unpaired = session.identity is not None and not self._is_paired(session.serial)
                if unpaired and not self.pairing:
                    continue
                # Keeps an idle session alive; see HEARTBEAT_IDLE_MS.
                # On its own: the tick is what ends a wait, so it cannot wait.
                if not any(t.get_name() == str(id(session)) for t in self._heartbeats):
                    task = asyncio.create_task(session.heartbeat_if_idle(), name=str(id(session)))
                    self._heartbeats.add(task)
                    task.add_done_callback(self._heartbeats.discard)


__all__ = [
    "ANNOUNCE_UDP_PORT",
    "PAIRING_WINDOW_S",
    "DEFAULT_ANNOUNCE_TARGET",
    "DEFAULT_LISTEN_PORT",
    "PREFIX",
    "EybondAtHub",
    "HubConfig",
    "TransactionFailed",
    "default_local_ip",
]
