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

A PI30 inverter behind the same kind of stick has no serial to give. The
stick's own part number routes it (svitgrid D-3743); see `_try_pi30`.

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
import ipaddress
import logging
import socket
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from .at_codec import PREFIX, AtResponse
from .identity import identify
from .line_gate import LineGate
from .pi30_line import CollectorFraming, printable
from .session import CollectorSession, Pi30Refused, TransactionFailed
from .spi import SpiProtocolError, SpiQuery
from .spi import identify as spi_identity_of

_LOGGER = logging.getLogger(__name__)

DEFAULT_LISTEN_PORT = 8899

# How often an identity command is asked before its refusal counts. `QPIRI`
# only names the model, and the stick is ready without it.
_IDENTITY_TRIES = {"QPI": 3, "QPIRI": 2}

ANNOUNCE_UDP_PORT = 58899
DEFAULT_ANNOUNCE_TARGET = "255.255.255.255"
RECALLS_BEFORE_BROADCAST = 10
RECOVERY_BROADCAST_INTERVAL_S = 60.0
# How long a pairing form's search keeps collectors that are not paired yet.
PAIRING_WINDOW_S = 300.0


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


def subnet_announce_targets(lan_ip: str | None) -> str:
    """Every host address in `lan_ip`'s /24, as the hub's target list.

    This is broadcast, emulated for a container that cannot broadcast. On host
    networking the announce goes to 255.255.255.255 and every collector on the
    LAN hears it; behind Docker's NAT that packet never leaves, so we send the
    same thing to each address instead. The blast radius is identical to the
    broadcast it replaces -- which matters, because that is the thing being
    argued for, not a new behaviour.

    A /24 is assumed. The netmask is not knowable from inside the container,
    and /24 covers essentially every home LAN; a collector outside it simply
    is not found, which is the same outcome as today.
    """
    if not lan_ip:
        return ""
    try:
        parsed = ipaddress.ip_address(lan_ip)
    except ValueError:
        return ""
    if parsed.version != 4:
        return ""
    network = ipaddress.ip_network(f"{lan_ip}/24", strict=False)
    return ",".join(str(host) for host in network.hosts() if str(host) != lan_ip)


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
    # The wait before an inverter that refused an identity command is asked it
    # again. A public Anern driver waits 0.4 s; the phone uses this value.
    refusal_pause_s: float = 0.5
    # How long a collector that identifies holds the announce, counted from
    # its connection and from each answer.
    identify_hold_s: float = 15.0
    # The same for one that may be tried for PI30. A silent stick is asked
    # after the 20 s of the first Modbus read, then has 3 s for the binary
    # heartbeat and 3 s for `QMN`; another one behind its address takes up to
    # 6 s of the line. Called sooner, it redials before it is ever asked.
    pi30_hold_s: float = 33.0
    # In such a hold the hosts that are not connected are called on their own,
    # this long after the last call. A form that looks for a stick has 45 s: one
    # that is silent needs 27 s of them, and may miss two calls before.
    held_call_s: float = 15.0
    held_pairing_call_s: float = 7.5
    # With some of our collectors here and others missing, how long a call that
    # all of them hear, and redial on, keeps its usual pace, and how often it
    # goes out after that. See `_must_spare`. The phone uses the same values.
    partial_fast_for_s: float = 30.0
    partial_announce_interval_s: float = 60.0
    # A pairing flow on a station whose collectors are all here. Each call
    # makes a healthy one redial, so they are few: once a pass, at most
    # `pairing_calls` for one flow.
    pairing_interval_s: float = 6.0
    pairing_calls: int = 3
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
    # The part numbers of the sticks with a PI30 inverter that we serve. With
    # none, and without `probe_pi30`, nothing here ever tries PI30.
    expected_pns: tuple[str, ...] = ()
    # A pairing flow that looks for such a stick, and whether a session is the
    # one it looks for. Every PI30 stick is, when it does not say.
    probe_pi30: bool = False
    fits: Callable[[CollectorSession], bool] | None = None


@dataclass(frozen=True)
class RefusedStick:
    """A collector that dialled in and cannot be paired, for a pairing flow."""

    address: str
    at: float
    # It is a PI30 inverter, and its stick did not say who it is.
    no_pn: bool = False


class _NotPi30(Exception):
    """Why a connection asked for PI30 is closed."""

    no_pn = False


class _NoPn(_NotPi30):
    no_pn = True


