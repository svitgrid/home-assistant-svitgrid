"""An inverter that the owner deleted in the app, on a true island (svitgrid D-3743).

With the cloud copy off nothing polls, so the cloud's `remove_inverter` never
arrives. The phone takes the inverter's SmartESS Wi-Fi stick back at once, and a
stick obeys the last call it hears. The answer to the outage schedule, which an
island asks for every 5 minutes, names the inverters that its device still has
(`inverterIds`).

A healthy inverter must never go by mistake. So only an inverter on a Wi-Fi stick
goes, only one that the list named before, and only when two answers in a row,
a poll apart, leave it out. An older API sends no list, which means nothing.

An empty list takes nothing out either. After the last inverter was deleted or
moved to the phone, the device's key is revoked, the answer is 410, and the
sticks go. Only when it was taken off its device, or moved while the device
stayed, does the key stay, with an empty list. That inverter is read here until
the owner takes it out in Home Assistant too.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from . import outage_schedule
from .harvest_config_apply import apply_remove_inverter

_LOGGER = logging.getLogger(__name__)

# A timer can end a moment early.
_EARLY_S = 5
# An older answer is from before the island was offline or had its cloud copy on.
FORGET_S = 3600


def compare(
    state: dict | None, listed: Any, configured: Iterable[str], sticks: Iterable[str], now_s: float
) -> tuple[dict | None, set[str]]:
    """What to remember after this answer, and the inverters to take out.
    `configured`: all inverters of the entry. `sticks`: those read through a stick."""
    configured = set(configured)
    sticks = configured.intersection(sticks)
    if not isinstance(listed, list) or not all(isinstance(i, str) for i in listed):
        return state, set()
    if not configured.intersection(listed):
        return state, set()
    old = state or {}
    named = (sticks & set(old.get("named") or ())) | sticks.intersection(listed)
    missing: dict[str, float] = {}
    gone: set[str] = set()
    # Right after a pairing or an added inverter no answer counts.
    if configured <= set(old.get("configured") or ()):
        for inverter_id in sorted(named.difference(listed)):
            first = (old.get("missing") or {}).get(inverter_id)
            if first is None or not 0 <= now_s - first <= FORGET_S:
                first = now_s
            elif now_s - first >= outage_schedule.FETCH_INTERVAL_S - _EARLY_S:
                gone.add(inverter_id)
                continue
            missing[inverter_id] = first
    return {
        "configured": sorted(configured - gone),
        "named": sorted(named - gone),
        "missing": missing,
    }, gone


async def async_note_answer(
    hass, entry, store, sticks: Iterable[str], body: dict, now_s: float
) -> None:
    """Take out of the entry what the answer `body` shows as deleted. Raises when
    that cannot be saved: nothing is taken out then, and the next answer decides."""
    configured = [inv["inverter_id"] for inv in entry.data.get("inverters") or []]
    old = await store.get_cloud_inverters()
    new, gone = compare(old, body.get("inverterIds"), configured, sticks, now_s)
    if new != old:
        await store.set_cloud_inverters(new)
    if gone:
        _LOGGER.info("Deleted in the app: %s. The Wi-Fi stick is let go", ", ".join(sorted(gone)))
        await apply_remove_inverter(hass, entry, *sorted(gone))
