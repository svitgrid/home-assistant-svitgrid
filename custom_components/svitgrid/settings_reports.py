"""Which inverters owe the cloud their settings after a command (svitgrid D-3743).

The settings-sync loop reports every inverter each 5 minutes. After a command
that changed a setting, the app would show the old value for that long, so the
executor asks here for one report in between. The loop makes it, under the
rules of a regular one.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

# An event writes two or three settings, one command after the other. They get
# one report, this long after the last one.
QUIET_S = 5.0

# Only settings in the normal Deye sweep can provide a later reading.
_CHECKED = {
    "grid_charge_current",
    "grid_charge_master",
    "grid_charge_toggle",
    "work_mode",
    "energy_pattern",
    "solar_sell",
    "peak_shaving",
}


class SettingsReports:
    def __init__(self, quiet_s: float = QUIET_S, *, now_ms=None) -> None:
        self._quiet_s = quiet_s
        # Inverter to when its report is due, on the clock of the loop.
        self._due: dict[str, float] = {}
        self._asked = asyncio.Event()
        self._now_ms = now_ms or (lambda: time.time_ns() // 1_000_000)
        self._checks: dict[str, dict[str, list[int]]] = {}

    def note_write(self, inverter_id: str, command: str) -> None:
        """Let an existing sweep through the upload gate. Never wake the reader."""
        verb, _, field = command.partition("_")
        if verb not in ("set", "restore") or field not in _CHECKED:
            return
        now = self._now_ms()
        self._checks.setdefault(inverter_id, {})[field] = [now + 60000, now + 600000]

    def check_due(self, inverter_id: str, chunks: list[list[int]]) -> bool:
        return any(
            due <= measured <= due + 30000
            for times in self._checks.get(inverter_id, {}).values()
            for due in times
            for _, measured in chunks
        )

    def uploaded(self, inverter_id: str, first_ms: int) -> None:
        """Keep a check if part of this sweep preceded its deadline."""
        checks = self._checks.get(inverter_id, {})
        for field in list(checks):
            remaining = [due for due in checks[field] if due > first_ms]
            if remaining:
                checks[field] = remaining
            else:
                del checks[field]
        if not checks:
            self._checks.pop(inverter_id, None)

    def ask(self, inverter_id: str) -> None:
        """A command on this inverter ended. Waits for nothing."""
        self._due[inverter_id] = asyncio.get_running_loop().time() + self._quiet_s
        self._asked.set()

    async def next_due(self) -> str:
        """The next inverter to report, once its commands have been quiet."""
        while True:
            wait_s = None
            if self._due:
                inverter_id = min(self._due, key=self._due.__getitem__)
                wait_s = self._due[inverter_id] - asyncio.get_running_loop().time()
                if wait_s <= 0:
                    del self._due[inverter_id]
                    return inverter_id
            self._asked.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(wait_s):
                    await self._asked.wait()
