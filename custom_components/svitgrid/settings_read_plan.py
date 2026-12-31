"""Which settings an inverter has, and which registers the add-on reads for them.

The island settings view serves a *settings snapshot*: the body the
inverter's harvester would POST to the cloud's ``sync-settings`` route, plus
``inverterId``, ``modelId`` and ``readAt``. The body comes in one of seven
shapes, the *snapshot kind*, and the app maps every one of them itself. The
add-on only reads and stores; it never decodes a setting.

``settings_snapshot_kind_for`` mirrors the app's ``settingsSnapshotKindFor``
(``packages/inverter_protocol/lib/src/registers/settings_register_mapping.dart``
in the monorepo) rule for rule, and the two must agree: a model with no kind
answers ``nothing_to_configure``, and one with a kind but no read yet answers
``not_read_yet``. Getting it wrong either way leaves a settings screen
waiting for a snapshot that never comes, or hides one that would.

``settings_read_plan_for`` says how this add-on reads a kind, or None when it
cannot. PI30 has a kind but no plan: the add-on cannot harvest a PI30
inverter, so its view answers ``not_read_yet``, which is true.

Block lists are copied from what the edge firmware posts, never guessed; each
constant names its source. Pure module: no HA imports, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from .eybond_at.pi30_settings import ANERN_MODELS as ANERN_MODELS  # imported from here
from .eybond_at.pi30_settings import CABLE_ONLY_MODELS, READABLE_MODELS
from .harvest.srne_settings import CATALOGUE as SRNE_CATALOGUE
from .harvest.srne_settings import PAUSE_S as SRNE_PAUSE_S
from .harvest.srne_settings import SRNE_MODELS
from .harvest.srne_settings import snapshot_body as srne_snapshot_body

SnapshotKind = Literal["deye", "pi30", "luxpower", "must", "smg", "solis", "srne"]

# Config register ranges: model family → (start, count)
#
# 3-phase models were widened 2026-07-28 (peak-shaving read path, task 8)
# from 63 to 77 registers (115-191) to reach register 178 (grid
# peak-shaving enable, bit 4) and register 191 (grid peak-shaving power,
# 1 W) — see docs/superpowers/specs/2026-07-26-peak-shaving-registers.md
# in the main svitgrid repo. 1-phase is intentionally left at 63: 1-phase
# peak-shaving addresses are unprobed and gated off everywhere, so we must
# not sync values we don't trust. The server's `validateRegisterBatch`
# accepts BOTH the legacy 63-count 3-phase batch and this widened 77-count
# one, so an add-on that hasn't picked up this change yet is never rejected.
#
# `settings_sync.read_config_registers` always reads in <=25-register chunks
# regardless of this count, so widening here does not add single-frame
# partial-read risk the way it does on the edge-connector firmware path
# (which reads its config batch in one Solarman V5 frame).
#
# The same two sets as `configRegisterBatchForModel` in the monorepo
# (`packages/inverter_protocol/lib/src/registers/config_register_batch.dart`).
CONFIG_RANGES = {
    # 3-phase models: registers 115-191 (77 registers)
    "deye_sg04lp3": (115, 77),
    "deye_sg01hp3": (115, 77),
    "deye_sg01hp3_50k": (115, 77),
    "deye_sg01hp3_30k": (115, 77),
    "deye_sg02hp3_80k": (115, 77),
    "deye_sg05lp3": (115, 77),
    "deye_gb_s20k": (115, 77),
    "sunsynk_3phase": (115, 77),
    "sunsynk_3phase_15k": (115, 77),
    # 1-phase models: registers 217-279 (63 registers, unwidened)
    "deye_sg03lp1": (217, 63),
    "deye_sg01lp1": (217, 63),
    "deye_sg02lp1": (217, 63),
    "deye_sun_g3": (217, 63),
    "deye_sg04lp1": (217, 63),
    "deye_sg05lp1": (217, 63),
    "deye_sg01lp1_16k": (217, 63),
    "sunsynk_1phase": (217, 63),
    "sunsynk_1phase_12k": (217, 63),
    "sunsynk_1phase_16k": (217, 63),
    "deye_sg01lp1_us": (217, 63),
    "solark_5k": (217, 63),
    "solark_12k": (217, 63),
    "solark_15k": (217, 63),
    "solark_18k": (217, 63),
}


def config_range_for_model(model_id: str) -> tuple[int, int] | None:
    """Return (start, count) register range for a model, or None if unsupported."""
    return CONFIG_RANGES.get(model_id)


# The Deye battery mode word: 0 = Use Batt V, 1 = Use Batt %, 2 = none. It sits
# outside CONFIG_RANGES (3-phase 111 is below the 115 start), so it is read as an
# optional single register. Same pair as the firmware and the phone.
_BATTERY_MODE_REGISTER_3PHASE = 111
_BATTERY_MODE_REGISTER_1PHASE = 213


def battery_mode_register_for_model(model_id: str) -> int | None:
    """Return the battery mode register for a Deye-family model, or None."""
    config_range = CONFIG_RANGES.get(model_id)
    if config_range is None:
        return None
    return (
        _BATTERY_MODE_REGISTER_3PHASE if config_range[0] == 115 else _BATTERY_MODE_REGISTER_1PHASE
    )


# ── The kind table ─────────────────────────────────────────────────────
#
# Model-id sets, not prefixes, wherever the Dart asks the model catalogue
# (`InverterModels.findById(...).brand`, `luxpowerSnaSettings.models`,
# `modbusTcpPort != null`). A prefix would pull in a sibling the app keeps on
# the generic screen: the EG4 hybrids and the LXP-LB-EU share the LuxPower
# brand, and `solis_30k_5g` is a grid-tie string inverter with nothing to
# configure. Only MUST is a prefix, because the Dart's `isMustModel` is one.

# `luxpowerSnaSettings.models` (`protocol/luxpower/luxpower_settings.dart`).
LUXPOWER_SNA_MODELS = frozenset({"luxpower_sna_5000_wpv"})

# The catalogue's `InverterBrand.anenji` models (`models_catalog.dart`).
ANENJI_MODELS = frozenset(
    {"anenji_anj_4200", "anenji_anj_5kw", "anenji_anj_6200", "anenji_anj_11kw"}
)

# Anenji collector models on the Sumry/GES 0x7530 map (svitgrid D-3840),
# `SUMRY_GES_MODEL_IDS` in services/api smg-identity.ts. They reach the add-on
# through the same SmartESS collector but are not SMG II: no SMG II setting,
# priority profile or command may reach them. Never add them to ANENJI_MODELS.
SUMRY_GES_MODELS = frozenset({"anenji_ges_12kw"})

# The catalogue's `InverterBrand.edecoa` models.
EDECOA_MODELS = frozenset({"edecoa_em_624a"})

# The models that `POST /ha/inverters` takes as `modelId` (`isStickModel` in
# services/api smg-identity.ts). It answers 400 to any other. An Anern EVO
# (svitgrid D-3743) is PI30 as the Edecoa, with settings of its own, and no rule,
# calendar or priority profile. One that is not open yet is not in the list.
CLOUD_STICK_MODELS = ANENJI_MODELS | READABLE_MODELS

# `isSolisHybridModel`: the catalogue's Solis models with a `modbusTcpPort`.
SOLIS_HYBRID_MODELS = frozenset(
    {
        "solis_rhi_48es_5g",
        "solis_s6_eh1p_l_plus",
        "solis_s6_eh1p_10k_l_plus",
        "solis_s6_eh3p_h",
        "solis_s6_eh3p_nv_yd_l",
    }
)


def _is_must_model(model_id: str) -> bool:
    """The Dart `isMustModel` (`protocol/must/must_family.dart`)."""
    return model_id.startswith("must_")


def settings_snapshot_kind_for(model_id: str | None) -> SnapshotKind | None:
    """The snapshot kind ``model_id`` has, or None when it has nothing to configure.

    Same order as the Dart ``settingsSnapshotKindFor``, so a model that two
    rules would claim gets the same answer on both sides.
    """
    if not model_id:
        return None
    if model_id in LUXPOWER_SNA_MODELS:
        return "luxpower"
    if config_range_for_model(model_id) is not None:
        return "deye"
    if model_id in ANENJI_MODELS:
        return "smg"
    if model_id in EDECOA_MODELS | READABLE_MODELS | CABLE_ONLY_MODELS:
        return "pi30"
    if _is_must_model(model_id):
        return "must"
    if model_id in SOLIS_HYBRID_MODELS:
        return "solis"
    # The SRNE Anenji 12 kW catalogue's models (svitgrid D-2304), from
    # `srne-anenji-settings.json`.
    if model_id in SRNE_MODELS:
        return "srne"
    return None


# ── Block lists ────────────────────────────────────────────────────────

# `BLOCKS` in the firmware's
# `components/luxpower_modbus/luxpower_settings.c`, which
# `luxpower_build_sync_body` posts block by block. Holding registers 0-199.
LUXPOWER_SETTINGS_BLOCKS = ((0, 40), (40, 40), (80, 40), (120, 40), (160, 40))

# Holding 7-8 carry the family code, low byte first
# (`LUXPOWER_FAMILY_REG` in `luxpower_settings.h`).
LUXPOWER_FAMILY_REG = 7

# `BLOCKS` in the firmware's `components/must_modbus/must_settings.c`.
MUST_SETTINGS_BLOCKS = ((10101, 12), (20101, 43))

# Single words `read_snapshot` in `must_settings.c` reads after the blocks
# (`MUST_EDITION_REG` and `MUST_PACK_REG` in `must_identity.h`). Either may
# fail without failing the read: the body then leaves the key out.
MUST_EDITION_REG = 20006
MUST_PACK_REG = 25275

# `must_holding_pack`: any other value is no pack voltage at all.
MUST_PACK_VOLTAGES = (12, 24, 48)


class SmgSpan(NamedTuple):
    """One SMG II sync block: ``count`` holding registers from ``start``.

    A body carries every required block. An optional block is one the
    inverter may refuse; a body leaves it out then, and never zero-fills it.
    """

    start: int
    count: int
    optional: bool = False


_SMG_P3_6_SPANS = (
    SmgSpan(600, 10),
    SmgSpan(630, 27),
    SmgSpan(677, 2),
    SmgSpan(610, 2, optional=True),
    SmgSpan(679, 12, optional=True),
    SmgSpan(696, 6, optional=True),
    SmgSpan(709, 1, optional=True),
    SmgSpan(858, 1, optional=True),
)

# The blocks of each protocol's settings menu, keyed by the protocol number
# register 184 holds, in body order: required first, then optional, each as
# listed. The "Sync spans" table in the monorepo's
# `docs/superpowers/plans/2026-11-13-anenji-smg-protocol-1-settings.md`, which
# the firmware (`smg_sync_blocks` in `components/eybond_at/smg_settings_sync.c`),
# the API (`smgSyncBlocksFor`) and the app (`smgSyncSpans`) also follow.
# Another protocol number has no body.
SMG_SYNC_SPANS: dict[int, tuple[SmgSpan, ...]] = {
    11: (
        SmgSpan(303, 1),
        SmgSpan(313, 31),
        SmgSpan(300, 3, optional=True),
        SmgSpan(305, 6, optional=True),
        SmgSpan(344, 11, optional=True),
    ),
    1: (
        SmgSpan(303, 1),
        SmgSpan(313, 31),
        SmgSpan(300, 3, optional=True),
        SmgSpan(305, 6, optional=True),
        SmgSpan(351, 1, optional=True),
    ),
    2: (
        SmgSpan(303, 1),
        SmgSpan(313, 31),
        SmgSpan(300, 3, optional=True),
        SmgSpan(305, 8, optional=True),
        SmgSpan(344, 9, optional=True),
        SmgSpan(434, 6, optional=True),
    ),
    3: _SMG_P3_6_SPANS,
    4: _SMG_P3_6_SPANS,
    5: _SMG_P3_6_SPANS,
    6: _SMG_P3_6_SPANS,
}

# Every holding address `SolisSettingsExecutor._readRaw` reads, in read
# order (`solisSettingsReadAddresses` in the monorepo's
# `packages/inverter_protocol/lib/src/registers/solis/settings.dart`).
# `tests/fixtures/solis_settings_addresses.json` holds the same list.
SOLIS_SETTINGS_ADDRESSES = (
    *range(43011, 43011 + 14),
    *range(43110, 43110 + 9),
)


def _contiguous_runs(addresses) -> tuple[tuple[int, int], ...]:
    """``addresses`` as ``(start, count)`` runs of consecutive registers."""
    runs: list[tuple[int, int]] = []
    for address in addresses:
        if runs and runs[-1][0] + runs[-1][1] == address:
            start, count = runs[-1]
            runs[-1] = (start, count + 1)
        else:
            runs.append((address, 1))
    return tuple(runs)


@dataclass(frozen=True)
class SettingsReadPlan:
    """How the add-on reads one inverter's settings.

    ``blocks`` are ``(start, count)`` holding-register ranges, all of which
    must answer in full. They are empty for ``smg``, whose blocks depend on
    the protocol number the inverter reports (``SMG_SYNC_SPANS``), and for
    ``pi30``, which has queries and no registers.
    ``extra`` carries what a kind reads besides its blocks.
    """

    kind: Literal["deye", "luxpower", "must", "pi30", "smg", "solis", "srne"]
    blocks: tuple[tuple[int, int], ...]
    extra: dict = field(default_factory=dict)


def settings_read_plan_for(
    model_id: str | None, harvest_config: dict | None, eybond: bool
) -> SettingsReadPlan | None:
    """How to read ``model_id``'s settings over ``harvest_config``, or None.

    None for a model with nothing to configure, and for one this add-on
    cannot read: PI30 without a Wi-Fi stick, an SMG II inverter that is not
    on an EyBond collector, and any other kind on one.
    """
    kind = settings_snapshot_kind_for(model_id)
    if kind is None:
        return None
    if kind == "pi30":
        on_stick = eybond and bool((harvest_config or {}).get("collector_pn"))
        if model_id in READABLE_MODELS and on_stick:
            return SettingsReadPlan(kind="pi30", blocks=())
        return None
    if eybond:
        if kind != "smg":
            return None
        return SettingsReadPlan(kind="smg", blocks=())
    if kind == "smg":
        return None
    protocol = (harvest_config or {}).get("protocol", "solarman_v5")
    if protocol not in ("solarman_v5", "modbus_tcp"):
        return None
    if kind == "deye":
        return SettingsReadPlan(kind="deye", blocks=(config_range_for_model(model_id),))
    if kind == "luxpower":
        return SettingsReadPlan(kind="luxpower", blocks=LUXPOWER_SETTINGS_BLOCKS)
    if kind == "srne":
        # Identity first, as optional blocks: a unit that refuses them still
        # mirrors. The catalogue's optional blocks come last, for the same
        # reason. Every request holds 20 words or fewer, 50 ms apart.
        return SettingsReadPlan(
            kind="srne",
            blocks=SRNE_CATALOGUE.read_blocks,
            extra={
                "optional_blocks": SRNE_CATALOGUE.identity_blocks,
                "trailing_optional_blocks": SRNE_CATALOGUE.optional_read_blocks,
                "chunk_size": SRNE_CATALOGUE.max_per_read,
                "pause_s": SRNE_PAUSE_S,
            },
        )
    if kind == "must":
        return SettingsReadPlan(
            kind="must",
            blocks=MUST_SETTINGS_BLOCKS,
            extra={"optional": (MUST_EDITION_REG, MUST_PACK_REG)},
        )
    return SettingsReadPlan(kind="solis", blocks=_contiguous_runs(SOLIS_SETTINGS_ADDRESSES))


# ── Snapshot bodies ────────────────────────────────────────────────────


def blocks_body(blocks, words: dict[int, int]) -> list[dict]:
    """``[{startRegister, registers}]`` for ``blocks``, every word from ``words``."""
    return [
        {"startRegister": start, "registers": [words[a] for a in range(start, start + count)]}
        for start, count in blocks
    ]


def luxpower_family_code(words: dict[int, int]) -> str | None:
    """The family code holding 7-8 carry, or None when it is not printable.

    `luxpower_holding_family` in the firmware: low byte first, and every
    byte 0x21-0x7E. The firmware posts no body without one.
    """
    code = []
    for offset in (0, 1):
        word = words.get(LUXPOWER_FAMILY_REG + offset)
        if word is None:
            return None
        code.extend((word & 0xFF, word >> 8))
    if not all(0x21 <= b <= 0x7E for b in code):
        return None
    return bytes(code).decode("ascii")


def must_edition_text(word: int) -> str:
    """`must_format_edition`: 10415 reads "1.04.15"."""
    return f"{word // 10000}.{(word // 100) % 100:02d}.{word % 100:02d}"


def build_snapshot_body(plan: SettingsReadPlan, words: dict[int, int]) -> dict | None:
    """The brand body for a register read, or None when the read cannot make one.

    ``words`` maps address to value and must hold every address of
    ``plan.blocks``. Not for ``deye``, whose snapshot keeps its own stored
    shape, nor ``smg``, which the EyBond executor builds from its session.
    """
    for start, count in plan.blocks:
        if any(a not in words for a in range(start, start + count)):
            return None
    if plan.kind == "luxpower":
        family = luxpower_family_code(words)
        if family is None:
            return None
        return {
            "protocol": "luxpower",
            "familyCode": family,
            "blocks": blocks_body(plan.blocks, words),
        }
    if plan.kind == "must":
        body: dict = {"protocol": "must"}
        edition = words.get(MUST_EDITION_REG)
        if edition is not None:
            body["edition"] = must_edition_text(edition)
        pack = words.get(MUST_PACK_REG)
        if pack in MUST_PACK_VOLTAGES:
            body["packVoltage"] = pack
        body["blocks"] = blocks_body(plan.blocks, words)
        return body
    if plan.kind == "solis":
        return {
            "protocol": "solis",
            "registers": {str(a): words[a] for a in SOLIS_SETTINGS_ADDRESSES},
        }
    if plan.kind == "srne":
        return srne_snapshot_body(words)
    return None


# ── Onboarding bodies ──────────────────────────────────────────────────

_EDITION_TEXT = re.compile(r"^\d+\.\d{2}\.\d{2}$")


def _is_word(value) -> bool:
    return type(value) is int and 0 <= value <= 0xFFFF


def _checked_blocks(blocks, expected) -> tuple[list[dict] | None, str | None]:
    """``blocks`` copied when they lay out exactly as ``expected``, or why not.

    ``bad_body`` for a value that is not a block list, ``bad_range`` for a
    layout other than ``expected``, ``bad_registers`` for a value that is
    not a register word.
    """
    if not isinstance(blocks, list) or not all(
        isinstance(b, dict) and isinstance(b.get("registers"), list) for b in blocks
    ):
        return None, "bad_body"
    layout = [(b.get("startRegister"), len(b["registers"])) for b in blocks]
    if layout != [tuple(e) for e in expected]:
        return None, "bad_range"
    if not all(_is_word(v) for b in blocks for v in b["registers"]):
        return None, "bad_registers"
    return [
        {"startRegister": b["startRegister"], "registers": list(b["registers"])} for b in blocks
    ], None


def _checked_smg_blocks(blocks, spans) -> tuple[list[dict] | None, str | None]:
    """``blocks`` copied when they follow ``spans``, or why not.

    The rule of the API's ``validateSmgBlocks``: the blocks are a subset of
    ``spans`` in table order that holds every required block, and each block
    present is complete. ``bad_body`` for a value that is not a block list,
    ``bad_range`` for a block that is unknown, repeated, out of order, short
    or long, or a required block missing, ``bad_registers`` for a value that
    is not a register word.
    """
    if not isinstance(blocks, list) or not all(
        isinstance(b, dict) and isinstance(b.get("registers"), list) for b in blocks
    ):
        return None, "bad_body"
    cursor = 0
    for block in blocks:
        start = block.get("startRegister")
        match = None
        for index in range(cursor, len(spans)):
            if type(start) is int and spans[index].start == start:
                match = index
                break
            if not spans[index].optional:
                break  # a required block cannot be skipped
        if match is None or len(block["registers"]) != spans[match].count:
            return None, "bad_range"
        cursor = match + 1
    if any(not span.optional for span in spans[cursor:]):
        return None, "bad_range"
    if not all(_is_word(v) for b in blocks for v in b["registers"]):
        return None, "bad_registers"
    return [
        {"startRegister": b["startRegister"], "registers": list(b["registers"])} for b in blocks
    ], None


def onboarding_body(kind: str, settings: dict) -> tuple[dict | None, str | None]:
    """The brand body of an onboarding snapshot, or the reason it is refused.

    ``settings`` is the app's snapshot in the contract's keys; the body that
    comes back is what a read of the same inverter would store, so the
    settings view serves the two alike. Refusals: ``bad_body`` (not this
    kind's body), ``bad_range`` (blocks or addresses other than this
    add-on reads), ``bad_registers`` (a value that is not a register word).
    Not for ``deye``, whose onboarding block keeps its own rules.
    """
    if kind == "luxpower":
        family = settings.get("familyCode")
        if (
            settings.get("protocol") != "luxpower"
            or not isinstance(family, str)
            or len(family) != 4
            or not all(0x21 <= ord(c) <= 0x7E for c in family)
        ):
            return None, "bad_body"
        blocks, error = _checked_blocks(settings.get("blocks"), LUXPOWER_SETTINGS_BLOCKS)
        if error:
            return None, error
        return {"protocol": "luxpower", "familyCode": family, "blocks": blocks}, None
    if kind == "must":
        if settings.get("protocol") != "must":
            return None, "bad_body"
        body: dict = {"protocol": "must"}
        edition = settings.get("edition")
        if _is_word(edition):
            body["edition"] = must_edition_text(edition)
        elif isinstance(edition, str) and _EDITION_TEXT.match(edition):
            body["edition"] = edition
        elif edition is not None:
            return None, "bad_body"
        pack = settings.get("packVoltage")
        if pack is not None:
            if pack not in MUST_PACK_VOLTAGES or type(pack) is not int:
                return None, "bad_body"
            body["packVoltage"] = pack
        blocks, error = _checked_blocks(settings.get("blocks"), MUST_SETTINGS_BLOCKS)
        if error:
            return None, error
        body["blocks"] = blocks
        return body, None
    if kind == "smg":
        number = settings.get("protocolNumber")
        if type(number) is not int or number not in SMG_SYNC_SPANS:
            return None, "bad_body"
        blocks, error = _checked_smg_blocks(settings.get("blocks"), SMG_SYNC_SPANS[number])
        if error:
            return None, error
        return {"protocolNumber": number, "blocks": blocks}, None
    if kind == "solis":
        registers = settings.get("registers")
        if settings.get("protocol") != "solis" or not isinstance(registers, dict):
            return None, "bad_body"
        if set(registers) != {str(a) for a in SOLIS_SETTINGS_ADDRESSES}:
            return None, "bad_range"
        if not all(_is_word(v) for v in registers.values()):
            return None, "bad_registers"
        return {
            "protocol": "solis",
            "registers": {str(a): registers[str(a)] for a in SOLIS_SETTINGS_ADDRESSES},
        }, None
    if kind == "srne":
        return _checked_srne_body(settings)
    return None, "bad_body"


def _checked_srne_body(settings: dict) -> tuple[dict | None, str | None]:
    """An SRNE body as the contract has it: ``protocol``, an optional
    ``identity`` (four version words and a serial), the catalogue's required
    blocks in order, then any of its optional blocks, in order and whole."""
    if settings.get("protocol") != "srne":
        return None, "bad_body"
    body: dict = {"protocol": "srne"}
    if "identity" in settings:
        identity = settings["identity"]
        versions = identity.get("versions") if isinstance(identity, dict) else None
        serial = identity.get("serial") if isinstance(identity, dict) else None
        if (
            not isinstance(versions, list)
            or len(versions) != 4
            or not all(_is_word(v) for v in versions)
            or not isinstance(serial, str)
        ):
            return None, "bad_body"
        body["identity"] = {"versions": list(versions), "serial": serial}
    blocks = settings.get("blocks")
    required = len(SRNE_CATALOGUE.read_blocks)
    expected = SRNE_CATALOGUE.read_blocks
    if isinstance(blocks, list) and len(blocks) > required:
        # The optional blocks the body carries, each named once, in order.
        starts = [b.get("startRegister") if isinstance(b, dict) else None for b in blocks]
        optional = {start: (start, count) for start, count in SRNE_CATALOGUE.optional_read_blocks}
        present = starts[required:]
        if any(s not in optional for s in present) or present != sorted(set(present)):
            return None, "bad_range"
        expected = (*expected, *(optional[s] for s in present))
    blocks, error = _checked_blocks(blocks, expected)
    if error:
        return None, error
    body["blocks"] = blocks
    return body, None