class EybondAtHub:
    def __init__(
        self,
        config: HubConfig,
        *,
        ip_provider: Callable[[], str] = default_local_ip,
        clock: Callable[[], float] = time.monotonic,
        on_diag: Callable[[str], None] | None = None,
        late_until_ms: dict[str, int] | None = None,
    ) -> None:
        self._config = config
        # By PN. The owner's, when it has to outlive this hub.
        self._late_until_ms = {} if late_until_ms is None else late_until_ms
        self._ip_provider = ip_provider
        self._clock = clock
        self._on_diag = on_diag
        self._server: asyncio.AbstractServer | None = None
        self._also: dict[str, asyncio.AbstractServer] = {}
        self._udp: asyncio.DatagramTransport | None = None
        self._sessions: dict[str, CollectorSession] = {}
        self._last_address_by_serial: dict[str, str] = {}
        # By PN of a stick that is only waited for: until when it is called.
        self._call_until: dict[str, float] = {}
        self._all_forgotten = False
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
        self._started_at: float | None = None
        self._hold_since: float | None = None
        # The same for each address, where PI30 is known.
        self._address_held_since: dict[str, float] = {}
        self._backoff_passes = 0
        self._next_announce = float("-inf")
        self._way = 0
        self._pi30_pairings = 1 if config.probe_pi30 else 0
        self._pairing_targets: str | None = None
        self._pairing_ip: str | None = None
        self._pairing_fits: Callable[[CollectorSession], bool] | None = None
        self._pairings = 0
        self._pairing_calls_left = 0
        self._next_pairing_call = float("-inf")
        self._refused: deque[RefusedStick] = deque(maxlen=16)
        # Addresses in the log as not ours. Each redials on every announce.
        self._named_strangers: set[str] = set()
        # When the announce was first held since it last went out.
        self._held_from: float | None = None
        self._last_call = float("-inf")
        # Since when some of ours are here and others are not, and since when
        # none is. When a call to all of them last went out.
        self._partial_since: float | None = None
        self._none_since: float | None = None
        self._last_partial = float("-inf")
        self._next_sparing = float("-inf")
        self._pairing_until = float("-inf")
        # Whom we let go of already, so a neighbour's collector that redials all
        # day logs once.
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

    def session_for_pn(self, pn: str | None) -> CollectorSession | None:
        """The connection of the stick `pn`, with a PI30 inverter behind it.

        It is this connection and no later one: when the stick redials, every
        command on it fails, so a write never crosses to another inverter.
        """
        return next((s for s in self.pi30_sessions if pn and s.collector_pn == pn), None)

    def spi_session_for_pn(self, pn: str | None) -> CollectorSession | None:
        """The connection of the stick `pn`, with an Anern SPI behind it."""
        session = self._stick(pn)
        return session if session is not None and session.spi_identity is not None else None

    def _stick(self, pn: str | None) -> CollectorSession | None:
        return next((s for s in self.stick_sessions if pn and s.collector_pn == pn), None)

    def away_for(self, pn: str) -> float | None:
        """Seconds since the stick `pn` was lost, or since the hub started when
        it has not been here yet. None while it is here.
        """
        if self.session_for_pn(pn) is not None:
            return None
        if any(s.collector_pn == pn and s.pi30_ready for s in self._sessions.values()):
            return 0.0  # its connection has just closed
        lost_at = self._seen_at.get(pn, self._started_at)
        return None if lost_at is None else self._clock() - lost_at

    @property
    def pi30_sessions(self) -> list[CollectorSession]:
        """The sticks with a PI30 inverter that are ready, paired or not."""
        return [s for s in self._sessions.values() if s.pi30_ready and s.connected]

    @property
    def stick_sessions(self) -> list[CollectorSession]:
        """The same, and the sticks with an Anern SPI."""
        return [s for s in self._sessions.values() if s.stick_ready and s.connected]

    @property
    def identifying(self) -> bool:
        """Whether a connection is still being asked what it is, or waits to be."""
        return bool(self._identify_tasks) or any(
            s.connected for queue in self._to_identify.values() for s in queue
        )

    @contextlib.contextmanager
    def search(
        self,
        *,
        pi30: bool,
        targets: str | None = None,
        advertised_ip: str | None = None,
        fits: Callable[[CollectorSession], bool] | None = None,
    ) -> Iterator[None]:
        """Look for a collector that is not configured, while a flow waits.

        A station with every collector here is silent, so nothing new would
        ever dial in. With `pi30`, PI30 is tried on every unknown stick too.

        `targets` and `advertised_ip` stand in for the stored ones: a new stick
        is not at the address typed for an old one. One that `fits` ends the
        calls.
        """
        self.open_for_pairing()
        self._pairing_targets, self._pairing_ip = targets, advertised_ip
        self._pairing_fits = fits
        self._pairings += 1
        self._pi30_pairings += pi30
        self._pairing_calls_left = self._config.pairing_calls
        self._next_pairing_call = float("-inf")
        try:
            self._send_announce()
            yield
        finally:
            self._pairings -= 1
            self._pi30_pairings -= pi30
            if not self._pairings:
                self._pairing_targets = self._pairing_ip = self._pairing_fits = None

    def refused_since(self, at: float) -> list[RefusedStick]:
        return [r for r in self._refused if r.at >= at]

    @property
    def advertised_ip(self) -> str | None:
        return self._config.advertised_ip

    @property
    def now(self) -> float:
        return self._clock()

    def _pairing_call_due(self, now: float) -> bool:
        if not (self._pairings and self._config.expected_collectors):
            return False  # with nobody configured the usual announce looks already
        if self._pairing_calls_left <= 0 or now < self._next_pairing_call:
            return False
        return self._still_looked_for()

    def _still_looked_for(self) -> bool:
        """Whether a pairing flow still waits for its collector."""
        if not self._pairings:
            return False
        looked_for = self.stick_sessions if self._pi30_pairings else self.unclaimed()
        # Another call would make the one that was just found redial.
        ours = set(self._wanted) - self._call_until.keys()
        return not any(s.route_id not in ours and self._fits(s) for s in looked_for)

    def _fits(self, session: CollectorSession) -> bool:
        fits = self._pairing_fits or self._config.fits
        return fits is None or fits(session)

    @property
    def _wanted(self) -> tuple[str, ...]:
        """Who is called while it is missing."""
        uncalled = self._uncalled
        pns = (pn for pn in self._config.expected_pns if pn not in uncalled)
        return (*self._config.expected_serials, *pns)

    @property
    def _uncalled(self) -> set[str]:
        now = self._clock()
        return {pn for pn, until in self._call_until.items() if now >= until}

    @property
    def _knows_pi30(self) -> bool:
        """False for a station with Anenji alone: it keeps every old pace."""
        return bool(self._pi30_pairings or self._config.expected_pns)

    def _may_try_pi30(self, session: CollectorSession) -> bool:
        """Whether `session` is asked for PI30 when Modbus gets it nowhere.

        While a pairing flow looks for one, or a configured one is missing. A
        configured one that dials again counts: it lost its power, and the
        connection it left behind still looks alive.
        """
        if not self._knows_pi30:
            return False
        if session.spoke_modbus:
            return False
        if self._pi30_pairings:
            return True
        order = self._accepted_order
        for pn in self._config.expected_pns:
            here = self._stick(pn)
            if here is None or (
                here.address == session.address and order.get(here, 0) < order.get(session, 0)
            ):
                return True
        return False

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

    def limit_calls(self, pn: str, seconds: float) -> None:
        """Call the stick `pn` for `seconds` more, and then only let it in. A
        stick obeys the last call it hears, and may belong to a phone by now."""
        if pn in self._config.expected_pns:
            self._call_until[pn] = self._clock() + seconds

    async def forget_pn(self, pn: str) -> None:
        """No longer look for the stick `pn`, and let it go."""
        config = self._config
        if pn not in config.expected_pns:
            return
        config.expected_pns = tuple(p for p in config.expected_pns if p != pn)
        config.expected_collectors -= 1
        self._all_forgotten = config.expected_collectors <= 0
        self._call_until.pop(pn, None)
        self._last_address_by_serial.pop(pn, None)
        session = self._stick(pn)
        if session is not None:
            await session.close("its inverter is no longer set up here")

    async def keep_only(self, pns: set[str]) -> None:
        """Let everybody go but the sticks `pns`."""
        config = self._config
        config.expected_serials = ()
        config.expected_pns = tuple(p for p in config.expected_pns if p in pns)
        config.expected_collectors = len(config.expected_pns)
        self._all_forgotten = not config.expected_pns
        for session in list(self._sessions.values()):
            # One that is still being identified may be one of them.
            if session.route_id is not None and session.route_id not in pns:
                await session.close("its station was deleted")

    def _signal_change(self) -> None:
        self._changed.set()

    @property
    def pairing(self) -> bool:
        """True while a pairing form may be open, see `open_for_pairing`."""
        return self._clock() < self._pairing_until

    def open_for_pairing(self, seconds: float = PAIRING_WINDOW_S) -> None:
        """Keep collectors that are not paired, for `seconds`. `search` calls them.

        A pairing form on a running hub offers what is connected and not yet
        configured, and the owner takes a while to pick. Outside this window
        such a collector is closed.
        """
        self._pairing_until = max(self._pairing_until, self._clock() + seconds)

    def _is_paired(self, route_id: str | None) -> bool:
        """Also a stick that is only waited for: it is let in (`limit_calls`)."""
        ours = (*self._config.expected_serials, *self._config.expected_pns)
        return route_id in ours or not (ours or self._all_forgotten)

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
        self._started_at = self._clock()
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

    async def listen_also(self, address: str | None) -> None:
        """Take connections on `address` too, until the hub stops.

        A pairing form can announce another address of this host than the stored
        one, and the listener may be on the stored one alone (`_listen`).
        """
        if self._server is None or not address or address in self._also:
            return
        bound = self._server.sockets[0].getsockname()[0]
        if bound in ("0.0.0.0", address) or self._config.listen_host != "0.0.0.0":
            return
        try:
            self._also[address] = await asyncio.start_server(
                self._on_connection, address, self._actual_port
            )
        except OSError as err:
            _LOGGER.info("cannot listen on %s as well: %s", address, err)

    async def stop(self) -> None:
        # First: nobody is called or let in while the connections close.
        if self._udp:
            self._udp.close()
            self._udp = None
        also = list(self._also.values())
        self._also.clear()
        for server in (*also, *filter(None, [self._server])):
            server.close()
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
        if self._server:
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        for server in also:
            with contextlib.suppress(Exception):
                await server.wait_closed()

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

        uncalled = self._uncalled
        expected = self._config.expected_collectors - len(uncalled)
        if not expected and (uncalled or self._all_forgotten) and not self._pairings:
            return  # to a hub that expects nobody, every collector is welcome
        connected = {s.address for s in self._sessions.values()}
        wanted = self._wanted
        if wanted:
            # A session counts only once it has identified itself AS one of
            # ours. Mid-identification it may yet turn out to be someone else's.
            here = sum(1 for s in self._sessions.values() if s.route_id in wanted)
        else:
            here = len(self._sessions)
        self._note_partial(here, expected)
        now = self._clock()
        pairing_call = self._pairing_call_due(now)
        waited_for = self._knows_pi30 and self._still_looked_for()
        all_here = expected and here >= expected and not pairing_call
        if all_here and not waited_for:
            return  # everyone is here; announcing would only cause redials
        if not expected and self._pi30_pairings and any(map(self._fits, self.stick_sessions)):
            return  # found: a redial would cost a silent stick another 26 s
        held = self._hold_for_identification()
        if held:
            if not self._may_call_others(now):
                return
        elif all_here:
            return
        if now < self._next_announce and not pairing_call:
            return

        our_ip = self._pairing_ip or self._config.advertised_ip or self._ip_provider()
        command = f"set>server={our_ip}:{self._actual_port};".encode()

        # Only addresses we can actually dial. On a NAT'd container every
        # peer looks like the Docker gateway, and unicasting there reaches
        # nothing -- see is_dialable_peer.
        dialable = {
            a
            for route_id, a in self._last_address_by_serial.items()
            if route_id not in uncalled
            and is_dialable_peer(a, advertised_ip=self._config.advertised_ip)
        }
        missing_known = dialable - connected
        # Broadcast (or sweep the configured list) while someone we have never
        # met is still missing. Counting UNDIALABLE addresses here is what
        # switched the sweep off after one NAT'd connection, leaving a
        # collector that forgot us with nothing to find.
        broadcast_needed = (
            not expected or len(dialable) < expected or pairing_call or (held and waited_for)
        )
        targets = list(missing_known)
        configured_targets = [
            a.strip()
            for a in (self._pairing_targets or self._config.announce_target).split(",")
            if a.strip()
        ]
        if held:
            # Nobody who is connected hears it, so it cuts no identification.
            if broadcast_needed:
                hosts = [a for a in configured_targets if not a.endswith(".255")]
                if len(hosts) < len(configured_targets):
                    hosts += subnet_announce_targets(our_ip).split(",")
                hosts = [a for a in dict.fromkeys(hosts) if a]
                targets.extend(self._sparing(hosts, connected, missing_known))
                broadcast_needed = False
        elif pairing_call:
            first = self._pairing_calls_left == self._config.pairing_calls
            self._pairing_calls_left -= 1
            # Half an interval early, as in `_back_off`.
            self._next_pairing_call = (
                now + self._config.pairing_interval_s - self._config.announce_interval_s / 2
            )
            # The hosts that call nobody who is here, then the broadcast that a
            # stick at no known address needs.
            broadcasts = [a for a in configured_targets if a.endswith(".255")]
            spared = self._sparing(configured_targets, connected, missing_known)
            if broadcasts and not (first and spared):
                targets, configured_targets = [], broadcasts
            else:
                configured_targets = spared or configured_targets
        elif broadcast_needed and self._must_spare(now):
            if now < self._next_sparing:
                return
            self._next_sparing = now + 5 * self._config.announce_interval_s
            broadcast_needed = False
            targets.extend(self._sparing(configured_targets, connected, missing_known))
        self._back_off(now)
        recalling = {
            serial: address
            for serial, address in self._last_address_by_serial.items()
            if (not wanted or serial in wanted)
            and address in missing_known
            and not self._is_here(serial)
        }
        recovery_search = False
        if broadcast_needed:
            # announce_target may name SEVERAL addresses. Where broadcast
            # cannot reach the LAN, onboarding scans for candidates and we
            # unicast to all of them rather than making the user identify
            # which one is the collector.
            targets.extend(a for a in configured_targets if a not in targets)
        elif (
            not held
            and now >= self._next_recovery_search
            and any(
                self._recall_attempts.get(serial, 0) >= RECALLS_BEFORE_BROADCAST
                for serial in recalling
            )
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

        self._last_call = now
        for target in targets if held else self._one_way(targets):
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
        now = self._clock()
        if self._knows_pi30:
            return self._hold_for_pi30(now)
        asked = [s for s in self._sessions.values() if s.identifying and s.connected]
        holds = [hold for s in asked if now - self._progress(s) < (hold := self._hold_s(s))]
        if not holds:
            self._hold_since = None
            return False
        if self._hold_since is None:
            self._hold_since = now
        answered = [
            s.last_answer_ms / 1000
            for s in self._sessions.values()
            if s.identifying and s.last_answer_ms is not None
        ]
        if now - max([self._hold_since, *answered]) < max(holds):
            return True
        self._hold_since = None
        return False

    def _hold_for_pi30(self, now: float) -> bool:
        """Each address has its own time: a silent stick that comes late, in the
        hold of a mute neighbour, needs all of it."""
        self._hold_since = None  # an Anenji-only station may have left one
        held = False
        for session in self._sessions.values():
            # One that failed can stay connected, and its heartbeats are no
            # progress.
            if not (session.identifying and session.connected and self._in_identification(session)):
                continue
            hold = self._hold_s(session)
            if now - self._progress(session) >= hold:
                continue
            since = self._address_held_since.setdefault(session.address, now)
            if session.last_answer_ms is not None:
                since = max(since, session.last_answer_ms / 1000)
            held = held or now - since < hold
        if held and not self._held_too_long(now):
            return True
        self._held_from = None
        self._address_held_since.clear()
        return False

    def _may_call_others(self, now: float) -> bool:
        """Whether a pass may go out in a hold, to the hosts not connected.

        A mute device can be a silent stick, so it holds the announce twice as
        long as without PI30. It is back before the hold ends, and one that
        missed a call would wait for it again and again.
        """
        if not self._knows_pi30:
            return False
        pace = self._config.held_call_s
        if self._pi30_pairings:
            pace = self._config.held_pairing_call_s
        elif (since := self._partial_since) is not None and (
            now - since >= self._config.partial_fast_for_s
        ):
            pace = self._config.partial_announce_interval_s
        # Half an interval early, as in `_back_off`.
        return now - self._last_call >= pace - self._config.announce_interval_s / 2

    def _in_identification(self, session: CollectorSession) -> bool:
        return session in self._identify_tasks or session in self._to_identify.get(
            session.address, ()
        )

    def _held_too_long(self, now: float) -> bool:
        """A stranger that comes back again and again renews a hold for good.

        Four slow silent sticks behind one router need 68 s in all.
        """
        if self._held_from is None:
            self._held_from = now
        return now - self._held_from >= 3 * self._config.pi30_hold_s

    def _note_partial(self, here: int, expected: int) -> None:
        now = self._clock()
        if expected and here >= expected:
            self._partial_since = self._none_since = None
            self._last_partial = float("-inf")
        elif here:
            self._none_since = None
            if self._partial_since is None:
                self._partial_since = now
        elif self._none_since is None:
            self._none_since = now
        elif now - self._none_since >= (
            2 * self._config.pi30_hold_s if self._knows_pi30 else self._config.identify_hold_s
        ):
            # Not a healthy one that redials: a silent stick needs one hold.
            self._partial_since = None
            self._last_partial = float("-inf")

    def _must_spare(self, now: float) -> bool:
        """Whether a call that every collector hears has to wait.

        Every announce makes every collector that hears it redial, the
        connected ones too. With one of two paired sticks missing since the
        start, the hub broadcast every 3 s for good, and the healthy stick
        reconnected 100 times in 300 s (svitgrid D-4229, simulated). The back
        off in `_back_off` does not help there: it waits only for collectors
        that were here on this run. So after `partial_fast_for_s` at the usual
        pace, such a call goes out once per `partial_announce_interval_s`, and
        between two of them only the hosts are called where none of ours is.

        A moment with none of ours here, such as the healthy stick redialling,
        does not end this (`_note_partial`). The same rule as the phone's
        `_slowForMissing` in svitgrid's `eybond_at/hub.dart`.
        """
        since = self._partial_since
        if not self._wanted or since is None:
            return False
        if now - since < self._config.partial_fast_for_s:
            return False
        if now - self._last_partial < self._config.partial_announce_interval_s:
            return True
        self._last_partial = now
        return False

    def _sparing(self, targets: list[str], connected: set[str], known: set[str]) -> list[str]:
        """The hosts of `targets` that call nobody who is here.

        None when a connected one hides behind a router: any may be it.
        """
        if not all(
            is_dialable_peer(a, advertised_ip=self._config.advertised_ip) for a in connected
        ):
            return []
        return [
            a for a in targets if not a.endswith(".255") and a not in connected and a not in known
        ]

    def _hold_s(self, session: CollectorSession) -> float:
        if self._may_try_pi30(session):
            return self._config.pi30_hold_s
        return self._config.identify_hold_s

    def _is_here(self, route_id: str) -> bool:
        return any(s.route_id == route_id for s in self._sessions.values())

    def _progress(self, session: CollectorSession) -> float:
        if session.last_answer_ms is not None:
            return session.last_answer_ms / 1000
        return self._accepted_at.get(session, self._clock())

    def _back_off(self, now: float) -> None:
        """After a loss each further announce waits twice as long: 3, 6 ... 60 s.

        Only while every missing collector was here before. One never seen is
        still being found, and pairing looks for nothing else.
        """
        missing = [s for s in self._wanted if not self._is_here(s)]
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
            may_be_pi30=lambda: self._may_try_pi30(session),
            late_until_ms=self._late_until_ms,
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
            route_id = session.route_id
            if self._sessions.pop(key, None) is not None and route_id in self._wanted:
                self._came_or_went(route_id)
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
            await self._route(session, identity.serial)
        except asyncio.CancelledError:
            raise
        except TransactionFailed as err:
            if await self._try_pi30(session):
                return
            # A collector that cannot be identified stays connected and simply
            # routes nowhere. Raising here would surface as an unhandled
            # background-task exception and tell the user nothing useful.
            self._log_stranger(session, f"did not answer identification: {err}")
            self._refused.append(RefusedStick(session.address, self._clock()))
        except Exception:
            _LOGGER.exception("identify failed for collector %s", session.address)

    def _log_stranger(self, session: CollectorSession, reason: str) -> None:
        """Warn once for each address, until something there is identified."""
        known = session.address in self._named_strangers
        self._named_strangers.add(session.address)
        level = logging.DEBUG if known else logging.WARNING
        _LOGGER.log(level, "collector %s: %s", session.address, reason)

    async def _route(self, session: CollectorSession, route_id: str) -> None:
        self._named_strangers.discard(session.address)
        if not self._is_paired(route_id) and not self.pairing:
            await self._let_go_of(session)
            self._signal_change()
            return
        await self._drop_stale_duplicates(session)
        wanted = self._wanted
        if session.connected and (not wanted or route_id in wanted):
            self._last_address_by_serial[route_id] = session.address
            self._seen_serials.add(route_id)
            self._came_or_went(route_id)
        if self._knows_pi30:
            # One is done. The next one behind its address gets a whole hold.
            self._address_held_since.pop(session.address, None)
        self._signal_change()

    async def _try_pi30(self, session: CollectorSession) -> bool:
        """Ask a connection that is no SMG for PI30. True when that settled it.

        The phone's order (`hub.dart`). A stick that greeted with a binary
        heartbeat is binary already. One that answered nothing at all gets one
        binary heartbeat, then one bare `QMN`. What cannot be named is closed
        with a reason: nothing may read a stick that was guessed.
        """
        if not session.connected:
            return False
        try:
            qmn = None
            if session.framing is CollectorFraming.AT:
                if not session.kept_after_silence:
                    if session.cut_greeting:
                        await session.close("it began a binary greeting and stopped")
                    return False
                if not session.spoke_at:
                    await session.probe_binary_heartbeat()
            if session.framing is CollectorFraming.AT:
                try:
                    qmn = await session.pi30_command("QMN", self._config.txn_timeout_ms / 1000)
                except TransactionFailed as err:
                    raise _NotPi30("answered neither Modbus nor PI30") from err
            await self._identify_pi30(session, qmn)
        except _NotPi30 as err:
            self._log_stranger(session, str(err))
            self._refused.append(RefusedStick(session.address, self._clock(), err.no_pn))
            await session.close(str(err))
        except Exception:
            _LOGGER.exception("PI30 identification failed for collector %s", session.address)
            await session.close("PI30 identification failed")
        return True

    async def _ask_past_refusals(self, session: CollectorSession, command: str) -> str:
        """Ask one identity command, and again on the same connection after a NAK.

        These inverters refuse a valid command now and then, and answer it the
        next time (svitgrid D-3743). Reads only: a refused setting is an
        answer, and is never sent again.
        """
        tries = _IDENTITY_TRIES[command]
        for tried in range(1, tries + 1):
            try:
                return await session.pi30_command(command)
            except Pi30Refused:
                self._diag(
                    f"{session.address}: the inverter refused {command} ({tried} of {tries})"
                )
                if tried == tries or not session.connected:
                    raise
            await asyncio.sleep(self._config.refusal_pause_s)
        raise AssertionError("unreachable")

    async def _identify_pi30(self, session: CollectorSession, qmn: str | None) -> None:
        try:
            qpi = await self._ask_past_refusals(session, "QPI")
        except TransactionFailed as err:
            if await self._identify_spi(session):
                return
            raise _NotPi30(f"the inverter did not answer QPI: {err}") from err
        # PI16 has QPIGS too, with its fields in other places: read as PI30 it
        # gives plausible, wrong numbers.
        if qpi != "PI30":
            seen = printable(qpi) or "an unreadable text"
            raise _NotPi30(f"not a PI30 inverter: QPI answered {seen}")
        if qmn is None:
            try:
                qmn = await session.pi30_command("QMN")
            except TransactionFailed as err:
                self._diag(f"no QMN from {session.address}: {err}")
        session.pi30_qmn = printable(qmn or "")
        if self._pi30_pairings and session.framing is CollectorFraming.BINARY:
            # Which model it is. Not on AT text: there an inverter that does
            # not answer costs the connection.
            try:
                session.pi30_qpiri = await self._ask_past_refusals(session, "QPIRI")
            except TransactionFailed as err:
                self._diag(f"no QPIRI from {session.address}: {err}")
        if session.collector_pn is None:
            await self._ask_pn(session)
        pn = session.collector_pn
        if pn is None:
            raise _NoPn("a PI30 inverter behind a stick that did not tell its PN")
        if not session.connected:
            raise _NotPi30("it left while it was being identified")
        session.pi30_ready = True
        _LOGGER.info(
            "collector %s is stick %s with a PI30 inverter (%s framing, %s)",
            session.address,
            pn,
            session.framing.value,
            session.pi30_qmn or "no model name",
        )
        await self._route(session, pn)

    async def _identify_spi(self, session: CollectorSession) -> bool:
        """Ask a unit that did not answer `QPI` whether it is an Anern SPI.

        The phone's order (`_trySpi` in `hub.dart`): an Anenji, or an EVO that
        answers, never gets here. Reads only. False when it does not answer in
        the SPI's way, and the caller then refuses it as before.
        """
        if not session.connected or session.framing is not CollectorFraming.BINARY:
            return False
        try:
            md = await session.spi_ask(SpiQuery.MD)
        except (TransactionFailed, SpiProtocolError) as err:
            self._diag(f"no MD from {session.address}: {err}")
            return False
        try:
            identity = spi_identity_of(
                md,
                await session.spi_ask(SpiQuery.F),
                await session.spi_ask(SpiQuery.MP),
                await session.spi_ask(SpiQuery.MP),
            )
        except (TransactionFailed, SpiProtocolError) as err:
            raise _NotPi30(f"an SPI that did not name itself: {err}") from err
        if identity is None:
            raise _NotPi30("MD, F and MP name no known SPI")
        if session.collector_pn is None:
            await self._ask_pn(session)
        if session.collector_pn is None:
            raise _NoPn("an SPI behind a stick that did not tell its PN")
        if not session.connected:
            raise _NotPi30("it left while it was being identified")
        session.spi_identity = identity
        _LOGGER.info(
            "collector %s is stick %s with an SPI (%s, %d VA)",
            session.address,
            session.collector_pn,
            identity.firmware,
            identity.rated_volt_amps,
        )
        await self._route(session, session.collector_pn)
        return True

    async def ask_ratings(self, skip: set[str]) -> None:
        """Which model each stick is on, for a pairing flow.

        One identified outside a pairing was never asked. Not on AT text, as in
        `_identify_pi30`.
        """
        for session in self.pi30_sessions:
            if (
                session.pi30_qpiri is None
                and session.framing is CollectorFraming.BINARY
                and session.collector_pn not in skip
            ):
                try:
                    session.pi30_qpiri = await self._ask_past_refusals(session, "QPIRI")
                except TransactionFailed as err:
                    self._diag(f"no QPIRI from {session.address}: {err}")

    async def _ask_pn(self, session: CollectorSession) -> None:
        if session.framing is CollectorFraming.BINARY:
            await session.binary_heartbeat()
            return
        try:
            value = await session.at_query("DTUPN")
        except TransactionFailed as err:
            self._diag(f"no AT+DTUPN from {session.address}: {err}")
            return
        if not AtResponse(command="DTUPN", value=value).is_unsupported:
            session.collector_pn = printable(value, 64)

    async def _let_go_of(self, session: CollectorSession) -> None:
        """Close a collector whose serial, or PN, is not paired here.

        Serving it would hold a neighbour's inverter off its own app, and its
        heartbeat would keep the connection alive for ever.
        """
        route_id = session.route_id
        if route_id not in self._let_go:
            self._let_go.add(route_id)
            _LOGGER.info(
                "collector %s is inverter %s, which is not paired here; closing it",
                session.address,
                route_id,
            )
        await session.close("not one of our inverters")

    async def _close_unpaired(self) -> None:
        """Close the collectors a pairing search kept, once it is over."""
        if self.pairing:
            return
        for session in list(self._sessions.values()):
            if session.route_id is None or not session.connected:
                continue
            if not self._is_paired(session.route_id):
                await self._let_go_of(session)

    async def _drop_stale_duplicates(self, session: CollectorSession) -> None:
        """Close any OTHER session reporting the same inverter serial, or PN.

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
            if other is session or other.route_id != session.route_id:
                continue
            if (
                other.connected
                and other.address != session.address
                and await other.still_there(self._config.txn_timeout_ms / 1000)
            ):
                _LOGGER.warning(
                    "a connection from %s claims inverter %s, which %s serves and "
                    "still answers; refusing it",
                    session.address,
                    session.route_id,
                    other.address,
                )
                await session.close("another collector serves this inverter")
                return
            if other.address != session.address:
                _LOGGER.info(
                    "inverter %s moved from %s to %s; the old connection stopped answering",
                    session.route_id,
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
                session.route_id,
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
                    if session.route_id is None:
                        # It spoke, and nothing this hub can read.
                        self._refused.append(RefusedStick(session.address, self._clock()))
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
        while session.connected and session.relays:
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
                if self._knows_pi30 and session in self._to_identify.get(session.address, ()):
                    # It waits for its turn, and a binary stick must not be
                    # greeted with AT text before that.
                    continue
                # A collector that is not paired gets no heartbeat.
                unpaired = session.route_id is not None and not self._is_paired(session.route_id)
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
