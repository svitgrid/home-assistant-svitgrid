"""Reference-decoder port — must match the Dart ReferenceDecoder exactly.

decode() mirrors reference_decoder.dart; sanitize() (Task 3) adds the
spec-derivable reader clamps. Pinned by the golden-vector contract test."""

from __future__ import annotations

from .register_spec import Derivation, ReadDef, RegisterSpec

RawRegisters = dict[int, dict[int, int]]  # unitId -> address -> raw word


def _raw_of(raw: RawRegisters, unit_id: int, address: int) -> int | None:
    return (raw.get(unit_id) or {}).get(address)


def _convert(read: ReadDef, raw_value: int) -> float:
    # RegisterDef.convert: sentinel, mask, sign, scale, offset. The sentinel is
    # compared against the UNMASKED word, so a dead register reads 0 rather
    # than 0xFFFF & mask.
    if not read.signed and raw_value == 0xFFFF:
        return 0.0
    if read.signed and raw_value == 0x7FFF:
        return 0.0
    if read.mask is not None:
        raw_value &= read.mask
    value = float(raw_value)
    if read.signed and raw_value >= 32768:
        value = float(raw_value - 65536)
    return value * read.scale + read.offset


def _decode_reads(
    spec: RegisterSpec, raw: RawRegisters, *, require_inputs: bool = False
) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for d in spec.reads:
        if d.words == 2:
            # 32-bit read spanning `address` and `address + 1`. Which of the two
            # holds the high half is DECLARED by lowWordFirst, not assumed
            # (reference_decoder.dart:46-47). The presence guard stays
            # order-INDEPENDENT — both words are required either way, so a
            # half-read batch yields nothing rather than a value built from one
            # real word and one missing one.
            at_address = _raw_of(raw, d.unit_id, d.address)
            at_address_plus_1 = _raw_of(raw, d.unit_id, d.address + 1)
            if at_address is None or at_address_plus_1 is None:
                out[d.field] = None
                continue
            hi = at_address_plus_1 if d.low_word_first else at_address
            lo = at_address if d.low_word_first else at_address_plus_1
            v = (hi << 16) | lo
            if d.signed and v >= 0x80000000:
                v -= 0x100000000
            out[d.field] = v * d.scale + d.offset
        else:
            v = _raw_of(raw, d.unit_id, d.address)
            if (
                require_inputs
                and v is not None
                and (
                    (not d.signed and v == 0xFFFF)
                    or (d.signed and v == 0x7FFF)
                    or (d.sentinel is not None and v == d.sentinel)
                )
            ):
                out[d.field] = None
            else:
                out[d.field] = None if v is None else _convert(d, v)
    return out


def measured_reads(spec: RegisterSpec, raw: RawRegisters) -> dict[str, float | None]:
    """Every read of the spec, None where its word is missing or a sentinel."""
    return _decode_reads(spec, raw, require_inputs=True)


def decode(
    spec: RegisterSpec, raw: RawRegisters, *, require_inputs: bool = False
) -> dict[str, float | None]:
    # 1. raw reads
    out = _decode_reads(spec, raw, require_inputs=require_inputs)

    # 2. derivations (declared order)
    for x in spec.derivations:
        if require_inputs and (
            (x.op == "sum" or x.builtin == "grid_sign_normalize")
            and all(out.get(field) is None for field in x.inputs)
            or (x.op == "product" or x.builtin in {"battery_power_from_vi", "pv_power_from_vi"})
            and any(out.get(field) is None for field in x.inputs)
        ):
            out[x.field] = None
        elif x.op == "sum":
            out[x.field] = sum((out.get(f) or 0.0) for f in x.inputs)
        elif x.op == "product":
            p = 1.0
            for f in x.inputs:
                p *= out.get(f) or 0.0
            out[x.field] = p
        elif x.op == "negate":
            v = out.get(x.inputs[0])
            out[x.field] = None if v is None else -v
        elif x.op == "scale":
            v = out.get(x.inputs[0])
            out[x.field] = None if v is None else v * (x.scale if x.scale is not None else 1.0)
        elif x.op == "passthrough":
            out[x.field] = out.get(x.inputs[0])
        elif x.op == "builtin":
            _apply_builtin(x, out, spec, require_inputs=require_inputs)
        else:
            raise ValueError(f"unknown op: {x.op}")
    return out


# Non-nullable double fields in Dart's InverterReading that default to 0.0.
# When a model's spec does not read a field (e.g. no-battery grid-tie inverters
# skip batterySoc/batteryPower/batteryVoltage/loadPower), the field is absent
# from decode()'s output dict entirely. sanitize() inserts 0.0 for those absent
# fields to match the Dart reader's behaviour. Explicitly-None entries (field key
# present with value None — meaning the register was in reads but data was missing)
# are intentionally left untouched.
#
# `gridPower` is zero-filled here too, because the Dart reader does it and the
# golden vectors hold the two decoders to the same output. That 0 is NOT a
# measurement: `grid_answered` tells the upload path to leave the key out
# (svitgrid#649).
_STANDARD_ZERO_FIELDS: frozenset[str] = frozenset(
    {
        "batterySoc",
        "batteryPower",
        "batteryVoltage",
        "gridPower",
        "loadPower",
        "totalPvPower",
        "dailyPvEnergy",
        "dailyGridImportEnergy",
        "dailyGridExportEnergy",
        "dailyLoadEnergy",
    }
)


