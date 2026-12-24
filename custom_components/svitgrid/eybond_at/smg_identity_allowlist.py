"""Which SmartESS settings may be written on which inverter identity (svitgrid D-4266).

`smg_identity_allowlist.json` beside this file is a verbatim copy of
`packages/inverter_protocol/smg-identity-allowlist.json` in the svitgrid
repository. The phone harvester, the API and the S3 read the same file, so
every host opens the same keys on the same inverters. The file's `note`
explains each field and how to add a firmware.

An identity is the protocol number at register 184, the device type at 171
and the firmware text at 626-633. Only protocols 1, 2 and 11 are listed:
protocols 3 to 6 gate on the protocol number alone.

The table decides only the identity and the words a key may hold. The
catalogue bounds and every other host rule (battery type, relations,
standby) still apply, and every write path re-reads the identity before it
writes, writes one word and lets the read-back decide.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

# The evidence levels that open a key. A key at READ, REJECT or NONE is
# recorded but stays closed.
OPEN_LEVELS = frozenset({"W+R", "W+R(blanket)", "CLOUD", "VENDOR", "BENCH"})


def _is_int(value: object) -> bool:
    return type(value) is int


@dataclass(frozen=True)
class AllowedKey:
    """One key an identity lists, with the raw words a write may use."""

    key: str
    address: int
    level: str
    # The only raw words a write may set and the current word must hold.
    codes: tuple[int, ...] | None
    # Inclusive raw bounds when `codes` is None. Both None: the catalogue's
    # own bounds alone apply.
    min: int | None
    max: int | None
    # Inclusive raw bounds per nominal pack voltage. A pack it does not name
    # is refused. None: no pack rule here.
    packs: dict[int, tuple[int, int]] | None
    evidence: str

    @property
    def is_open(self) -> bool:
        return self.level in OPEN_LEVELS

    @property
    def limits(self) -> bool:
        """Whether the key limits the words at all."""
        return not (self.codes is None and self.min is None and self.max is None and not self.packs)

    def accepts(self, raw: object, *, pack: int | None = None) -> bool:
        """Whether `raw` is a word this identity allows for the key on a
        `pack` V battery. A None `pack` skips the pack rule."""
        if not _is_int(raw):
            return False
        if self.codes is not None and raw not in self.codes:
            return False
        if self.min is not None and raw < self.min:
            return False
        if self.max is not None and raw > self.max:
            return False
        if self.packs is not None and pack is not None:
            bounds = self.packs.get(pack)
            if bounds is None or not bounds[0] <= raw <= bounds[1]:
                return False
        return True


@dataclass(frozen=True)
class AllowedIdentity:
    """One identity and the keys it opens."""

    id: str
    protocol: int
    # None matches any device type, an unread one included, except
    # `except_device_types`.
    device_types: tuple[int, ...] | None
    except_device_types: tuple[int, ...]
    # None matches any build.
    firmware: str | None
    # The keys this identity does not list are refused as no_public_source.
    no_public_source: bool
    evidence: str
    keys: tuple[AllowedKey, ...]

    def matches(self, protocol: object, device_type: object, firmware: object) -> bool:
        if not _is_int(protocol) or protocol != self.protocol:
            return False
        if device_type is not None and not _is_int(device_type):
            return False
        if self.device_types is None:
            if device_type in self.except_device_types:
                return False
        elif device_type is None or device_type not in self.device_types:
            return False
        return self.firmware is None or (type(firmware) is str and firmware == self.firmware)

    def key(self, key: object) -> AllowedKey | None:
        return next((k for k in self.keys if k.key == key), None)


def _load(path: Path) -> tuple[AllowedIdentity, ...]:
    data = json.loads(path.read_text())
    if data.get("schemaVersion") != 1:
        raise ValueError(f"unknown schemaVersion in {path.name}")

    def key(k: dict) -> AllowedKey:
        packs = k["packs"]
        return AllowedKey(
            key=k["key"],
            address=k["address"],
            level=k["level"],
            codes=None if k["codes"] is None else tuple(k["codes"]),
            min=k["min"],
            max=k["max"],
            packs=None
            if packs is None
            else {int(pack): (bounds[0], bounds[1]) for pack, bounds in packs.items()},
            evidence=k["evidence"],
        )

    return tuple(
        AllowedIdentity(
            id=i["id"],
            protocol=i["protocol"],
            device_types=None if i["deviceTypes"] is None else tuple(i["deviceTypes"]),
            except_device_types=tuple(i["exceptDeviceTypes"]),
            firmware=i["firmware"],
            no_public_source=i["noPublicSource"],
            evidence=i["evidence"],
            keys=tuple(key(k) for k in i["keys"]),
        )
        for i in data["identities"]
    )


ALLOWLIST: tuple[AllowedIdentity, ...] = _load(
    Path(__file__).parent / "smg_identity_allowlist.json"
)


def governs(protocol: object) -> bool:
    """Whether the allowlist decides the identity gate on `protocol`."""
    return _is_int(protocol) and any(i.protocol == protocol for i in ALLOWLIST)


def allows(
    protocol: object, device_type: object, firmware: object, key: object
) -> AllowedKey | None:
    """The key's entry when an identity that matches this inverter opens it,
    or None when none does. A key recorded at a closed level does not open."""
    if not isinstance(key, str):
        return None
    for identity in ALLOWLIST:
        if not identity.matches(protocol, device_type, firmware):
            continue
        k = identity.key(key)
        if k is not None and k.is_open:
            return k
    return None


def needs_firmware(protocol: object, key: object, device_type: object = None) -> bool:
    """Whether some identity opens `key` on `protocol` only for one firmware,
    so a host must read the firmware words before it writes the key.

    With a known `device_type`, only the identities of that type count, and an
    identity of any build that opens the key there makes the firmware
    unnecessary: an entry for one build of another type never asks this one
    for its firmware."""
    known = _is_int(device_type)
    return any(
        i.protocol == protocol
        and i.firmware is not None
        and i.key(key) is not None
        and (not known or i.matches(protocol, device_type, i.firmware))
        for i in ALLOWLIST
    ) and (not known or allows(protocol, device_type, None, key) is None)


def no_public_source(protocol: object, device_type: object, firmware: object, key: object) -> bool:
    """Whether no public source backs `key` on this inverter: an identity that
    matches it is marked no_public_source and no matching identity opens the
    key. An unread device type never answers True."""
    return (
        _is_int(device_type)
        and any(
            i.no_public_source and i.matches(protocol, device_type, firmware) for i in ALLOWLIST
        )
        and allows(protocol, device_type, firmware, key) is None
    )
