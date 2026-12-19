"""Identify the device, then choose its register map from what it reports.

**Never choose a register map from a brand or a model name.** Anenji already
ships two different platforms, and inside the SmartESS family the map is
versioned by register 184. A map chosen from a name the user picked during
onboarding would decode a real frame into plausible, wrong numbers.

The identity block is the stable part. Registers 171, 184, and 186 mean the
same thing in every published SMG II map and on our hardware, so they can be
read before any map has been selected.

Measured 2026-08-20 on collector `I20000282044487591`:

    171  device type       0x7803
    184  protocol number   11
    186  serial, 12 regs   "99432604107106"
    626  firmware, 8 regs  "7803_A6260126v1"

Register 171 is the firmware prefix as packed binary-coded decimal -- `0x7803`
renders as the four digits that open the firmware string. That correspondence
is what makes it trustworthy as an identifier rather than a coincidence.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .modbus_rtu import words_to_ascii
from .register_map import PLATFORMS, SUMRY_GES_12KW, OutputMode, RegisterMap
from .session import TransactionFailed, TransactionRefused

_LOGGER = logging.getLogger(__name__)

REG_DEVICE_TYPE = 171
REG_PROTOCOL = 184
REG_SERIAL = 186
SERIAL_REGISTERS = 12
REG_FIRMWARE = 626
FIRMWARE_REGISTERS = 8

# The Sumry/GES identity (svitgrid D-3840): model code and product class at
# 0xC738-0xC739, protocol version at 0xC768, product serial at 0xC746 (30
# registers, ASCII). V2.6.3 protocol, pages 14-15.
REG_GES_MODEL = 0xC738
REG_GES_PROTOCOL = 0xC768
REG_GES_SERIAL = 0xC746
GES_SERIAL_REGISTERS = 30

# The only identity bound to SUMRY_GES_12KW: the GES48120M250-500P owner's
# words in ha-eybond-local issue #49. Each must match.
GES_MODEL_CODE = 45
GES_PRODUCT_CLASS = 10
GES_PROTOCOL_VERSION = 220


class EybondPlatform(Enum):
    """Which register map family identified the device."""

    SMG_II = "smg_ii"
    """EASUN/ISolar SMG II: register 184 selects the map."""

    SUMRY_GES = "sumry_ges"
    """Sumry/GES 0x7530 map: the 0xC738 and 0xC768 identity selects it."""


class UnknownPlatform(Exception):
    """The device reports a protocol number we have never measured."""


class ReadsRegisters(Protocol):
    async def read_registers(
        self, address: int, count: int, timeout_s: float = 5.0
    ) -> list[int]: ...


@dataclass(frozen=True)
class DeviceIdentity:
    # Register 184 on SMG II. The raw 0xC768 protocol version on Sumry/GES.
    protocol_number: int
    # Register 171 on SMG II. The 0xC738 model code on Sumry/GES.
    device_type: int
    serial: str
    firmware: str
    # How this unit is wired in -- standalone, one of a parallel bank, or one
    # phase of three. Read from the device rather than configured, so a
    # rewire is picked up without anyone editing anything.
    output_mode: OutputMode = OutputMode.UNKNOWN
    # Which family's identity this is. A Sumry/GES protocol number is not a
    # register-184 number, so nothing keyed by 184 may read it.
    platform: EybondPlatform = EybondPlatform.SMG_II

    @property
    def is_sumry_ges(self) -> bool:
        return self.platform is EybondPlatform.SUMRY_GES


async def identify(link: ReadsRegisters, *, serial_retry_pause_s: float = 1.0) -> DeviceIdentity:
    """Read the identity block. Only the firmware string is optional.

    The serial can read blank in a collector's first session, so a blank one
    is read twice more (svitgrid D-2826).
    """
    try:
        device_type = (await link.read_registers(REG_DEVICE_TYPE, 1))[0]
    except TransactionRefused:
        # A unit on the Sumry/GES map refuses 171 with exception 02. Only a
        # refusal is tried there: a timeout says nothing about the map.
        ges = await _identify_sumry_ges(link, serial_retry_pause_s)
        if ges is None:
            raise
        return ges
    protocol_number = (await link.read_registers(REG_PROTOCOL, 1))[0]
    serial = words_to_ascii(await link.read_registers(REG_SERIAL, SERIAL_REGISTERS))
    for _ in range(2):
        if serial:
            break
        await asyncio.sleep(serial_retry_pause_s)
        serial = words_to_ascii(await link.read_registers(REG_SERIAL, SERIAL_REGISTERS))

    # Corroboration, not identification: the protocol number selects the map.
    # A device that does not carry the string is still fully identified.
    firmware = ""
    try:
        firmware = words_to_ascii(await link.read_registers(REG_FIRMWARE, FIRMWARE_REGISTERS))
    except Exception as err:  # noqa: BLE001 - best effort by design
        _LOGGER.debug("firmware string unavailable: %s", err)

    # The output-mode register is protocol-version specific (300 on protocol
    # 11, documented at 600 on protocols 3-6), so it is read from the MAP --
    # which means it can only be read once the protocol number is known.
    output_mode = OutputMode.UNKNOWN
    register_map = PLATFORMS.get(protocol_number)
    if register_map is not None and register_map.topology_register is not None:
        try:
            raw = await link.read_registers(register_map.topology_register, 1)
            output_mode = OutputMode.from_raw(raw[0])
        except Exception as err:  # noqa: BLE001 - best effort, like firmware
            _LOGGER.debug("output mode unavailable: %s", err)

    identity = DeviceIdentity(
        protocol_number=protocol_number,
        device_type=device_type,
        serial=serial,
        firmware=firmware,
        output_mode=output_mode,
    )
    if firmware and f"{device_type:04x}" != firmware[:4]:
        # Not fatal, but worth surfacing: on every unit measured so far these
        # agree, so a mismatch means one of the two assumptions is wrong.
        _LOGGER.warning(
            "device type 0x%04x does not match firmware prefix %r",
            device_type,
            firmware[:4],
        )
    return identity


async def _identify_sumry_ges(
    link: ReadsRegisters, serial_retry_pause_s: float
) -> DeviceIdentity | None:
    """Read the Sumry/GES identity, or None when it is not the GES48120M250-500P's.

    A failed identity read also returns None, so the caller reports the
    original refusal at 171. The serial can read blank, so a blank one is
    read twice more, as on SMG II.
    """
    try:
        model = await link.read_registers(REG_GES_MODEL, 2)
        version = await link.read_registers(REG_GES_PROTOCOL, 1)
    except TransactionFailed as err:
        _LOGGER.debug("no Sumry/GES identity: %s", err)
        return None
    if list(model) != [GES_MODEL_CODE, GES_PRODUCT_CLASS] or list(version) != [
        GES_PROTOCOL_VERSION
    ]:
        _LOGGER.debug("0xC738 identity %s / %s is not the GES48120M250-500P", model, version)
        return None

    async def read_serial() -> str:
        words = await link.read_registers(REG_GES_SERIAL, GES_SERIAL_REGISTERS)
        return words_to_ascii(words).strip()

    serial = await read_serial()
    for _ in range(2):
        if serial:
            break
        await asyncio.sleep(serial_retry_pause_s)
        serial = await read_serial()
    return DeviceIdentity(
        protocol_number=GES_PROTOCOL_VERSION,
        device_type=GES_MODEL_CODE,
        serial=serial,
        firmware="",
        platform=EybondPlatform.SUMRY_GES,
    )


def resolve_map(identity: DeviceIdentity) -> RegisterMap:
    """Select the register map, or refuse.

    Refusing is deliberate. Decoding an unmeasured protocol with the wrong map
    yields readings that look real, and nothing downstream can tell.

    A Sumry/GES identity never looks its protocol up as a register-184 number,
    and an SMG II unit that reports 220 at 184 gets no map.
    """
    if identity.is_sumry_ges:
        if (
            identity.device_type == GES_MODEL_CODE
            and identity.protocol_number == GES_PROTOCOL_VERSION
        ):
            return SUMRY_GES_12KW
        raise UnknownPlatform(
            f"unrecognised Sumry/GES identity: model {identity.device_type}, "
            f"protocol {identity.protocol_number}, serial {identity.serial!r}."
        )
    register_map = PLATFORMS.get(identity.protocol_number)
    if register_map is None:
        raise UnknownPlatform(
            f"unrecognised protocol number {identity.protocol_number} "
            f"(device type 0x{identity.device_type:04x}, serial {identity.serial!r}). "
            f"Known: {sorted(PLATFORMS)}. Capture this device before decoding it."
        )
    return register_map
