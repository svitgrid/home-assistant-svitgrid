"""Which inverters owe the cloud their settings after a command (svitgrid D-3743).

The settings-sync loop reports every inverter each 5 minutes. After a command
that changed a setting, the app would show the old value for that long, so the
executor asks here for one report in between. The loop makes it, under the
rules of a regular one.
"""

from __future__ import annotations

import asyncio
import contextlib

# An event writes two or three settings, one command after the other. They get
# one report, this long after the last one.
QUIET_S = 5.0


class SettingsReports:
    def __init__(self, quiet_s: float = QUIET_S) -> None:
        self._quiet_s = quiet_s
        # Inverter to when its report is due, on the clock of the loop.
        self._due: dict[str, float] = {}
        self._asked = asyncio.Event()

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
