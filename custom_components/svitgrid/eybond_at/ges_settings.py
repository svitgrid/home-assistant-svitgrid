"""The Anenji GES48120M250-500P settings a host may write (svitgrid D-3840).

Ported from `ges_settings.dart` in the svitgrid monorepo
(`packages/inverter_protocol/lib/src/protocol/eybond_at/`); keep the two in
step. Three rows of the PDF V2.6.3 P04 table, each with a second open source
(quky's ESPHome entities) that agrees on the address and the codes. See
`docs/inverter-research/2026-12-18-anenji-ges-open-evidence.md` in the main
svitgrid repo.

Every other P04 row stays unavailable: 0xA088 (feed-in enable) is write-only
in the PDF, so no read-back can confirm it, and 0xA038 and 0xA039 (the user
password) are never written. The executor writes only the addresses in
`GES_SETTINGS`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .identity import (
    GES_MODEL_CODE,
    GES_PRODUCT_CLASS,
    GES_PROTOCOL_VERSION,
    REG_GES_MODEL,
    REG_GES_PROTOCOL,
)
from .session import TransactionFailed, TransactionRefused, WriteRefused

GES_PLATFORM = "sumry_ges"

# The PDF's exception 09: a user password is set and not unlocked.
GES_EXCEPTION_LOCKED = 0x09


@dataclass(frozen=True)
class GesSetting:
    key: str
    """The setting name every host and the API use."""

    address: int
    """The holding register, read with FC03 and written with FC10."""

    choices: tuple[int, ...] | None = None
    """The codes a host may write. None for a number setting."""

    min: int = 0
    max: int = 0
    step: int = 1
    unit: str = ""

    def accepts(self, value: object) -> bool:
        """Whether `value` is a value a host may write.

        A bool is not a number here, and a fraction is never rounded into a
        code or a wattage.
        """
        if type(value) not in (int, float):
            return False
        if isinstance(value, float) and not value.is_integer():
            return False
        v = int(value)
        if self.choices is not None:
            return v in self.choices
        return self.min <= v <= self.max and (v - self.min) % self.step == 0


# 0xA028, output (load) priority: 0 solar, 1 grid, 2 battery. The PDF's code
# 3 (hybrid) is "invalid for off-grid units", so it is never a target.
GES_OUTPUT_PRIORITY = GesSetting(key="gesOutputPriority", address=0xA028, choices=(0, 1, 2))

# 0xA02E, charger priority: 0 solar first, 1 grid first, 2 hybrid (PV first),
# 3 PV only.
GES_CHARGER_PRIORITY = GesSetting(key="gesChargerPriority", address=0xA02E, choices=(0, 1, 2, 3))

# 0xA089, maximum on-grid active power: 0 to 15000 W in steps of 50.
GES_MAX_ON_GRID_POWER = GesSetting(
    key="gesMaxOnGridPower", address=0xA089, min=0, max=15000, step=50, unit="W"
)

GES_SETTINGS: tuple[GesSetting, ...] = (
    GES_OUTPUT_PRIORITY,
    GES_CHARGER_PRIORITY,
    GES_MAX_ON_GRID_POWER,
)

_BY_KEY = {s.key: s for s in GES_SETTINGS}


def ges_setting_for(key: object) -> GesSetting | None:
    return _BY_KEY.get(key) if isinstance(key, str) else None


def is_manual_ges_write(command: str, payload: dict) -> bool:
    """A GES setting write. Only the signed LAN settings route may dispatch it.

    The cloud poller and a rule action refuse it, as they refuse a manual SMG
    II write (`is_manual_smg_write`). The API refuses a cloud GES write to a
    Home Assistant host with `host_unsupported` too.
    """
    return command == "set_inverter_setting" and ges_setting_for(payload.get("setting")) is not None


def describe_ges_write_refusal(code: int, address: int, value: int) -> str:
    """The `<token>:<sentence>` message for a GES write refusal.

    The GES table differs from the SMG II one: 07 is read-only and 08 is
    "cannot be changed during operation", so the SMG wording of
    `describe_write_exception` is not reused. Tokens are the ones the app
    already maps, plus `writeRefusedLocked`.
    """
    hex_code = f"0x{code:02x}"
    if code == 0x03:
        return (
            f"writeRefusedOutOfRange:the inverter would not accept {value} for "
            f"register {address} (Modbus exception {hex_code})"
        )
    if code == 0x07:
        return (
            f"writeRefusedReadOnly:register {address} is read-only on this "
            f"inverter (Modbus exception {hex_code})"
        )
    if code == 0x08:
        return (
            f"writeRefusedWorkingMode:register {address} cannot be changed "
            f"while the inverter runs (Modbus exception {hex_code})"
        )
    if code == GES_EXCEPTION_LOCKED:
        return (
            "writeRefusedLocked:the inverter is locked by a user password "
            f"(Modbus exception {hex_code})"
        )
    return (
        f"the inverter refused the write of {value} to register {address} "
        f"(Modbus exception {hex_code})"
    )


class GesLink(Protocol):
    async def read_registers(
        self, address: int, count: int, timeout_s: float = 5.0
    ) -> list[int]: ...

    async def write_register(self, address: int, value: int, timeout_s: float = 5.0) -> None: ...


def _refused(message: str) -> dict[str, Any]:
    return {"ok": False, "readBack": None, "message": message}


class GesSettingsExecutor:
    """Reads and writes `GES_SETTINGS` over one collector session.

    Every write validates first, with no bus traffic, then re-reads the
    identity (0xC738 = 45, 10 and 0xC768 = 220), pre-reads the register,
    writes once with FC10 and reads back. The read-back alone confirms the
    change.
    """

    def __init__(self, link: GesLink, *, timeout_s: float = 5.0) -> None:
        self._link = link
        self._timeout_s = timeout_s

    async def read(self) -> dict[str, Any]:
        """`read_inverter_settings` for a GES unit: one 1-word FC03 each."""
        values: dict[str, int] = {}
        for setting in GES_SETTINGS:
            try:
                words = await self._link.read_registers(
                    setting.address, 1, timeout_s=self._timeout_s
                )
            except TransactionRefused as err:
                if err.code == GES_EXCEPTION_LOCKED:
                    return {"ok": True, "platform": GES_PLATFORM, "settings": {}, "locked": True}
                continue
            except (TransactionFailed, TimeoutError):
                # Absent, not zero: the screen shows a dash.
                continue
            if len(words) == 1 and type(words[0]) is int:
                values[setting.key] = words[0]
        return {"ok": True, "platform": GES_PLATFORM, "settings": values}

    async def _identity_holds(self) -> bool:
        """Whether the unit on the link is still the GES48120M250-500P."""
        try:
            model = await self._link.read_registers(REG_GES_MODEL, 2, timeout_s=self._timeout_s)
            version = await self._link.read_registers(
                REG_GES_PROTOCOL, 1, timeout_s=self._timeout_s
            )
        except (TransactionFailed, TimeoutError):
            return False
        return list(model) == [GES_MODEL_CODE, GES_PRODUCT_CLASS] and list(version) == [
            GES_PROTOCOL_VERSION
        ]

    async def write(self, key: object, value: object) -> dict[str, Any]:
        """`set_inverter_setting` for a GES unit."""
        setting = ges_setting_for(key)
        if setting is None:
            return _refused(f'unknown setting "{key}"')
        if not setting.accepts(value):
            return _refused(f"writeRefusedOutOfRange:{key} {value} is outside the permitted values")
        raw = int(value)  # accepts() admits only whole numbers
        if not await self._identity_holds():
            return _refused(
                "identityMismatch:the inverter on this collector is not the GES48120M250-500P"
            )
        address = setting.address
        try:
            current = await self._link.read_registers(address, 1, timeout_s=self._timeout_s)
            if list(current) == [raw]:
                return {
                    "ok": True,
                    "readBack": raw,
                    "message": f"register {address} already holds {raw}",
                }
        except TransactionRefused as err:
            if err.code == GES_EXCEPTION_LOCKED:
                return _refused(describe_ges_write_refusal(err.code, address, raw))
            # Another refusal of the pre-read: the read-back decides.
        except (TransactionFailed, TimeoutError):
            # The read-back decides.
            pass
        try:
            await self._link.write_register(address, raw, timeout_s=self._timeout_s)
        except WriteRefused as err:
            return _refused(describe_ges_write_refusal(err.code, address, raw))
        except (TransactionFailed, TimeoutError):
            # A lost reply is inconclusive. Never resend the write: the
            # read-back below decides.
            pass
        try:
            words = await self._link.read_registers(address, 1, timeout_s=self._timeout_s)
        except (TransactionFailed, TimeoutError) as err:
            return _refused(f"wrote {raw} to register {address} but could not read it back: {err}")
        read_back = words[0] if len(words) == 1 and type(words[0]) is int else None
        if read_back == raw:
            return {"ok": True, "readBack": raw, "message": f"register {address} now holds {raw}"}
        return {
            "ok": False,
            "readBack": read_back,
            "message": f"wrote {raw} to register {address} but it holds {read_back}",
        }
