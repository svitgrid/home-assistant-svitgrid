"""Test vectors shared with the Dart package.

`fixtures/tinytuya_vectors.json` is a byte-for-byte copy of
`packages/tuya_local/test/fixtures/tinytuya_vectors.json` in the svitgrid
monorepo, made from tinytuya 1.22 (MIT) by `tool/gen_tinytuya_vectors.py`.
Python and Dart test the same bytes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

VECTORS: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "tinytuya_vectors.json").read_text()
)


def ascii_bytes(s: str) -> bytes:
    return s.encode("utf-8")
