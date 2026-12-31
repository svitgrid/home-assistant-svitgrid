"""Build a link from a `harvest_config`, and start the harvest loop.

Keeps `__init__.py` thin: it decides *whether* an inverter is an EyBond one
and calls `start_eybond_harvest`, and everything else lives here.

── Why local-only is the default ─────────────────────────────────────────
Relaying to the vendor cloud keeps the customer's SmartESS app working, and
we want that. But the vendor host is a property of the collector, not of us:
`AT+CLDSRVHOST1?` returned `dtu_ess.eybond.com,18899,TCP` on the bench unit,
and other collectors in this family are configured for `m2m.eybond.com` or
`iot.eybond.com`. Hardcoding one would relay some customers' traffic to a
cloud that is not theirs.

So the proxy is opt-in by explicit config, and `discover_upstream` reads the
endpoint from the device for callers that want to enable it automatically.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import ipaddress
import logging
from dataclasses import dataclass

from .harvest import run_eybond_harvest_loop
from .hub import (
    ANNOUNCE_UDP_PORT,
    DEFAULT_ANNOUNCE_TARGET,
    DEFAULT_LISTEN_PORT,
    EybondAtHub,
    HubConfig,
    subnet_announce_targets,
)
from .pi30_identity import evo_of
from .pi30_reader import PI30_MODELS, rated_battery_volts
from .read_now import StickReadNow
from .register_map import OutputMode
from .session import TransactionFailed
from .spi import SPI_MODEL

_LOGGER = logging.getLogger(__name__)

EYBOND_PROTOCOL = "eybond_at"

# The models that tell no serial, so the PN of their stick stands for them.
STICK_PN_MODELS = frozenset(PI30_MODELS) | {SPI_MODEL}

# The value a PRESET carries in `protocolId`, which is a different thing from
# the harvest-config `protocol` above: one says how the cloud describes the
# inverter, the other how this add-on reads it. Both keep the
# `home_assistant` prefix the mobile app matches on with startswith.
EYBOND_PRESET_PROTOCOL = "home_assistant_eybond"

# Docker's default bridge sits in 172.17.0.0/16, and Home Assistant in a
# published-port container reports an address from it. A collector cannot
# reach that, and the failure is SILENT: the announce is sent successfully,
# nothing dials back, and there is no error anywhere to explain it.
_CONTAINER_RANGES = (
    ("172.16.0.0", 12),  # Docker bridge networks
    ("10.88.0.0", 16),  # Podman default
)
_MIN_PORT = 1
_MAX_PORT = 65535


class EybondConfigError(Exception):
    """A harvest_config for this protocol is unusable."""


def is_eybond_harvest(harvest_config: dict | None) -> bool:
    """True when this inverter is served by an EyBond/SmartESS collector."""
    return bool(harvest_config) and harvest_config.get("protocol") == EYBOND_PROTOCOL


def needs_inverter_ip(protocol: str | None) -> bool:
    """False for this family: the collector dials US, so there is no IP to dial.

    The manual config-flow step requires an IP for every other protocol. Asking
    for one here would be unanswerable -- the collector's address is not needed
    and is not even known until it connects.
    """
    return protocol != EYBOND_PROTOCOL


def needs_reachability_check(harvest_config: dict | None) -> bool:
    """False for this family, for the same reason.

    `check_inverter_reachable` TCP-connects to the inverter. Nothing here
    listens: we are the server. Running the probe would fail every pairing for
    a collector that is working perfectly.
    """
    return not is_eybond_harvest(harvest_config)


def build_manual_config(user_input: dict) -> dict:
    """Build a `harvest_config` for this family from the manual flow's input.

    Deliberately narrow: everything the collector path needs has a working
    default, so the pairing form stays short. The vendor relay is opt-in and
    OFF here -- `discover_upstream` can fill it in later from the device, which
    is safer than asking a user to type a cloud hostname.
    """
    config = {
        "protocol": EYBOND_PROTOCOL,
        "listen_port": int(user_input.get("port") or DEFAULT_LISTEN_PORT),
        "slave_id": int(user_input.get("slave_id") or 1),
        "model_id": (user_input.get("model_id") or "").strip(),
    }
    # The routing key. The hub matches it against the serial each collector
    # REPORTS at register 186 -- never connection order, never IP.
    serial = (user_input.get("inverter_serial") or "").strip()
    if serial:
        config["inverter_serial"] = serial
    # The same for a PI30 inverter or an SPI, which has no serial: its stick's PN.
    pn = (user_input.get("collector_pn") or "").strip()
    if pn:
        config["collector_pn"] = pn
    # Network settings the onboarding form collected. This dict is built
    # field by field, so anything not listed here is SILENTLY DROPPED -- and
    # dropping these leaves the hub announcing from a container address that
    # no collector can reach, with nothing to explain the silence.
    for key in ("advertised_ip", "announce_target", "listen_host"):
        value = (user_input.get(key) or "").strip()
        if value:
            config[key] = value
    return config


# What every inverter of the one hub has to agree on (`hub_config_from`).
_LISTENER_KEYS = (
    "listen_host",
    "listen_port",
    "announce_target",
    "announce_port",
    "advertised_ip",
    "cloud_proxy_host",
    "cloud_proxy_port",
)


def with_shared_listener(harvest_config: dict, configured: list[dict]) -> dict:
    """`harvest_config` with the listener of the inverters already set up.

    One that differs stops the hub, and with it every inverter on it.
    """
    if not configured:
        return harvest_config
    own = {k: v for k, v in harvest_config.items() if k not in _LISTENER_KEYS}
    return own | {k: configured[0][k] for k in _LISTENER_KEYS if k in configured[0]}


def _port(value, name: str, *, allow_ephemeral: bool = False) -> int:
    """Validate a port.

    `allow_ephemeral` permits 0, which means "let the OS choose". That is
    meaningful for OUR listener -- the announce advertises `link.listen_port`,
    the port actually bound -- and meaningless for a port we dial, where 0 is
    simply wrong.
    """
    try:
        port = int(value)
    except (TypeError, ValueError) as err:
        raise EybondConfigError(f"{name} is not a number: {value!r}") from err
    if allow_ephemeral and port == 0:
        return 0
    if not _MIN_PORT <= port <= _MAX_PORT:
        raise EybondConfigError(f"{name} out of range: {port}")
    return port


def link_config_from(harvest_config: dict) -> HubConfig:
    """Translate ONE `harvest_config` into a `HubConfig`, validating as we go.

    Kept for the single-inverter case and for validation. With several
    inverters, `hub_config_from` reconciles them -- there is one hub, so
    conflicting listener settings have to be caught rather than silently
    resolved by whichever inverter is first in the list.
    """
    listen_port = _port(
        harvest_config.get("listen_port", DEFAULT_LISTEN_PORT),
        "listen_port",
        allow_ephemeral=True,
    )
    announce_port = _port(harvest_config.get("announce_port", ANNOUNCE_UDP_PORT), "announce_port")

    upstream_host = harvest_config.get("cloud_proxy_host") or None
    upstream_port = harvest_config.get("cloud_proxy_port")
    if upstream_host and upstream_port is None:
        # Half a proxy config silently disables the relay, and the symptom is
        # a dark SmartESS app with nothing in the log to explain it.
        raise EybondConfigError("cloud_proxy_host set without cloud_proxy_port")
    if upstream_port is not None:
        upstream_port = _port(upstream_port, "cloud_proxy_port")
        if not upstream_host:
            raise EybondConfigError("cloud_proxy_port set without cloud_proxy_host")

    slave_id = int(harvest_config.get("slave_id", 1))
    if not 0 <= slave_id <= 255:
        raise EybondConfigError(f"slave_id out of range: {slave_id}")

    return HubConfig(
        listen_host=harvest_config.get("listen_host", "0.0.0.0"),
        listen_port=listen_port,
        announce_target=harvest_config.get("announce_target", DEFAULT_ANNOUNCE_TARGET),
        announce_port=announce_port,
        advertised_ip=harvest_config.get("advertised_ip") or None,
        upstream_host=upstream_host,
        upstream_port=upstream_port,
        slave_id=slave_id,
    )


async def discover_upstream(link) -> tuple[str, int] | None:
    """Ask the collector where its own vendor cloud is.

    Returns `(host, port)`, or None when the collector cannot say. Best-effort
    by design: the harvest works without a proxy, so a failure here must never
    stop it.
    """
    try:
        reply = await link.at_query("CLDSRVHOST1")
    except TransactionFailed as err:
        _LOGGER.debug("vendor endpoint unavailable: %s", err)
        return None
    parts = [p.strip() for p in (reply or "").split(",")]
    if len(parts) != 3:
        return None
    host, port, transport = parts
    if not host:
        return None  # the empty secondary slot reads ",28899,TCP"
    if transport.upper() != "TCP":
        _LOGGER.debug("vendor endpoint is %s, not TCP; not relaying", transport)
        return None
    try:
        return host, _port(port, "vendor port")
    except EybondConfigError:
        return None


def hub_config_from(harvest_configs: list[dict]) -> HubConfig:
    """Reconcile several inverters' configs into the ONE hub they share.

    There is a single listener, so a disagreement about the listener settings
    cannot be resolved by taking whichever inverter happens to be first --
    that would silently ignore the other's configuration. Conflicts raise.

    Per-inverter settings (model, serial) are not the hub's business and are
    ignored here.
    """
    if not harvest_configs:
        raise EybondConfigError("no EyBond inverters to build a hub for")
    configs = [link_config_from(hc) for hc in harvest_configs]
    base = configs[0]
    for other in configs[1:]:
        for field_name in (
            "listen_host",
            "listen_port",
            "announce_target",
            "announce_port",
            "advertised_ip",
            "upstream_host",
            "upstream_port",
        ):
            mine, theirs = getattr(base, field_name), getattr(other, field_name)
            if mine != theirs:
                raise EybondConfigError(
                    f"EyBond inverters disagree on {field_name}: "
                    f"{mine!r} vs {theirs!r}. They share one listener."
                )
    # Room for every configured inverter, plus headroom for one that redials
    # before we noticed the old socket die.
    base.max_sessions = max(len(configs) + 2, HubConfig.max_sessions)
    # Drives the announce: once this many are connected it goes quiet, because
    # announcing at an already-connected collector makes it redial.
    base.expected_collectors = len(configs)
    # So the gate can tell OUR collectors from a stranger's on the same LAN.
    base.expected_serials = tuple(
        s for s in (hc.get("inverter_serial") for hc in harvest_configs) if s
    )
    base.expected_pns = tuple(s for s in (hc.get("collector_pn") for hc in harvest_configs) if s)
    return base


LATE_REPLIES_KEY = "svitgrid_eybond_late_replies"


def _is_here(
    hub: EybondAtHub, serial: str | None, pn: str | None, model_id: str | None = None
) -> bool:
    if pn and model_id == SPI_MODEL:
        return hub.spi_session_for_pn(pn) is not None
    return (hub.session_for_pn(pn) if pn else hub.session_for(serial)) is not None


async def start_eybond_hub(
    *,
    hass,
    inverters: list[dict],
    store,
    cadence,
    lifecycle=None,
    activity=None,
    held_only: list[dict] | tuple = (),
    read_now: dict[str, StickReadNow] | None = None,
) -> tuple[EybondAtHub, dict[str, object]]:
    """Start ONE hub and a harvest loop per inverter. Returns `(hub, tasks)`.

    `inverters` are dicts with `inverter_id` and `harvest_config`. Those in
    `held_only` are not read: the hub lets their sticks in, and calls each for
    its `call_s` seconds at most (`pi30_leaving.py`). `read_now` has the trigger
    of each inverter that can be read on request.
    """
    hub = EybondAtHub(
        hub_config_from([inv["harvest_config"] for inv in (*inverters, *held_only)]),
        # Outlives a reload of the entry in the middle of a write.
        late_until_ms=hass.data.setdefault(LATE_REPLIES_KEY, {}),
    )
    for inv in held_only:
        hub.limit_calls(inv["harvest_config"]["collector_pn"], inv["call_s"])
    await hub.start()
    tasks: dict[str, object] = {}
    for inv in inverters:
        inverter_id = inv["inverter_id"]
        serial = inv["harvest_config"].get("inverter_serial")
        pn = inv["harvest_config"].get("collector_pn")
        if not (serial or pn) and len(inverters) > 1:
            # With one inverter the only connection is unambiguous. With
            # several, an unset serial would match nothing and the inverter
            # would silently never publish.
            _LOGGER.error(
                "inverter %s has no inverter_serial and is one of %d EyBond "
                "inverters; it cannot be routed and will not publish",
                inverter_id,
                len(inverters),
            )
        trigger = (read_now or {}).get(inverter_id)
        if trigger is not None:
            model_id = inv["harvest_config"].get("model_id")
            trigger.is_here = functools.partial(_is_here, hub, serial, pn, model_id)
        tasks[inverter_id] = hass.async_create_background_task(
            run_eybond_harvest_loop(
                hass=hass,
                hub=hub,
                inverter_serial=serial,
                collector_pn=pn,
                model_id=inv["harvest_config"].get("model_id"),
                store=store,
                cadence=cadence,
                inverter_id=inverter_id,
                lifecycle=lifecycle,
                activity=activity,
                read_now=trigger,
            ),
            name=f"svitgrid_eybond_{inverter_id}",
        )
    _LOGGER.info(
        "EyBond hub on port %s serving %d inverter(s) (vendor relay: %s)",
        hub.listen_port,
        len(inverters),
        hub.upstream_target or "off",
    )
    return hub, tasks


@dataclass(frozen=True)
class DiscoveredCollector:
    """One collector seen on the LAN, as a pairing form would show it."""

    serial: str
    address: str
    protocol_number: int
    output_mode: OutputMode
    firmware: str
    # The /24 Home Assistant believes it is on, when known. Used only to tell
    # a real collector address from a NAT gateway.
    lan_prefix: str | None = None

    @property
    def shows_a_real_address(self) -> bool:
        """False when the address is a NAT gateway rather than the collector.

        Behind Docker Desktop every collector appears to come from the same
        gateway (192.168.65.1), so the address identifies nothing -- with
        three collectors all three rows would read the same. Routing uses the
        SERIAL, so nothing breaks; the address is just noise, and showing it
        invites a user to act on a number that is not their inverter's.
        """
        if not self.lan_prefix:
            return True  # no LAN reference to compare against
        return self.address.rsplit(".", 1)[0] == self.lan_prefix

    @property
    def label(self) -> str:
        """What the user reads in the picker.

        The topology is included because it is the thing a user can check
        against reality: if they wired one inverter per phase, three entries
        reading "Phase P1/P2/P3" confirm it, and three reading "Single" say
        the inverters have not been told they are a three-phase set.
        """
        topology = {
            OutputMode.SINGLE: "standalone",
            OutputMode.PARALLEL: "parallel bank",
            OutputMode.PHASE_P1: "phase L1",
            OutputMode.PHASE_P2: "phase L2",
            OutputMode.PHASE_P3: "phase L3",
            OutputMode.UNKNOWN: "topology unknown",
        }[self.output_mode]
        if self.shows_a_real_address:
            return f"{self.serial} — {topology} — {self.address}"
        return f"{self.serial} — {topology}"


@dataclass(frozen=True)
class DiscoveredStick:
    """The Wi-Fi stick of a PI30 inverter or an SPI, as a pairing form shows it.

    The inverter itself tells no serial, so the stick's PN stands for it.
    """

    pn: str
    address: str
    # Of the battery the inverter is made for. None when it did not say.
    battery_volts: float | None = None
    lan_prefix: str | None = None
    # The model of its inverter, when the size tells it.
    model: str | None = None

    @property
    def label(self) -> str:
        parts = [self.pn]
        if self.battery_volts:
            parts.append(f"{self.battery_volts:g} V")
        if not self.lan_prefix or self.address.rsplit(".", 1)[0] == self.lan_prefix:
            parts.append(self.address)
        return " — ".join(parts)


@dataclass(frozen=True)
class Misfit:
    """A stick that is on the network and is not for the inverter being added.

    `reason`: "battery" for a model with another battery, "size" for one with
    the same battery and other watts, "family" for another make,
    "no_pn" for a stick that did not tell its PN, "unknown" for one that did
    not say what it is. `stick` is what the owner can recognise it by.
    """

    reason: str
    stick: str
    battery_volts: float | None = None
    # The model of its inverter, when the size tells it.
    model: str | None = None


def snapshot_collectors(
    hub, *, exclude: set[str] | None = None, lan_ip: str | None = None
) -> list[DiscoveredCollector]:
    """Identified collectors on `hub`, minus serials already configured.

    Excluding the configured ones is what makes adding the second and third
    inverter unambiguous: the list shows only what is still unclaimed.
    """
    exclude = exclude or set()
    found = []
    for session in hub.sessions:
        identity = session.identity
        if identity is None or identity.serial in exclude:
            continue
        found.append(
            DiscoveredCollector(
                serial=identity.serial,
                address=session.address,
                protocol_number=identity.protocol_number,
                output_mode=identity.output_mode,
                firmware=identity.firmware,
                lan_prefix=lan_ip.rsplit(".", 1)[0] if lan_ip else None,
            )
        )
    return sorted(found, key=lambda c: c.serial)


def snapshot_sticks(
    hub, *, exclude: set[str] | None = None, lan_ip: str | None = None
) -> list[DiscoveredStick]:
    """The same for the sticks with a PI30 inverter or an SPI."""
    found = [
        DiscoveredStick(
            pn=session.collector_pn,
            address=session.address,
            battery_volts=(ratings := _ratings_of(session))[0],
            lan_prefix=lan_ip.rsplit(".", 1)[0] if lan_ip else None,
            model=ratings[1],
        )
        for session in hub.stick_sessions
        if session.collector_pn not in (exclude or set())
    ]
    return sorted(found, key=lambda s: s.pn)


def _ratings_of(session) -> tuple[float | None, str | None]:
    """The battery volts and the model behind a stick, or None for each that it
    did not tell."""
    if session.spi_identity is not None:
        return session.spi_identity.battery_volts, SPI_MODEL
    qpiri = session.pi30_qpiri or ""
    return rated_battery_volts(qpiri), evo_of(qpiri)


def _misfit_of(model_id: str, battery_volts: float | None, model: str | None) -> str | None:
    """Why an inverter with these ratings is not a `model_id`, as a
    `Misfit.reason`. What it did not tell is no reason, nor is a size that
    nobody knows."""
    if model_id == SPI_MODEL or model == SPI_MODEL:
        # An SPI always names itself, and one id has all its sizes.
        return None if model == model_id else "family"
    if battery_volts not in (None, PI30_MODELS[model_id]):
        return "battery"
    return "size" if model not in (None, model_id) else None


def _misfits(hub, since: float, model_id: str | None, exclude: set[str]) -> list[Misfit]:
    """Why nothing on `hub` fits, the most telling reason first."""
    sticks = snapshot_sticks(hub, exclude=exclude)
    smg = [Misfit("family", c.serial) for c in snapshot_collectors(hub, exclude=exclude)]
    if model_id in STICK_PN_MODELS:
        out = [
            Misfit(reason, s.pn, s.battery_volts, s.model)
            for s in sticks
            if (reason := _misfit_of(model_id, s.battery_volts, s.model))
        ] + smg
    else:
        out = [Misfit("family", s.pn) for s in sticks]
    refused = hub.refused_since(since)
    out += [Misfit("no_pn", r.address) for r in refused if r.no_pn]
    known = {s.address for s in hub.sessions if s.route_id}
    out += [Misfit("unknown", r.address) for r in refused if not r.no_pn and r.address not in known]
    out += [Misfit("unknown", s.address) for s in hub.sessions if not s.route_id and s.connected]
    return out


# The least time a search takes, and the most while a stick is still being
# asked what it is. A silent one on AT text is known after some 36 s.
DISCOVERY_SETTLE_S = 12.0
DISCOVERY_LIMIT_S = 45.0
_DISCOVERY_POLL_S = 0.25


async def discover_collectors(
    hass,
    *,
    running_hub=None,
    harvest_config: dict | None = None,
    settle_s: float = DISCOVERY_SETTLE_S,
    limit_s: float = DISCOVERY_LIMIT_S,
    exclude: set[str] | None = None,
    sleep=None,
    lan_ip: str | None = None,
    model_id: str | None = None,
    misfits_out: list[Misfit] | None = None,
    seen: set[str] | None = None,
    port: contextlib.AbstractAsyncContextManager | None = None,
) -> list[DiscoveredCollector] | list[DiscoveredStick]:
    """Find collectors on the LAN for a pairing form.

    **Reuses the running hub when there is one.** Starting a second listener
    would collide on the port AND its broadcast would yank already-working
    collectors onto a listener that is about to be torn down. That is the same
    `address already in use` that makes one-listener-per-inverter impossible.

    Only when no hub is running -- the first EyBond inverter on this
    installation -- does this open a temporary one.

    `model_id` decides what fits: a model of `PI30_MODELS` takes sticks whose
    inverter has its battery and its size, the SPI takes sticks with an SPI, and
    any other one takes SMG collectors.
    When nothing does, `misfits_out` receives what was there instead. `seen` is what an
    earlier search of the same form listed: this one is for another. `port` is
    held while the temporary hub starts.
    """
    waiter = sleep or asyncio.sleep
    exclude, seen = exclude or set(), seen or set()
    # The address the user told us Home Assistant is on. Used only to tell a
    # real collector address from a NAT gateway in the picker label.
    advertised_ip = (harvest_config or {}).get("advertised_ip")
    lan_ip = lan_ip or advertised_ip or (running_hub.advertised_ip if running_hub else None)
    by_stick = model_id in STICK_PN_MODELS

    def fits(session) -> bool:
        """Whether `session` ends the calls: it is what the form waits for."""
        if session.route_id in exclude | seen:
            return False
        return not by_stick or not _misfit_of(model_id, *_ratings_of(session))

    async def fitting(hub):
        if not by_stick:
            return snapshot_collectors(hub, exclude=exclude, lan_ip=lan_ip)
        if model_id != SPI_MODEL:  # No rating makes an EVO an SPI.
            await hub.ask_ratings(exclude)
        sticks = snapshot_sticks(hub, exclude=exclude, lan_ip=lan_ip)
        return [s for s in sticks if not _misfit_of(model_id, s.battery_volts, s.model)]

    async def search(hub):
        since = hub.now
        await waiter(settle_s)
        # An Anenji is known within seconds, so one that is here ends the wait.
        while (
            hub.identifying
            and hub.now - since < limit_s
            and (by_stick or not any(c.serial not in seen for c in await fitting(hub)))
        ):
            await waiter(_DISCOVERY_POLL_S)
        found = await fitting(hub)
        if not found and misfits_out is not None:
            misfits_out.extend(_misfits(hub, since, model_id, exclude))
        return found

    if running_hub is not None:
        # Outside a pairing search the hub closes who is not paired.
        running_hub.open_for_pairing()
        await running_hub.listen_also(advertised_ip)
        if not seen and (found := await fitting(running_hub)):
            return found
        targets = harvest_config and harvest_config.get("announce_target", DEFAULT_ANNOUNCE_TARGET)
        # Everything that is set up may be here, and then the hub is silent.
        with running_hub.search(
            pi30=by_stick, targets=targets, advertised_ip=advertised_ip, fits=fits
        ):
            return await search(running_hub)

    config = link_config_from(harvest_config or {"protocol": EYBOND_PROTOCOL})
    config.probe_pi30, config.fits = by_stick, fits
    hub = EybondAtHub(config)
    async with port or contextlib.nullcontext():
        await hub.start()
    try:
        return await search(hub)
    finally:
        await hub.stop()


def _in_network(ip: str, network: str, bits: int) -> bool:
    def packed(value: str) -> int:
        parts = [int(p) for p in value.split(".")]
        return (parts[0] << 24) | (parts[1] << 16) | (parts[2] << 8) | parts[3]

    try:
        mask = (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF
        return packed(ip) & mask == packed(network) & mask
    except (ValueError, IndexError):
        return False


def looks_like_container_address(ip: str | None) -> bool:
    """True when `ip` is a container-internal address a collector cannot reach.

    Detecting this BEFORE scanning is the difference between "no collectors
    found" -- which tells a user nothing -- and a form that explains the
    announce went to a Docker-internal address and asks for the real one.
    """
    if not ip:
        return False
    return any(_in_network(ip, net, bits) for net, bits in _CONTAINER_RANGES)


_RFC1918 = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def lan_ip_from_host_header(host: str | None) -> str | None:
    """The address the user reached Home Assistant on, when it is usable.

    Asking someone sitting IN Home Assistant for Home Assistant's own address
    is a question the software should answer itself -- and it can. The config
    flow is driven by an HTTP request from a browser, and its Host header is
    the address that browser dialled. In a bridge container that is the HOST's
    LAN address: exactly the value the announce needs, and exactly the value
    `default_local_ip` cannot see.

    Returns None rather than a guess whenever the header cannot be trusted,
    because a wrong address here fails SILENTLY -- the announce is sent, no
    collector dials back, and nothing anywhere says why.
    """
    if not host:
        return None
    candidate = host.strip()
    if candidate.startswith("["):
        # IPv6 literal. We announce an IPv4 address; nothing to take here.
        return None
    # Strip the port. A bare IPv4 has three dots and no colon.
    candidate = candidate.split(":", 1)[0].strip()
    try:
        parsed = ipaddress.ip_address(candidate)
    except ValueError:
        # A hostname. Resolving it would cheerfully return a PUBLIC address
        # when Home Assistant is behind a proxy or a tunnel, and a collector
        # on the LAN cannot dial that.
        return None
    if parsed.version != 4:
        return None
    # RFC1918 explicitly, NOT `is_private`, which is true for the
    # documentation ranges as well. This also covers loopback, which is in no
    # RFC1918 range -- a separate loopback check here could never fire, and
    # mutation testing confirmed removing it broke nothing. And deliberately not the CGNAT range
    # 100.64/10: a Tailscale address is reachable by the browser and NOT by an
    # inverter on the LAN, which is precisely the address we must not accept.
    if not any(parsed in net for net in _RFC1918):
        return None
    if looks_like_container_address(candidate):
        # The exact failure the Network settings form exists to prevent.
        return None
    return candidate


def announce_targets(*known: str | None, advertised_ip: str | None, container: bool) -> str:
    """Where to look for a stick: the `known` addresses, and everywhere else.

    An address alone finds neither another stick nor the same one after the
    router gave it a new address. Everywhere is the broadcast, or each host of
    the network where a container cannot send one.
    """
    everywhere = subnet_announce_targets(advertised_ip) if container else ""
    lists = (*known, everywhere or DEFAULT_ANNOUNCE_TARGET)
    targets = (t.strip() for each in lists for t in (each or "").split(","))
    return ",".join(dict.fromkeys(t for t in targets if t))


# ── Why there is no subnet scan here ──────────────────────────────────────
# A UDP port-state probe DOES identify a collector -- a host with nothing on
# 58899 replies ICMP port-unreachable, and a collector stays silent -- and it
# ruled out 24 of 26 hosts on the bench LAN in one pass.
#
# It only works on hosts that are KNOWN TO EXIST. That scan probed addresses
# from the ARP table. An address with no device behind it is silent for the
# same reason a collector is, so without that precondition the discriminator
# collapses: scanning a /24 blind returned 215 "candidates" out of 254.
#
# From inside a NAT'd container there is no ARP visibility of the LAN at all,
# which is exactly where a scan would be needed. So the collector's address is
# asked for instead, with an explanation of why.


def network_screen(
    local_ip: str | None,
    *,
    failed: bool = False,
    announced_from: str | None = None,
    refused_host: str | None = None,
) -> tuple[str, dict[str, str]]:
    """The step whose text says why the addresses are asked for, and its values.

    The texts give the remedy, not the symptom: a container has to publish the
    port, or no address helps. Home Assistant cannot do that itself.

    When a search `failed`, the outcome decides and not the cause: a virtual
    machine with NAT, a host-only adapter, a VLAN without broadcast, a port in
    use and an inverter that is off all look the same from here. The one thing
    known is whether the addresses were worked out. Then the network is fine
    and the device is what is left, and networking advice misleads.
    """
    values = {"port": str(DEFAULT_LISTEN_PORT), "local_ip": local_ip or "?"}
    if failed and announced_from:
        subnet = f"{announced_from.rsplit('.', 1)[0]}.0/24"
        return "eybond_network_silent", {**values, "announced": announced_from, "subnet": subnet}
    # `Host: localhost`: the browser runs on the Home Assistant machine, and
    # another URL is the one thing the owner can change.
    name = (refused_host or "").split(":", 1)[0].strip().lower()
    if not failed and name in ("localhost", "127.0.0.1"):
        return "eybond_network_localhost", {**values, "host": refused_host}
    if not announced_from and looks_like_container_address(local_ip):
        return "eybond_network_container", values
    return ("eybond_network_unheard" if failed else "eybond_network"), values
