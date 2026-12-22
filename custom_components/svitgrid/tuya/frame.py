"""Tuya frame layouts: 0x000055AA (3.1 to 3.4) and 0x00006699 (3.5).

Port of `packages/tuya_local/lib/src/frame.dart` in the svitgrid monorepo.
The layouts follow tinytuya (MIT) `core/message_helper.py` and TuyaOpen
(Apache-2.0) `lpv35` framing.
"""

from __future__ import annotations

import hmac
import struct
from dataclasses import dataclass

from .crypto import aes_gcm_decrypt, aes_gcm_encrypt, crc32, hmac_sha256
from .errors import TuyaCryptoError, TuyaProtocolError

PREFIX_55AA = 0x000055AA
SUFFIX_55AA = 0x0000AA55
PREFIX_6699 = 0x00006699
SUFFIX_6699 = 0x00009966

# Largest payload accepted, to catch a desynchronized stream.
MAX_FRAME_LENGTH = 0x10000

_PREFIXES = (b"\x00\x00\x55\xaa", b"\x00\x00\x66\x99")


class MissingKeyError(ValueError):
    """A 6699 frame arrived where no key was given (a 55AA connection)."""


@dataclass(frozen=True, slots=True)
class TuyaFrame:
    """One frame, after the checksum check and, for 6699, GCM decryption.

    `payload` is still encrypted for 55AA frames: the protocol version decides
    how. `retcode` is set only when the frame carries one (device to client).
    """

    seq: int
    cmd: int
    payload: bytes
    retcode: int | None = None
    is_6699: bool = False


def _u32(v: int) -> bytes:
    return struct.pack(">I", v)


def _read_u32(b: bytes, o: int) -> int:
    return struct.unpack_from(">I", b, o)[0]


def encode_55aa(
    *,
    seq: int,
    cmd: int,
    payload: bytes,
    hmac_key: bytes | None = None,
    retcode: int | None = None,
) -> bytes:
    """Builds a 55AA frame.

    With `hmac_key`, the trailer is HMAC-SHA256 (3.4). Without it, the trailer
    is CRC-32 (3.1 to 3.3, discovery).
    """
    check_len = 4 if hmac_key is None else 32
    body = (b"" if retcode is None else _u32(retcode)) + bytes(payload)
    head = _u32(PREFIX_55AA) + _u32(seq) + _u32(cmd) + _u32(len(body) + check_len + 4) + body
    check = _u32(crc32(head)) if hmac_key is None else hmac_sha256(hmac_key, head)
    return head + check + _u32(SUFFIX_55AA)


def encode_6699(
    *,
    seq: int,
    cmd: int,
    payload: bytes,
    key: bytes,
    iv: bytes,
    retcode: int | None = None,
) -> bytes:
    """Builds a 6699 frame.

    AES-128-GCM encrypts `retcode` (if any) and `payload`. The 14 header bytes
    after the prefix are the additional data.
    """
    if len(iv) != 12:
        raise ValueError("6699 IV must be 12 bytes")
    plain = (b"" if retcode is None else _u32(retcode)) + bytes(payload)
    header = b"\x00\x00" + _u32(seq) + _u32(cmd) + _u32(12 + len(plain) + 16)
    ct = aes_gcm_encrypt(key, iv, plain, header)
    return _u32(PREFIX_6699) + header + iv + ct + _u32(SUFFIX_6699)


def find_frame_prefix(buf: bytes, start: int = 0) -> int:
    """Returns the offset of the first 55AA or 6699 prefix, or -1."""
    found = [i for i in (buf.find(p, start) for p in _PREFIXES) if i >= 0]
    return min(found) if found else -1


def decode_frame(
    buf: bytes, *, key: bytes | None = None, has_retcode: bool = False
) -> tuple[TuyaFrame, int] | None:
    """Decodes the frame at the start of `buf`.

    Returns the frame and the number of bytes it used, or None when `buf`
    holds only part of it.

    `key` is the HMAC key of a 3.4 55AA frame (None means CRC-32) or the GCM
    key of a 6699 frame. With `has_retcode`, the 4 bytes after the header
    (55AA) or at the start of the plaintext (6699) are the device's return
    code.

    Raises `TuyaCryptoError` when the checksum, HMAC or tag is wrong,
    `TuyaProtocolError` when the bytes are not a frame, and `MissingKeyError`
    for a 6699 frame without a key.
    """
    if len(buf) < 16:
        return None
    prefix = _read_u32(buf, 0)
    if prefix == PREFIX_55AA:
        length = _read_u32(buf, 12)
        if length > MAX_FRAME_LENGTH:
            raise TuyaProtocolError(f"frame length {length}")
        total = 16 + length
        if len(buf) < total:
            return None
        check_len = 4 if key is None else 32
        rc = 4 if has_retcode else 0
        if length < rc + check_len + 4:
            raise TuyaProtocolError(f"55AA frame too short ({length})")
        check_at = total - 4 - check_len
        signed = bytes(buf[:check_at])
        got = bytes(buf[check_at : check_at + check_len])
        want = _u32(crc32(signed)) if key is None else hmac_sha256(key, signed)
        if not hmac.compare_digest(got, want):
            raise TuyaCryptoError("CRC mismatch" if key is None else "HMAC mismatch")
        if _read_u32(buf, total - 4) != SUFFIX_55AA:
            raise TuyaProtocolError("55AA suffix missing")
        frame = TuyaFrame(
            seq=_read_u32(buf, 4),
            cmd=_read_u32(buf, 8),
            retcode=_read_u32(buf, 16) if has_retcode else None,
            payload=bytes(buf[16 + rc : check_at]),
        )
        return frame, total
    if prefix == PREFIX_6699:
        if len(buf) < 18:
            return None
        length = _read_u32(buf, 14)
        if length > MAX_FRAME_LENGTH:
            raise TuyaProtocolError(f"frame length {length}")
        if length < 28:
            raise TuyaProtocolError(f"6699 frame too short ({length})")
        total = 18 + length + 4
        if len(buf) < total:
            return None
        if _read_u32(buf, total - 4) != SUFFIX_6699:
            raise TuyaProtocolError("6699 suffix missing")
        if key is None:
            raise MissingKeyError("6699 frames need a key")
        iv = bytes(buf[18:30])
        plain = aes_gcm_decrypt(key, iv, bytes(buf[30 : 18 + length]), bytes(buf[4:18]))
        retcode = None
        if has_retcode:
            if len(plain) < 4:
                raise TuyaProtocolError("6699 frame lacks a return code")
            retcode = _read_u32(plain, 0)
            plain = plain[4:]
        frame = TuyaFrame(
            seq=_read_u32(buf, 6),
            cmd=_read_u32(buf, 10),
            retcode=retcode,
            payload=plain,
            is_6699=True,
        )
        return frame, total
    raise TuyaProtocolError(f"no frame prefix (0x{prefix:08x})")
