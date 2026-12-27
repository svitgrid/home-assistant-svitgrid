"""The number of a SmartESS Wi-Fi stick, as the cloud takes it (svitgrid D-4281).

The cloud continues the old inverter when the owner adds the same one again
through the same stick. An Anern is known by the PN of its stick, an Anenji by
its own serial.
"""

from __future__ import annotations

import re

# Printable ASCII without spaces.
_SHAPES = {
    "collectorPn": re.compile(r"[!-~]{18}"),
    "collectorSerial": re.compile(r"[!-~]{1,31}"),
}


def stick_number(field: str, value: object) -> dict[str, str]:
    """`{field: value}` for a request, or empty when the cloud would ignore it.

    `value` comes from a connected stick, never from the stored setup.
    """
    text = value.strip() if isinstance(value, str) else ""
    return {field: text} if _SHAPES[field].fullmatch(text) else {}
