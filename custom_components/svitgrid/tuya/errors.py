"""Errors of the Tuya LAN client.

The caller tells three cases apart. "Key refused" means the device answered,
but the local key or the protocol version does not match: get a fresh key
from the cloud. "Unreachable" and "timeout" mean the device must come back on
the network.
"""

from __future__ import annotations


class TuyaError(Exception):
    """Base class of every Tuya LAN error."""


class TuyaUnreachableError(TuyaError):
    """The TCP connection failed: wrong IP, device off, or another network."""


class TuyaKeyRefusedError(TuyaError):
    """The device accepted TCP, but the handshake failed.

    A checksum, HMAC, GCM tag or session-key step did not match, or the device
    closed the connection or stayed silent. The local key or the protocol
    version is wrong.
    """


class TuyaTimeoutError(TuyaError):
    """The device took too long to answer a command after the handshake."""


class TuyaProtocolError(TuyaError):
    """The bytes are not a Tuya frame or message that this client understands."""


class TuyaClosedError(TuyaError):
    """The connection is closed."""


class TuyaCryptoError(TuyaError):
    """A checksum, padding or GCM tag check failed.

    Code that knows the context maps it to `TuyaKeyRefusedError` or
    `TuyaProtocolError`.
    """
