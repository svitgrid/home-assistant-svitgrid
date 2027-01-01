"""The signature check on an `evse_ocpp` command (svitgrid D-3732).

A port of the board's `charger_ocpp_check` (zigbee_poller.c), which checks an
OCPP call as it checks a relayed Eveus request (`evse_http`, svitgrid 1111):

- An owner's tap signs `{command: "evse_ocpp", deviceId, payloadSha256,
  validUntil}`, where the hash is over the canonical JSON of
  `{chargerId, ocpp: {chargePointId, action, payload}}`. Every check is
  enforced: the signature, this host's ID, the hash and the validity.
- A rule or calendar event signs a charger action. Check its signature and
  any signed limits and schedule against the action on the command. Report
  missing limits on older rules in the acknowledgement. Older taps keep
  their existing signature check.

Unlike the board, the integration also refuses while it holds no trusted key:
it never runs a command it cannot verify, and it acks the refusal so the
command does not wait for its expiry.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ..command_auth import verify_signed_command
from ..envelope_check import (
    VALUE_BOUNDS_CHECK_ORDER,
    parse_iso8601_utc,
    value_bounds_failures,
    value_bounds_refusal,
)
from ..signing import payload_sha256
from .contract import COMMAND_TYPE, signed_payload

# Board check names, in the board's report order.
_ORDER = (
    "signature_missing",
    "signature_invalid",
    "authorized_commands_missing",
    "command_not_authorized",
    "charger_id_missing",
    "charger_mismatch",
    "device_id_missing",
    "device_mismatch",
    "payload_hash_mismatch",
    "valid_until_missing",
    "envelope_no_clock",
    "envelope_expired",
    *VALUE_BOUNDS_CHECK_ORDER,
)

# station_change_refusal_reason in the board's command_auth.c: each reason
# is one the app already explains (board_refusal_text.dart).
_REASONS = (
    ({"signature_missing"}, "missing_signature"),
    ({"signature_invalid"}, "invalid_signature"),
    ({"device_id_missing", "device_mismatch"}, "device_id_mismatch"),
    ({"authorized_commands_missing", "command_not_authorized"}, "command_mismatch"),
    ({"payload_hash_mismatch"}, "payload_mismatch"),
    ({"valid_until_missing", "envelope_expired"}, "envelope_expired"),
)

# A clock before this is not set (as on the board and the phone).
_CLOCK_SET_EPOCH_S = 1735689600  # 2025-01-01


def _command_check(sed: dict, command: str) -> set[str]:
    authorized = sed.get("authorizedCommands")
    own = sed.get("command")
    if not isinstance(authorized, list) and isinstance(own, str):
        return set() if own == command else {"command_not_authorized"}
    if not isinstance(authorized, list):
        return {"authorized_commands_missing"}
    return set() if command in authorized else {"command_not_authorized"}


def ocpp_command_check(
    cmd: dict[str, Any],
    trusted_public_keys_hex: dict[str, str],
    device_id: str,
    now_s: int,
) -> tuple[str | None, dict[str, Any] | None, bool]:
    """`(refusal, report, retry_later)` for an `evse_ocpp` command.

    `refusal` is the failed ack's error, or None to send the call. `report`
    is the ack's `envelopeCheck`, or None when every check held.
    `retry_later` is True when only the clock is missing: neither send nor
    ack, and the cloud delivers it again."""
    sed_raw = cmd.get("signedEventData")
    sed = sed_raw if isinstance(sed_raw, dict) else {}
    sig = cmd.get("signature")
    key_id = cmd.get("signingKeyId")
    owner_bound = sed.get("command") == COMMAND_TYPE
    command = COMMAND_TYPE
    if not owner_bound:
        intent = cmd.get("intent")
        if isinstance(intent, str) and intent:
            command = intent

    failed: set[str] = set()
    if not sig or not key_id or not isinstance(sed_raw, dict):
        failed.add("signature_missing")
    elif not verify_signed_command(trusted_public_keys_hex, key_id, sed_raw, sig):
        failed.add("signature_invalid")
    else:
        failed |= _command_check(sed, command)
        if owner_bound:
            dev = sed.get("deviceId")
            if not isinstance(dev, str) or not dev:
                failed.add("device_id_missing")
            elif dev != device_id:
                failed.add("device_mismatch")
            payload = signed_payload(cmd)
            sha = payload_sha256(payload) if payload is not None else ""
            if sed.get("payloadSha256") != sha:
                failed.add("payload_hash_mismatch")
        else:
            charger_id = cmd.get("chargerId")
            one = sed.get("chargerId")
            many = sed.get("chargerIds")
            if isinstance(one, str) and one:
                if one != charger_id:
                    failed.add("charger_mismatch")
            elif isinstance(many, list):
                if charger_id not in many:
                    failed.add("charger_mismatch")
            else:
                failed.add("charger_id_missing")
            # The API puts currentA and powerLimitW beside the OCPP call.
            # A restore can omit currentA even when a new request sends it.
            failed.update(
                value_bounds_failures(
                    sed,
                    command,
                    charger_id if isinstance(charger_id, str) else None,
                    cmd,
                    datetime.fromtimestamp(now_s, UTC),
                )
            )
            if now_s < _CLOCK_SET_EPOCH_S:
                failed.discard("envelope_outside_window")
        until = parse_iso8601_utc(sed.get("validUntil"))
        if until is None:
            failed.add("valid_until_missing")
        elif now_s < _CLOCK_SET_EPOCH_S:
            failed.add("envelope_no_clock")
        elif now_s >= until:
            failed.add("envelope_expired")

    names = [n for n in _ORDER if n in failed]
    report: dict[str, Any] | None = None
    if names:
        t = sed.get("type")
        report = {
            "failed": names,
            "command": command,
            "shape": t if isinstance(t, str) and t else "untyped",
            "signingKeyId": key_id if isinstance(key_id, str) else "",
        }
        until = parse_iso8601_utc(sed.get("validUntil"))
        if "envelope_expired" in failed and until is not None:
            report["expiredAgoS"] = now_s - until

    enforced = failed if owner_bound else failed & {"signature_missing", "signature_invalid"}
    for group, reason in _REASONS:
        if enforced & group:
            return reason, report, False
    if refusal := value_bounds_refusal(names):
        return refusal, report, False
    if owner_bound and "envelope_no_clock" in enforced:
        return None, report, True
    return None, report, False