def grid_answered(spec: RegisterSpec, raw: RawRegisters) -> bool:
    """Whether any register behind `gridPower` returned data in this frame.

    `decode` mirrors the Dart reader, which sums missing grid legs as 0, so a
    frame where no leg answered still decodes `gridPower = 0.0`. The server
    reads any numeric gridPower as a measurement, so the upload path drops the
    key when this is False (svitgrid#649). Inputs are followed through chained
    derivations, and a spec with no grid source at all is False."""
    wanted = {"gridPower"}
    grew = True
    while grew:
        grew = False
        for d in spec.derivations:
            if d.field in wanted and not wanted.issuperset(d.inputs):
                wanted.update(d.inputs)
                grew = True
    reads = _decode_reads(spec, raw)
    return any(reads.get(f) is not None for f in wanted)


def _absent_by_spec(spec: RegisterSpec) -> frozenset[str]:
    """Standard fields the Dart reader reports absent rather than 0 for this
    spec, mirroring `ModelRegisterDecoder`:
    - batterySoc, when the spec reads a battery voltage but no SOC
      (`hasBatterySoc`; the MUST PV1800/PH1800 shape);
    - dailyPvEnergy, when the spec has no daily PV register, total or per
      string (`hasDailyPvEnergy`)."""
    read = {r.field for r in spec.reads} | {x.field for x in spec.derivations}
    absent = set()
    if "batteryVoltage" in read and "batterySoc" not in read:
        absent.add("batterySoc")
    if not read & {"dailyPvEnergy", "dailyPv1Energy", "dailyPv2Energy", "dailyPv3Energy"}:
        absent.add("dailyPvEnergy")
    return frozenset(absent)


def sanitize(fields: dict[str, float | None], spec: RegisterSpec) -> dict[str, float | None]:
    """Re-apply the spec-derivable reader clamps (spec §3.2).

    Steps:
    1. Insert 0.0 for standard non-nullable InverterReading fields that are
       entirely absent from the decode output (models that don't read them).
    2. Clamp batterySoc to [0, 100].
    batteryPower>50000 and batteryTemp[-20,80] are inside the builtins.
    batteryVoltage (HV/LV) and Huawei pvPower>=0 are NOT reproduced
    (model-property-dependent) — the cloud validator backstops."""
    out = dict(fields)
    absent = _absent_by_spec(spec)
    for f in _STANDARD_ZERO_FIELDS:
        if f not in out and f not in absent:
            out[f] = 0.0
    soc = out.get("batterySoc")
    if soc is not None:
        out["batterySoc"] = max(0.0, min(100.0, soc))
    return out


