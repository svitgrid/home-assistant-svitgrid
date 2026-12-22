"""LAN discovery: the UDP broadcasts Tuya Wi-Fi devices send.

Port of `packages/tuya_local/lib/src/discovery.dart` and `broadcast.dart` in
the svitgrid monorepo. Devices broadcast on UDP 6666 (3.1, plain), 6667 (3.3
and later, AES-ECB) and 7000 (3.5, 6699 GCM).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import struct
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .crypto import aes_ecb_decrypt, md5_of
from .errors import TuyaError
from .frame import PREFIX_55AA, PREFIX_6699, decode_frame

_LOGGER = logging.getLogger(__name__)

TUYA_DISCOVERY_PORTS = (6666, 6667, 7000)

# Key of LAN discovery broadcasts: md5("yGAdlopoPVldABfn") (tinytuya
# `udp_helper.py`, MIT).
TUYA_UDP_KEY = md5_of("yGAdlopoPVldABfn")

# Key of AP-mode lpv35 frames: md5("OXLvslCvUxcTPLGO") (TuyaOpen
# `ap_netcfg.c`, Apache-2.0). Some 3.5 broadcasts use it.
TUYA_AP_KEY = md5_of("OXLvslCvUxcTPLGO")


@dataclass(frozen=True, slots=True)
class TuyaDiscovery:
    """A device found by its LAN broadcast."""

    device_id: str
    ip: str
    # The protocol version the device reports, such as "3.5".
    version: str | None
    product_key: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def as_dict(self) -> dict[str, Any]:
        """Returns `{gwId, ip, version}`, the fields a caller stores."""
        return {"gwId": self.device_id, "ip": self.ip, "version": self.version}


def _json(b: bytes) -> dict[str, Any] | None:
    b = bytes(b).rstrip(b"\x00")
    try:
        o = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return o if isinstance(o, dict) else None


def decode_broadcast(data: bytes) -> dict[str, Any] | None:
    """Decodes a broadcast into its JSON object.

    Accepts plain JSON (3.1 on 6666), 55AA with plain or AES-ECB JSON (6666,
    6667), and 6699 GCM under the AP key or the LAN key (6667, 7000).
    Returns None for anything else.
    """
    data = bytes(data)
    if data[:1] == b"{":
        return _json(data)
    if len(data) < 4:
        return None
    prefix = struct.unpack_from(">I", data, 0)[0]
    try:
        if prefix == PREFIX_6699:
            for key in (TUYA_AP_KEY, TUYA_UDP_KEY):
                try:
                    decoded = decode_frame(data, key=key)
                except TuyaError:
                    continue
                if decoded is None:
                    return None
                p = decoded[0].payload
                # A return code comes first when the JSON starts at byte 4
                # (tinytuya `no_retcode=None`).
                if len(p) > 4 and p[0] != 0x7B and p[4] == 0x7B:
                    p = p[4:]
                return _json(p)
            return None
        if prefix == PREFIX_55AA:
            decoded = decode_frame(data, has_retcode=True)
            if decoded is None:
                return None
            p = decoded[0].payload
            return _json(p if p[:1] == b"{" else aes_ecb_decrypt(TUYA_UDP_KEY, p))
    except TuyaError:
        return None
    return None


def parse_discovery_packet(data: bytes, from_ip: str | None = None) -> TuyaDiscovery | None:
    """Parses one broadcast. Returns None when it is not a Tuya device broadcast.

    `from_ip` is the sender, used when the JSON has no `ip`.
    """
    j = decode_broadcast(data)
    if j is None:
        return None
    dev_id = j.get("gwId") or j.get("devId") or j.get("id")
    ip = j.get("ip") or from_ip
    if not isinstance(dev_id, str) or not dev_id or not isinstance(ip, str):
        return None
    version = j.get("version")
    pk = j.get("productKey")
    return TuyaDiscovery(
        device_id=dev_id,
        ip=ip,
        version=version if isinstance(version, str) else None,
        product_key=pk if isinstance(pk, str) else None,
        raw=j,
    )


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, on_device: Callable[[TuyaDiscovery], None]) -> None:
        self._on_device = on_device

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        d = parse_discovery_packet(data, from_ip=addr[0] if addr else None)
        if d is not None:
            self._on_device(d)


def _bind_socket(host: str, port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            # Share the port with other Tuya listeners where the platform allows.
            with contextlib.suppress(OSError):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind((host, port))
        s.setblocking(False)
    except OSError:
        s.close()
        raise
    return s


class TuyaDiscoveryListener:
    """Listens for device broadcasts on the discovery ports."""

    def __init__(self, transports: list[asyncio.DatagramTransport], ports: list[int]) -> None:
        self._transports = transports
        # The ports actually bound, in the order given to `bind`.
        self.bound_ports = ports

    @classmethod
    async def bind(
        cls,
        on_device: Callable[[TuyaDiscovery], None],
        ports: Iterable[int] = TUYA_DISCOVERY_PORTS,
        host: str = "0.0.0.0",
    ) -> TuyaDiscoveryListener:
        """Binds `ports` and calls `on_device` for every broadcast, repeats included.

        A port that cannot be bound is skipped.
        """
        loop = asyncio.get_running_loop()
        transports: list[asyncio.DatagramTransport] = []
        bound: list[int] = []
        for port in ports:
            try:
                sock = _bind_socket(host, port)
            except OSError as err:
                _LOGGER.debug("Tuya discovery: cannot bind UDP %s: %s", port, err)
                continue
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _Protocol(on_device), sock=sock
            )
            transports.append(transport)
            bound.append(sock.getsockname()[1])
        return cls(transports, bound)

    async def close(self) -> None:
        """Closes every socket."""
        for t in self._transports:
            t.close()
        self._transports = []
        # Let the transports finish closing.
        await asyncio.sleep(0)


async def discover(
    device_id: str | None = None,
    wait: float = 6.0,
    *,
    ports: Iterable[int] = TUYA_DISCOVERY_PORTS,
) -> TuyaDiscovery | list[TuyaDiscovery] | None:
    """Listens for broadcasts for up to `wait` seconds.

    With `device_id`, returns that device as soon as it broadcasts, or None
    when it stays silent. Without it, returns every device heard, one entry
    each, with its latest broadcast. Devices broadcast about every 5 s.
    """
    loop = asyncio.get_running_loop()
    seen: dict[str, TuyaDiscovery] = {}
    found: asyncio.Future[TuyaDiscovery] = loop.create_future()

    def on_device(d: TuyaDiscovery) -> None:
        seen[d.device_id] = d
        if device_id is not None and d.device_id == device_id and not found.done():
            found.set_result(d)

    listener = await TuyaDiscoveryListener.bind(on_device, ports=ports)
    try:
        if device_id is None:
            await asyncio.sleep(wait)
            return list(seen.values())
        try:
            async with asyncio.timeout(wait):
                return await found
        except TimeoutError:
            return None
    finally:
        await listener.close()
