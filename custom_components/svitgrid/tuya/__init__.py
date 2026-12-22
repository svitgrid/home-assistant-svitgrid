"""Tuya Wi-Fi socket LAN client: control (3.3, 3.4, 3.5) and discovery.

Port of the Dart package `packages/tuya_local` in the svitgrid monorepo,
without its AP pairing, which stays in the phone app. Only the `cryptography`
library is used for crypto.

    device = await TuyaDevice.connect(ip, device_id, local_key)
    dps = await device.status()
    await device.set_switch(True)
    await device.close()

This module never logs a local key, a session key or a decrypted payload.
"""

from __future__ import annotations

from .codec import TuyaCmd, TuyaCodec, TuyaMessage, TuyaRequest, TuyaVersion
from .device import AUTO_DETECT_ORDER, TUYA_LOCAL_PORT, TuyaDevice, TuyaPushStream
from .discovery import (
    TUYA_DISCOVERY_PORTS,
    TUYA_UDP_KEY,
    TuyaDiscovery,
    TuyaDiscoveryListener,
    decode_broadcast,
    discover,
    parse_discovery_packet,
)
from .errors import (
    TuyaClosedError,
    TuyaCryptoError,
    TuyaError,
    TuyaKeyRefusedError,
    TuyaProtocolError,
    TuyaTimeoutError,
    TuyaUnreachableError,
)

__all__ = [
    "AUTO_DETECT_ORDER",
    "TUYA_DISCOVERY_PORTS",
    "TUYA_LOCAL_PORT",
    "TUYA_UDP_KEY",
    "TuyaClosedError",
    "TuyaCmd",
    "TuyaCodec",
    "TuyaCryptoError",
    "TuyaDevice",
    "TuyaDiscovery",
    "TuyaDiscoveryListener",
    "TuyaError",
    "TuyaKeyRefusedError",
    "TuyaMessage",
    "TuyaProtocolError",
    "TuyaPushStream",
    "TuyaRequest",
    "TuyaTimeoutError",
    "TuyaUnreachableError",
    "TuyaVersion",
    "decode_broadcast",
    "discover",
    "parse_discovery_packet",
]