def _apply_builtin(
    d: Derivation, out: dict[str, float | None], spec: RegisterSpec, *, require_inputs: bool
) -> None:
    b = d.builtin
    if b == "battery_temp_clamp":
        t = out.get(d.inputs[0])
        # The inverter's own temperature shares this builtin; its 0 is a figure.
        no_figure = (
            t == 0
            and d.field == "batteryTemperature"
            and spec.flags.zero_battery_temperature_is_absent
        )
        out[d.field] = t if (t is not None and -20 <= t <= 80 and not no_figure) else None
    elif b == "battery_sign_normalize":
        raw = out.get(d.inputs[0])
        if raw is None:
            out[d.field] = None
            return
        p = raw
        if spec.flags.battery_positive_is_discharge:
            p = -p
        if abs(p) > 50000:
            p = 0.0
        out[d.field] = p
    elif b == "battery_power_from_vi":
        # inputs = [batteryVoltageField, batteryCurrentField].
        # Mirrors reference_decoder.dart:106-118 (and SolarmanReader's derive
        # branch) EXACTLY: V×I on the RAW converted values, THEN the sign
        # normalise, THEN the 50 kW clamp. Because a spec carries at most one
        # derivation per field, this builtin REPLACES battery_sign_normalize —
        # it never chains with it, so the sign step has to live here.
        v = out.get(d.inputs[0]) or 0.0
        i = out.get(d.inputs[1]) or 0.0
        bp = v * i
        if spec.flags.battery_positive_is_discharge:
            bp = -bp
        if abs(bp) > 50000:
            bp = 0.0
        out[d.field] = bp
    elif b == "grid_sign_normalize":
        # inputs = ['gridPower'] for a family with a real total register, or the
        # per-phase legs for one that publishes none. Summing a single input is
        # identity, so one branch covers both (reference_decoder.dart:119-131).
        #
        # A missing leg counts as 0, as in Dart, even when every leg is
        # missing. The engine leaves that 0 out of the upload when no leg
        # answered (`grid_answered`, svitgrid#649).
        gp = 0.0
        for f in d.inputs:
            gp += out.get(f) or 0.0
        if spec.flags.grid_positive_is_export:
            # `+ 0.0` collapses IEEE-754 negative zero, mirroring the reader.
            gp = -gp + 0.0
        out[d.field] = gp
    elif b == "pv_power_from_vi":
        # Deliberately NOT the same shape as battery_power_from_vi: a bare V×I
        # with no sign step and no clamp (reference_decoder.dart:132-137).
        v = out.get(d.inputs[0]) or 0.0
        i = out.get(d.inputs[1]) or 0.0
        out[d.field] = v * i
    elif b == "phase_voltage_grid_or_load":
        _phase_select(d, out, threshold=100, sum_gate=False, require_inputs=require_inputs)
    elif b == "phase_load_ct_or_inverter":
        _phase_select(d, out, threshold=50, sum_gate=True, require_inputs=require_inputs)
    elif b == "grid_relay_bit":
        addr = spec.flags.grid_relay_address
        mask = spec.flags.grid_relay_mask
        if addr is None or mask is None:
            out[d.field] = None
            return
        raw_val = out.get(d.inputs[0])
        out[d.field] = None if raw_val is None else (1.0 if (int(raw_val) & mask) != 0 else 0.0)
    elif b == "load_energy_balance":
        # inputs = [totalPvPowerField, batteryPowerField, gridPowerField], all
        # POST-normalise. Mirrors reference_decoder.dart's branch and
        # ModelRegisterDecoder's exactly.
        #
        # Any input missing yields None rather than a partial sum: a load built
        # from two of three terms is a confident wrong number, and this field
        # is in CORE_PAYLOAD_FIELDS, so it gates publication.
        pv = out.get(d.inputs[0])
        bat = out.get(d.inputs[1])
        grid = out.get(d.inputs[2])
        if pv is None or bat is None or grid is None:
            out[d.field] = None
            return
        derived = pv - bat + grid
        out[d.field] = derived if derived > 0 else 0.0
    elif b == "battery_bus_current_2_sum":
        # inputs = [batteryVoltage, batteryCurrent, batteryBusCurrent2,
        # batteryPower]. Mirrors reference_decoder.dart's branch,
        # ModelRegisterDecoder's block and firmware battery_bus_current_2_present
        # (battery2_gate.h) exactly.
        #
        # Reg 590 is already the BUS total on this platform, so only the CURRENT
        # is short: the second branch is folded into batteryCurrent and
        # batteryPower is left alone. Not published as a second pack — there is
        # no second voltage or SOC beside it.
        #
        # MIXED CONVENTIONS, and getting them wrong inverts the gate rather than
        # breaking it: the two currents arrive RAW while batteryPower has already
        # been through battery_sign_normalize. So both currents are normalised
        # here for the COMPARISON and the sum is written back RAW, matching the
        # read it overwrites.
        v = out.get(d.inputs[0])
        i1_raw = out.get(d.inputs[1])
        i2_raw = out.get(d.inputs[2])
        p = out.get(d.inputs[3])
        if v is None or i1_raw is None or i2_raw is None or p is None:
            return
        flip = spec.flags.battery_positive_is_discharge
        i1 = -i1_raw if flip else i1_raw
        i2 = -i2_raw if flip else i2_raw
        # Below the power floor every term is measurement noise and the
        # comparison decides nothing, so the reading is left as read.
        if v <= 0 or i2 == 0 or abs(p) < 100.0:
            return
        err_one = abs(v * i1 - p)
        err_sum = abs(v * (i1 + i2) - p)
        if err_sum < err_one:
            summed = i1_raw + i2_raw
            if abs(summed) <= 500:
                out[d.field] = summed
    elif b == "daily_grid_unavailable":
        for f in d.inputs:
            out[f] = None
    else:
        raise ValueError(f"unhandled builtin: {b}")


def _phase_select(
    d: Derivation,
    out: dict[str, float | None],
    *,
    threshold: float,
    sum_gate: bool,
    require_inputs: bool,
) -> None:
    inputs = list(d.inputs)
    marker = inputs.index("|") if "|" in inputs else -1
    group_a = inputs if marker < 0 else inputs[:marker]
    group_b = [] if marker < 0 else inputs[marker + 1 :]
    a = [(out.get(f) or 0.0) for f in group_a]
    a_gate = (sum(a) > threshold) if sum_gate else (len(a) > 0 and a[0] > threshold)
    chosen = group_a if a_gate or not group_b else group_b
    values = [out.get(field) for field in chosen]
    for k, val in enumerate(values):
        out[f"{d.field}_{k + 1}"] = val if require_inputs else (val or 0.0)
    out[d.field] = (
        None
        if require_inputs and all(val is None for val in values)
        else sum(val or 0.0 for val in values)
    )
