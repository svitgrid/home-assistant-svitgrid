"""Messages of one Tuya TCP connection: framing, encryption, session keys.

Port of `packages/tuya_local/lib/src/codec.dart` in the svitgrid monorepo,
which follows tinytuya (MIT) `XenonDevice._encode_message`,
`_decode_payload` and `_negotiate_session_key*`.
"""

from __future__ import annotations

import hmac
import json
import os
import time
from collections.abc import Callable
from enum import StrEnum
from functools import cached_property
from typing import Any

from .crypto import aes_ecb_decrypt, aes_ecb_encrypt, aes_gcm_encrypt, hmac_sha256
from .errors import TuyaCryptoError, TuyaKeyRefusedError, TuyaProtocolError
from .frame import (
    MissingKeyError,
    TuyaFrame,
    decode_frame,
    encode_55aa,
    encode_6699,
    find_frame_prefix,
)


class TuyaVersion(StrEnum):
    """The local protocol versions this client speaks."""

    V33 = "3.3"
    V34 = "3.4"
    V35 = "3.5"

    @property
    def header(self) -> bytes:
        """Returns the 15-byte version header: "3.x" and 12 zero bytes."""
        return self.value.encode("ascii") + bytes(12)


class TuyaCmd:
    """Tuya command numbers (tinytuya `command_types.py`, MIT)."""

    AP_CONFIG = 0x01
    SESS_KEY_NEG_START = 0x03
    SESS_KEY_NEG_RESP = 0x04
    SESS_KEY_NEG_FINISH = 0x05
    CONTROL = 0x07
    STATUS = 0x08
    HEART_BEAT = 0x09
    DP_QUERY = 0x0A
    CONTROL_NEW = 0x0D
    DP_QUERY_NEW = 0x10
    UPDATE_DPS = 0x12
    UDP_NEW = 0x13
    AP_CONFIG_NEW = 0x14
    LAN_EXT_STREAM = 0x40

    # Commands sent without the version header (tinytuya
    # `NO_PROTOCOL_HEADER_CMDS`).
    NO_HEADER = frozenset(
        {
            DP_QUERY,
            DP_QUERY_NEW,
            UPDATE_DPS,
            HEART_BEAT,
            SESS_KEY_NEG_START,
            SESS_KEY_NEG_RESP,
            SESS_KEY_NEG_FINISH,
            LAN_EXT_STREAM,
        }
    )

    NEGOTIATION = frozenset({SESS_KEY_NEG_START, SESS_KEY_NEG_RESP, SESS_KEY_NEG_FINISH})


