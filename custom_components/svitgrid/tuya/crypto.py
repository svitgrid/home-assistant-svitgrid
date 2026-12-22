"""Crypto primitives of the Tuya local protocol.

Port of `packages/tuya_local/lib/src/crypto.dart` in the svitgrid monorepo.
"""

from __future__ import annotations

import hashlib
import hmac
import zlib

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import TuyaCryptoError


def md5_of(text: str) -> bytes:
    """Returns the MD5 of an ASCII string, as Tuya derives its fixed keys."""
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).digest()


def hmac_sha256(key: bytes, data: bytes) -> bytes:
    """Returns HMAC-SHA256 of `data` under `key`."""
    return hmac.new(key, data, hashlib.sha256).digest()


def crc32(data: bytes) -> int:
    """Returns CRC-32 (IEEE), the same as zlib."""
    return zlib.crc32(data) & 0xFFFFFFFF


def _pkcs7(data: bytes) -> bytes:
    n = 16 - len(data) % 16
    return data + bytes([n]) * n


def aes_ecb_encrypt(key: bytes, data: bytes, *, pad: bool = True) -> bytes:
    """Encrypts with AES-128-ECB. With `pad`, adds PKCS#7 padding as Tuya does."""
    data = _pkcs7(data) if pad else bytes(data)
    if len(data) % 16:
        raise TuyaCryptoError("ECB input is not a multiple of 16 bytes")
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(data) + enc.finalize()


def aes_ecb_decrypt(key: bytes, data: bytes, *, unpad: bool = True) -> bytes:
    """Decrypts AES-128-ECB. With `unpad`, removes and checks PKCS#7 padding."""
    if not data or len(data) % 16:
        raise TuyaCryptoError(f"ECB input of {len(data)} bytes")
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    out = dec.update(bytes(data)) + dec.finalize()
    if not unpad:
        return out
    n = out[-1]
    if n < 1 or n > 16 or out[-n:] != bytes([n]) * n:
        raise TuyaCryptoError("bad ECB padding")
    return out[:-n]


def aes_gcm_encrypt(key: bytes, iv: bytes, plaintext: bytes, aad: bytes) -> bytes:
    """Encrypts with AES-128-GCM. Returns the ciphertext and its 16-byte tag."""
    return AESGCM(key).encrypt(iv, bytes(plaintext), bytes(aad) or None)


def aes_gcm_decrypt(key: bytes, iv: bytes, ct_and_tag: bytes, aad: bytes) -> bytes:
    """Decrypts a ciphertext followed by its 16-byte tag.

    Raises `TuyaCryptoError` when the tag does not match.
    """
    if len(ct_and_tag) < 16:
        raise TuyaCryptoError("GCM input shorter than its tag")
    try:
        return AESGCM(key).decrypt(iv, bytes(ct_and_tag), bytes(aad) or None)
    except (InvalidTag, ValueError):
        raise TuyaCryptoError("GCM tag mismatch") from None
