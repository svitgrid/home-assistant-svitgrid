"""The executor of an inverter that nothing here may write (svitgrid D-3743)."""

from __future__ import annotations

from typing import Any

from ..eybond_at.pi30_settings import LOCKED
from ..eybond_at.read_now import WritesUnderWay
from .base import BaseExecutor


class LockedExecutor(BaseExecutor):
    """For a model of `CLOSED_MODELS` that is not read as a PI30 inverter
    through its stick, and for an SPI on its stick. Any other executor would take it for another brand."""

    def __init__(self) -> None:
        # A reading on request asks each executor of a stick for this.
        self.writes = WritesUnderWay()

    async def set_battery_charge(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError(LOCKED)

    async def dispatch(
        self,
        command_name: str,
        payload: dict[str, Any],
        *,
        signing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise RuntimeError(LOCKED)