def _json(o: Any) -> bytes:
    # Compact, in insertion order, as Dart's jsonEncode writes it.
    return json.dumps(o, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _now() -> int:
    return int(time.time())


class TuyaRequest:
    """A command and its JSON payload, before framing."""

    __slots__ = ("cmd", "payload")

    def __init__(self, cmd: int, payload: bytes) -> None:
        self.cmd = cmd
        self.payload = payload

    @classmethod
    def query(cls, version: TuyaVersion, device_id: str, *, t: int | None = None) -> TuyaRequest:
        """Asks for all data points. 3.4 and 3.5 use DP_QUERY_NEW with `{}`."""
        if version == TuyaVersion.V33:
            ts = str(_now() if t is None else t)
            body = {"gwId": device_id, "devId": device_id, "uid": device_id, "t": ts}
            return cls(TuyaCmd.DP_QUERY, _json(body))
        return cls(TuyaCmd.DP_QUERY_NEW, _json({}))

    @classmethod
    def control(
        cls,
        version: TuyaVersion,
        device_id: str,
        dps: dict[str, Any],
        *,
        t: int | None = None,
    ) -> TuyaRequest:
        """Sets data points. 3.4 and 3.5 use CONTROL_NEW with `protocol: 5`."""
        ts = _now() if t is None else t
        if version == TuyaVersion.V33:
            body = {"devId": device_id, "uid": device_id, "t": str(ts), "dps": dps}
            return cls(TuyaCmd.CONTROL, _json(body))
        return cls(TuyaCmd.CONTROL_NEW, _json({"protocol": 5, "t": ts, "data": {"dps": dps}}))

    @classmethod
    def heartbeat(cls, device_id: str) -> TuyaRequest:
        """Keeps the connection open."""
        return cls(TuyaCmd.HEART_BEAT, _json({"gwId": device_id, "devId": device_id}))


class TuyaMessage:
    """A decoded and decrypted message."""

    def __init__(self, *, seq: int, cmd: int, payload: bytes, retcode: int | None = None):
        self.seq = seq
        self.cmd = cmd
        self.retcode = retcode
        # Plaintext, without the version header.
        self.payload = payload

    @cached_property
    def json(self) -> dict[str, Any] | None:
        """Returns the payload as a JSON object, or None if it is empty or not JSON."""
        if not self.payload:
            return None
        try:
            o = json.loads(self.payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return o if isinstance(o, dict) else None

    @property
    def dps(self) -> dict[str, Any] | None:
        """Returns data points from `dps` or `data.dps` (3.4 and 3.5 pushes)."""
        j = self.json
        if j is None:
            return None
        d = j.get("dps")
        if d is None and isinstance(j.get("data"), dict):
            d = j["data"].get("dps")
        return d if isinstance(d, dict) else None

    def __repr__(self) -> str:
        # The payload stays out: it can hold device data.
        return f"TuyaMessage(seq={self.seq}, cmd={self.cmd}, retcode={self.retcode})"


class TuyaCodec:
    """Frames, encrypts and decodes the messages of one TCP connection.

    Also runs the 3.4 and 3.5 session-key negotiation. With `device_side`,
    it plays the device: it adds return codes and answers the negotiation.
    The test fake uses that side.
    """

    def __init__(
        self,
        *,
        version: TuyaVersion,
        local_key: bytes,
        device_side: bool = False,
        random: Callable[[int], bytes] | None = None,
    ) -> None:
        if len(local_key) != 16:
            raise ValueError("the local key must be 16 bytes")
        self.version = TuyaVersion(version)
        self._local_key = bytes(local_key)
        self.device_side = device_side
        self._random = random or os.urandom
        # The negotiated key (3.4 and 3.5). None until negotiation ends.
        self.session_key: bytes | None = None
        self._seq = 1
        self._pending = b""
        self._local_nonce: bytes | None = None
        self._remote_nonce: bytes | None = None

    def __repr__(self) -> str:
        # Keys stay out of the representation.
        return f"TuyaCodec(version={self.version}, device_side={self.device_side})"

    @property
    def _key(self) -> bytes:
        return self.session_key or self._local_key

    def encode(self, cmd: int, payload: bytes, *, seq: int | None = None) -> bytes:
        """Frames `payload` for `cmd`."""
        if seq is None:
            seq = self._seq
            self._seq += 1
        rc = 0 if self.device_side else None
        header = b"" if cmd in TuyaCmd.NO_HEADER else self.version.header
        payload = bytes(payload)
        if self.version == TuyaVersion.V33:
            if not payload and self.device_side:
                body = b""
            else:
                body = aes_ecb_encrypt(self._local_key, payload)
            return encode_55aa(seq=seq, cmd=cmd, retcode=rc, payload=header + body)
        if self.version == TuyaVersion.V34:
            plain = header + payload
            body = b"" if not plain and self.device_side else aes_ecb_encrypt(self._key, plain)
            return encode_55aa(seq=seq, cmd=cmd, retcode=rc, payload=body, hmac_key=self._key)
        return encode_6699(
            seq=seq,
            cmd=cmd,
            retcode=rc,
            payload=header + payload,
            key=self._key,
            iv=self._random(12),
        )

    def feed(self, data: bytes) -> list[TuyaMessage]:
        """Adds received bytes and returns the messages they complete.

        Decoding stops after a session-key message, because the frames behind
        it may use the new key: handle it, then call `feed(b"")` for the rest.

        Raises `TuyaKeyRefusedError` when a checksum, HMAC, tag or decryption
        fails, and `TuyaProtocolError` for bytes that are not Tuya frames.
        """
        self._pending += bytes(data)
        out: list[TuyaMessage] = []
        while True:
            at = find_frame_prefix(self._pending)
            if at < 0:
                # Keep 3 bytes: they may start a prefix.
                self._pending = self._pending[-3:]
                return out
            if at > 0:
                self._pending = self._pending[at:]
            try:
                decoded = decode_frame(
                    self._pending,
                    key=None if self.version == TuyaVersion.V33 else self._key,
                    has_retcode=not self.device_side,
                )
            except TuyaCryptoError as err:
                self._pending = b""
                raise TuyaKeyRefusedError(f"{self.version}: {err}") from None
            except MissingKeyError:
                self._pending = b""
                raise TuyaKeyRefusedError(
                    f"{self.version}: got a 6699 frame on a 55AA connection"
                ) from None
            if decoded is None:
                return out
            frame, length = decoded
            self._pending = self._pending[length:]
            out.append(
                TuyaMessage(
                    seq=frame.seq,
                    cmd=frame.cmd,
                    retcode=frame.retcode,
                    payload=self._decrypt(frame),
                )
            )
            if frame.cmd in TuyaCmd.NEGOTIATION:
                return out

    def _decrypt(self, frame: TuyaFrame) -> bytes:
        p = frame.payload
        try:
            if self.version == TuyaVersion.V33:
                p = self._strip_header(p)
                if not p or p[0] == 0x7B:  # "{": plain JSON.
                    return p
                p = aes_ecb_decrypt(self._local_key, p)
                p.decode("utf-8")  # Wrong-key output is almost never UTF-8.
                return p
            if self.version == TuyaVersion.V34:
                if not p:
                    return p
                return self._strip_header(aes_ecb_decrypt(self._key, p))
            return self._strip_header(p)
        except TuyaCryptoError as err:
            raise TuyaKeyRefusedError(f"{self.version}: {err}") from None
        except UnicodeDecodeError:
            raise TuyaKeyRefusedError(
                f"{self.version}: payload is not text after decryption"
            ) from None

    def _strip_header(self, p: bytes) -> bytes:
        h = self.version.header
        if len(p) >= len(h) and p[:3] == h[:3]:
            return p[len(h) :]
        return p

    def _require_negotiation(self) -> None:
        if self.version == TuyaVersion.V33:
            raise RuntimeError("3.3 has no session-key negotiation")

    def negotiation_start(self, local_nonce: bytes, *, seq: int | None = None) -> bytes:
        """Client step 1: SESS_KEY_NEG_START with a 16-byte random nonce."""
        self._require_negotiation()
        self.session_key = None
        self._local_nonce = bytes(local_nonce)
        return self.encode(TuyaCmd.SESS_KEY_NEG_START, local_nonce, seq=seq)

    def negotiation_finish(self, resp: TuyaMessage, *, seq: int | None = None) -> bytes:
        """Client step 3: checks the device's answer and returns SESS_KEY_NEG_FINISH.

        Then switches this codec to the session key.
        """
        self._require_negotiation()
        ln = self._local_nonce
        if ln is None:
            raise RuntimeError("negotiation_start was not called")
        if resp.cmd != TuyaCmd.SESS_KEY_NEG_RESP:
            raise TuyaProtocolError(f"expected SESS_KEY_NEG_RESP, got command {resp.cmd}")
        p = resp.payload
        if len(p) < 48:
            raise TuyaKeyRefusedError(f"negotiation answer of {len(p)} bytes")
        remote = p[:16]
        if not hmac.compare_digest(p[16:48], hmac_sha256(self._local_key, ln)):
            raise TuyaKeyRefusedError("the device proved a different local key")
        frame = self.encode(
            TuyaCmd.SESS_KEY_NEG_FINISH, hmac_sha256(self._local_key, remote), seq=seq
        )
        self.session_key = self._derive(ln, remote)
        return frame

    def negotiation_respond(
        self, start: TuyaMessage, remote_nonce: bytes, *, seq: int | None = None
    ) -> bytes:
        """Device step 2: answers SESS_KEY_NEG_START."""
        self._require_negotiation()
        if start.cmd != TuyaCmd.SESS_KEY_NEG_START or len(start.payload) < 16:
            raise TuyaProtocolError("expected SESS_KEY_NEG_START")
        self._local_nonce = start.payload[:16]
        self._remote_nonce = bytes(remote_nonce)
        return self.encode(
            TuyaCmd.SESS_KEY_NEG_RESP,
            self._remote_nonce + hmac_sha256(self._local_key, self._local_nonce),
            seq=seq,
        )

    def negotiation_complete(self, finish: TuyaMessage) -> None:
        """Device step 4: checks SESS_KEY_NEG_FINISH and switches to the session key."""
        self._require_negotiation()
        ln, rn = self._local_nonce, self._remote_nonce
        if ln is None or rn is None:
            raise RuntimeError("negotiation_respond was not called")
        if finish.cmd != TuyaCmd.SESS_KEY_NEG_FINISH or not hmac.compare_digest(
            finish.payload, hmac_sha256(self._local_key, rn)
        ):
            raise TuyaKeyRefusedError("bad SESS_KEY_NEG_FINISH")
        self.session_key = self._derive(ln, rn)

    def _derive(self, local: bytes, remote: bytes) -> bytes:
        x = bytes(a ^ b for a, b in zip(local[:16], remote[:16], strict=True))
        if self.version == TuyaVersion.V34:
            return aes_ecb_encrypt(self._local_key, x, pad=False)
        return aes_gcm_encrypt(self._local_key, local[:12], x, b"")[:16]
