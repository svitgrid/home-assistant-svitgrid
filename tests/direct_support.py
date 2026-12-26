"""Helpers for the tests of direct commands: the server's side of the message
format, and the messages that the real server signed."""

from __future__ import annotations

import base64
import json
import pathlib
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from custom_components.svitgrid.direct_message import LABEL
from custom_components.svitgrid.signing import compute_key_id, generate_keypair

_HEADER = pathlib.Path(__file__).parent / "fixtures" / "direct_command_vectors.h"
VECTORS: dict[str, str] = {
    name: json.loads(f'"{text}"')
    for name, text in re.findall(r'DCV_(\w+)\[\] = "(.*)";', _HEADER.read_text(encoding="utf-8"))
}
NOW_MS = 1_798_200_000_000

SERVER_PRIV, SERVER_PUB = generate_keypair()
DEVICE = "device-1"
STATION = "station-1"
TOKEN = {
    "stationId": STATION,
    "keys": [{"keyId": compute_key_id(SERVER_PUB), "publicKeyHex": SERVER_PUB}],
}


def seal(body: dict | str) -> bytes:
    """As `seal` in services/direct-commands/message.ts."""
    raw = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode()
    der = SERVER_PRIV.sign(LABEL + b"\n" + raw, ec.ECDSA(hashes.SHA256()))
    return b"\n".join([LABEL, compute_key_id(SERVER_PUB).encode(), base64.b64encode(der), raw])


def command_message(command: dict, now_ms: int, /, **over) -> bytes:
    beside = {k: command[k] for k in ("order", "attempt") if k in command}
    return seal(
        {
            "type": "command",
            "boardId": DEVICE,
            "stationId": STATION,
            "issuedAtMs": now_ms,
            "expiresAtMs": now_ms + 30_000,
            **beside,
            "command": command,
            **over,
        }
    )


def stored_message(command_id: str, now_ms: int) -> bytes:
    return seal(
        {
            "type": "stored",
            "boardId": DEVICE,
            "stationId": STATION,
            "issuedAtMs": now_ms,
            "expiresAtMs": now_ms + 30_000,
            "id": command_id,
        }
    )
