"""Command poller loop: GETs /executors/commands on a server-driven cadence (pollIntervalMs, 5s–10min), short-circuited by the MQTT wake-bell. For each
command either (1) handles it internally (trust-cache management), (2)
dispatches it to the configured executor after verifying the admin
signature, or (3) ACKs it as unsupported.

Replaces B1's blanket "reject everything" behavior. Also removes B1's
empty-cache fallback — signed commands against an empty cache are now
skipped (no ACK) so forged commands can't be ACKed as if they were valid."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.asymmetric import ec
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api_client import CommandAckFailed, DeviceEvicted, DeviceStopped, SvitgridApiClient
from .cloud_endpoint_handler import is_allowed_api_base, probe_endpoint_auth
from .command_auth import verify_signed_command
from .const import (
    ADD_INVERTER_COMMAND,
    ADD_TRUSTED_KEY_COMMAND,
    CLEAR_TRUSTED_KEYS_COMMAND,
    COMMAND_POLL_CEILING_S,
    COMMAND_POLL_INTERVAL_S,
    DISABLE_ISLAND_COMMAND,
    DISPATCHABLE_COMMANDS,
    DOMAIN,
    ENABLE_ISLAND_COMMAND,
    LEGACY_ISLAND_DEVICE_ID,
    MAX_INVERTERS,
    POLL_NOW_COMMAND,
    READINGS_DB_SUBDIR,
    REMOVE_INVERTER_COMMAND,
    REVOKE_TRUSTED_KEY_COMMAND,
    SET_CLOUD_ENDPOINT_COMMAND,
    SET_CLOUD_INGEST_COMMAND,
    SET_HARVEST_CONFIG_COMMAND,
    SET_READ_SOURCE_COMMAND,
    TRUSTED_KEY_RESYNC_MIN_INTERVAL_S,
    UPLOAD_LOGS_COMMAND,
)
from .direct_commands import DirectCommands, Runner
from .entry_reload import update_entry_skipping_listener_reload
from .envelope_check import (
    ACTION_REFUSE,
    ACTION_RETRY_LATER,
    LEVEL_OFF,
    LEVEL_SWITCH,
    envelope_check_report,
    envelope_failures,
    envelope_verdict,
    value_bounds_failures,
    value_bounds_refusal,
    value_bounds_target_id,
)
from .executors.pi30_rule_executor import Pi30RuleExecutor
from .eybond_at.ges_settings import is_manual_ges_write
from .eybond_at.pi30_rules import RULE_COMMANDS
from .eybond_at.setup import is_eybond_harvest
from .eybond_at.smg_settings import is_manual_smg_write
from .file_log import LOG_SUBDIR
from .harvest.read_now import ReadNowTrigger, find_triggers
from .harvest.srne_settings import schedule_binding_failure as srne_schedule_binding_failure
from .harvest_config_apply import (
    apply_add_inverter,
    apply_harvest_config_change,
    apply_read_source_change,
    apply_remove_inverter,
    probe_modbus_reachable,
)
from .inverter_entry import harvest_config_from_api, inverter_entry_from_api
from .key_policy import decide_key_add, key_command_auth
from .keystore import KeystoreState, SvitgridKeystore
from .log_upload import _UPLOAD_LOCK, run_upload, window_error
from .mqtt_control import apply_cadence
from .ocpp.command_check import ocpp_command_check
from .ocpp.contract import COMMAND_TYPE as OCPP_COMMAND_TYPE
from .settings_dump import ProbeLimiter
from .signing import public_key_to_hex, sign_payload

if TYPE_CHECKING:
    from .executors.base import BaseExecutor


async def apply_cloud_endpoint_change(hass, entry, url):
    """Module-level async shim for `apply_cloud_endpoint_change` — exists to
    solve TWO constraints simultaneously:

    1. CIRCULAR IMPORT: __init__.py imports from command_poller during entry
       setup (`from .command_poller import run_loop`), so command_poller cannot
       do `from . import apply_cloud_endpoint_change` at module load time.

    2. TEST PATCH TARGET: tests patch
       `custom_components.svitgrid.command_poller.apply_cloud_endpoint_change`.
       For the patch to intercept the call inside process_command, the name
       must resolve in THIS module's namespace, not __init__.py's. A bare
       deferred import inside process_command would resolve fresh each call
       and bypass the patch.

    The shim sits at module scope (so patching works) and uses a deferred
    import in its body (so circular import doesn't fire at load time).
    In tests, patch() replaces this function before process_command runs —
    the shim body never executes."""
    from . import apply_cloud_endpoint_change as _real  # noqa: PLC0415

    return await _real(hass, entry, url)


# svitgrid D-4285: the operator probe's read-only commands, run unsigned with
# the ED-1 board's payloads and answers; at most 12 an hour per inverter, for
# the life of this Home Assistant process.
PROBE_LIMITER = ProbeLimiter()

UNSIGNED_PROBE_COMMANDS = frozenset({"read_inverter_settings", "scan_registers", "register_dump"})

# 2025-01-01 UTC: a host clock before it is not set (the board's and the
# phone's rule for skipping the signed window).
_CLOCK_SET_EPOCH_S = 1735689600

_LOGGER = logging.getLogger(__name__)


def _next_poll_interval_s(response: dict | None, floor_s: float) -> float:
    """Pick the next command-poll sleep from the server's pollIntervalMs.

    Mirrors readings_publisher._next_interval_s. The server returns
    pollIntervalMs on every 2xx poll (5_000 when a command is pending,
    up to 600_000 when idle). We clamp to [floor_s, COMMAND_POLL_CEILING_S]:
    the floor is the user-configured command_poll_interval_seconds (so a
    fast cadence is honored but never tighter than the user asked), and the
    ceiling caps how long a misbehaving server can park us. When the field
    is missing (old server, or the error-path empty response), fall back to
    the floor — preserving the legacy fixed-cadence behavior."""
    raw_ms = response.get("pollIntervalMs") if response else None
    if not isinstance(raw_ms, (int, float)):
        return float(floor_s)
    seconds = raw_ms / 1000.0
    if seconds < floor_s:
        return float(floor_s)
    if seconds > COMMAND_POLL_CEILING_S:
        return float(COMMAND_POLL_CEILING_S)
    return float(seconds)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _revoked_ids(state: Any) -> set[str]:
    """The signing key ids revoked over the LAN, from a keystore state."""
    ids = getattr(state, "revoked_key_ids", None)
    return set(ids) if isinstance(ids, list | tuple | set) else set()


def _lan_paired_keys(state: Any) -> dict[str, str]:
    """The trusted keys of phones paired over the LAN, from a keystore state.

    Empty for anything that is not a real keystore state (tests pass mocks).
    """
    if isinstance(state, KeystoreState):
        return state.lan_paired_trusted_keys()
    return {}


def _tofu_open(state: Any) -> bool:
    """Whether an empty store may take an unsigned first key (svitgrid
    D-2336). Open for anything that is not a real keystore state: an install
    with no keystore keeps the behaviour it had."""
    if isinstance(state, KeystoreState):
        return not state.tofu_closed
    return True


async def process_command(
    *,
    command: dict[str, Any],
    api_client: SvitgridApiClient,
    api_key: str,
    trusted_public_keys_hex: dict[str, str],
    our_private_key: ec.EllipticCurvePrivateKey,
    our_signing_key_id: str,
    executor_version: str,
    keystore: SvitgridKeystore | None,
    executors_by_inverter: dict[str, BaseExecutor] | None = None,
    hass: HomeAssistant | None = None,
    entry: ConfigEntry | None = None,
    activity: Any | None = None,
    envelope_enforce: bool = False,
    ocpp_host: Any | None = None,
    device_id: str | None = None,
    tuya_host: Any | None = None,
    matter_host: Any | None = None,
) -> bool | asyncio.Task:
    """Process one command, from the poll or from an MQTT message. True when
    it was left alone, neither run nor acked, so that it can come again; a
    task when the command still runs beside the loop and acks when it ends
    (svitgrid P-159). Three dispatch arms:
      1. Internal trust commands (add_trusted_key, revoke_trusted_key) —
         update cache + keystore, ACK success.
      2. Dispatchable inverter commands — verify admin signature, dispatch
         to executor, ACK with executor result.
      3. Everything else — ACK with reason='unsupported'.

    Unlike B1, there is no empty-cache fallback. Signed commands against
    an empty cache are skipped (no ACK) — that's the correct security
    behavior for a freshly-installed add-on in a household whose admin
    keys haven't propagated yet (re-bootstrap to fetch them)."""
    cmd_id = command.get("commandId")
    if not cmd_id:
        _LOGGER.warning("Skipping command with no commandId: %s", command)
        return True
    cmd_type = command.get("command")

    # === Arm 0: charger commands (svitgrid D-3732) ===
    # The API sends a charger command in its own shape, `{commandId, type:
    # "evse_*", chargerId}` with no `command`, and takes its ack on the
    # charger route. It was skipped here as unsigned or acked on the wrong
    # route, so it waited for its expiry. Every one is acked now.
    charger_type = command.get("type")
    if cmd_type is None and isinstance(charger_type, str) and charger_type.startswith("evse_"):
        return await _process_charger_command(
            command=command,
            charger_type=charger_type,
            api_client=api_client,
            api_key=api_key,
            trusted_public_keys_hex=trusted_public_keys_hex,
            executor_version=executor_version,
            ocpp_host=ocpp_host,
            device_id=device_id or "",
        )

    # === Arm 1: Internal trust commands ===
    if cmd_type == ADD_TRUSTED_KEY_COMMAND:
        payload = command.get("payload") or {}
        key_id = payload.get("signingKeyId") if isinstance(payload, dict) else None
        if not key_id:
            _LOGGER.warning("Skipping malformed add_trusted_key %s: %s", cmd_id, payload)
            return True
        # A key revoked over the LAN stays revoked. The cloud cannot tell an
        # owner's approval from the app re-pushing a key it still lists as
        # approved, so only a LAN pairing the owner approves trusts it again.
        ks_state = await keystore.load() if keystore is not None else None
        if keystore is not None and key_id in _revoked_ids(ks_state):
            _LOGGER.warning(
                "Refusing add_trusted_key %s: key %s was revoked on this Home Assistant",
                cmd_id,
                key_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="key_revoked_locally",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False
        # The board's rules (svitgrid D-2336): a held key is a no-op success,
        # a new key needs a signature from a key held here, and an empty store
        # takes an unsigned first key only until it has held one.
        decision = decide_key_add(
            trusted_public_keys_hex,
            command,
            tofu_open=_tofu_open(ks_state),
            own_public_key_hex=public_key_to_hex(our_private_key.public_key()),
        )
        if decision.outcome == "reject":
            _LOGGER.warning(
                "Refusing add_trusted_key %s for key %s: %s", cmd_id, key_id, decision.reason
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason=decision.reason,
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False
        if decision.outcome == "proceed":
            trusted_public_keys_hex[key_id] = payload["publicKeyHex"]
            if keystore is not None:
                await keystore.update_trusted_keys_hex(dict(trusted_public_keys_hex))
            _LOGGER.info(
                "Added trusted key %s to cache (now %d keys)",
                key_id,
                len(trusted_public_keys_hex),
            )
        # Our OWN key arriving means the household just approved this
        # integration — the server fans an add_trusted_key out to every
        # executor when a key is approved, so this is the approval signal.
        # Clearing here costs nothing: no poll, no extra read, and it cannot
        # go stale the way a value captured at pairing would.
        if activity is not None and key_id == our_signing_key_id:
            activity.set_signing_key_approved(True)
            _LOGGER.info("This integration's signing key is now approved.")
        # The board's result fields, plus `addedKeyId`, which 0.34 and older
        # sent.
        result: dict[str, Any] = {
            "addedKeyId": key_id,
            "keyAdded": decision.outcome == "proceed",
            "keyId": decision.board_key_id,
        }
        if decision.outcome == "already_held":
            result["alreadyHeld"] = True
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            result=result,
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )
        return False

    if cmd_type == REVOKE_TRUSTED_KEY_COMMAND:
        payload = command.get("payload") or {}
        # The API sends `keyIdToRevoke` (key-management.ts,
        # trusted-device-revoke.ts), the name the edge firmware and the phone
        # harvester read. `signingKeyId` is what this handler read alone until
        # 2026-10-16, which skipped every cloud revoke as malformed.
        key_id = payload.get("keyIdToRevoke") or payload.get("signingKeyId")
        if not isinstance(key_id, str) or not key_id:
            _LOGGER.warning("Skipping malformed revoke_trusted_key %s: %s", cmd_id, payload)
            return True
        # Checked before the key goes: a phone that revokes its own key signs
        # with it (svitgrid D-2339). Reported, not enforced.
        key_auth = key_command_auth(trusted_public_keys_hex, command)
        trusted_public_keys_hex.pop(key_id, None)
        if keystore is not None:
            # Recorded as revoked, as a LAN revoke is, so that the server's
            # approved list cannot trust the key again on the next resync
            # while it still names it. Notifies the trust listeners, which
            # keep this poller's cache in step.
            await keystore.async_untrust_key(key_id)
        _LOGGER.info(
            "Revoked trusted key %s (now %d keys, signed=%s)",
            key_id,
            len(trusted_public_keys_hex),
            key_auth["signed"],
        )
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            result={"revokedKeyId": key_id, "keyRevoked": True},
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
            key_auth=key_auth,
        )
        return False

    if cmd_type == CLEAR_TRUSTED_KEYS_COMMAND:
        # The add-on has never run a clear, and the server stopped sending one
        # (#1560). It still says whether the clear was signed, as the board
        # does, so the API can count it.
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=False,
            rejected=True,
            reason="unsupported",
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
            key_auth=key_command_auth(trusted_public_keys_hex, command),
        )
        return False

    # === Arm 1c: set_cloud_endpoint (sub-project E) ===
    # Internal because the URL allow-list IS the trust boundary; an admin
    # signature would add nothing — only Svitgrid controls the two URLs
    # that pass `is_allowed_api_base`.
    #
    # Ordering (mirrors firmware D5's ce_apply_url):
    #   validate URL → probe new endpoint → ACK accordingly → apply
    # ACK now reflects TRUTH: probe-failed cases get rejected ACKs instead
    # of false success (E-fix: pre-flight probe, 2026-06-24).
    if cmd_type == SET_CLOUD_ENDPOINT_COMMAND:
        payload = command.get("payload") or {}
        url = payload.get("url")
        if not is_allowed_api_base(url):
            _LOGGER.warning(
                "set_cloud_endpoint rejected — url not in allow-list: %r",
                url,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="disallowed_url",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # YAML-config installs don't have a ConfigEntry to mutate — ACK
        # rejected (NOT success) so the cloud audit log accurately reflects
        # that this install can't auto-migrate. Operator falls back to
        # instructing the user to update the YAML config manually.
        if hass is None or entry is None:
            _LOGGER.warning(
                "set_cloud_endpoint rejected — no ConfigEntry (YAML install?). cmd_id=%s url=%s",
                cmd_id,
                url,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="yaml_config_no_entry",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # Pre-flight auth probe — mirrors firmware D5's ce_apply_url two-step.
        # Use the current api_client's session so we don't create a bare
        # aiohttp session; pass the api_key from our keystore/entry_data.
        from homeassistant.helpers import aiohttp_client  # noqa: PLC0415

        session = aiohttp_client.async_get_clientsession(hass)
        probe_ok = await probe_endpoint_auth(session, api_key=api_key, new_api_base=url)
        if not probe_ok:
            _LOGGER.error(
                "set_cloud_endpoint probe failed — new endpoint %s did not "
                "accept our api_key. Migration rejected. cmd_id=%s",
                url,
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="probe_failed",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # Probe succeeded — ACK SUCCESS on the ORIGINAL endpoint, THEN apply.
        # If apply came first, the reload would tear down the api_client
        # mid-flight and the ACK would never reach the cloud, leaving
        # cmd.status stuck in `delivered` forever (firmware D5 ack-restart-race,
        # same root cause). The probe has already proven the new endpoint works,
        # so ACK reflects truth.
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            result={"appliedUrl": url},
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )

        try:
            await apply_cloud_endpoint_change(hass, entry, url)
        except Exception:
            # ACK already sent as success — the cloud audit log will say
            # the migration succeeded, but the local apply just failed.
            # Operator must reconcile manually. Distinctive log message
            # for grep-based recovery: "set_cloud_endpoint apply failed".
            _LOGGER.exception(
                "set_cloud_endpoint apply failed AFTER successful ACK — "
                "integration still on old endpoint, cloud thinks migration "
                "done. cmd_id=%s url=%s manual recovery required.",
                cmd_id,
                url,
            )
        return False

    # === Arm 1c-bis: set_harvest_config (SP-D follow-up) ===
    # Internal (no admin signature required) — RBAC-gated at the API level
    # (household owner/admin); the command channel itself is the trust
    # boundary, same posture as set_cloud_endpoint/enable_island. Connection
    # fields only (ip/port/slaveId) — no register reads.
    #
    # Ordering (mirrors Arm 1c's set_cloud_endpoint):
    #   no ConfigEntry → reject → probe new ip:port → reject on probe-fail →
    #   ACK success THEN apply. ACK must go out BEFORE the apply/reload —
    # otherwise the reload tears down the api_client mid-flight and the ACK
    # never reaches the cloud, leaving cmd.status stuck in `delivered` forever
    # (same race as Arm 1c / Arm 1d).
    if cmd_type == SET_HARVEST_CONFIG_COMMAND:
        payload = command.get("payload") or {}
        ip, port = payload.get("ip"), payload.get("port")

        if hass is None or entry is None:
            _LOGGER.warning(
                "set_harvest_config rejected — no ConfigEntry (YAML install?). cmd_id=%s",
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="yaml_config_no_entry",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        if not await probe_modbus_reachable(ip, port):
            _LOGGER.error(
                "set_harvest_config probe failed — %s:%s not reachable. Change rejected. cmd_id=%s",
                ip,
                port,
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="probe_failed",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # Probe succeeded — ACK SUCCESS FIRST, THEN apply + reload.
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            result={"appliedConn": payload},
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )

        try:
            await apply_harvest_config_change(hass, entry, payload)
        except Exception:
            # ACK already sent as success — cloud audit log says the change
            # succeeded, but the local apply just failed. Operator must
            # reconcile manually. Distinctive log message for grep-based
            # recovery: "set_harvest_config apply failed".
            _LOGGER.exception(
                "set_harvest_config apply failed AFTER successful ACK — "
                "integration still on old connection, cloud thinks change "
                "applied. cmd_id=%s conn=%s manual recovery required.",
                cmd_id,
                payload,
            )
        return False

    # Arm: add_inverter — the app created an inverter in the cloud for a
    # station that is ALREADY paired, and this is the only thing that tells us.
    # The entry's inverter list is written once, at pairing, and no code path
    # re-reads it from the cloud; without this the new inverter renders on the
    # dashboard and is polled by nothing, with no error anywhere.
    #
    # Payload is the cloud's own inverter description, the same shape
    # /finalize returns in its `inverters` array, so one translation serves
    # both.
    if cmd_type == ADD_INVERTER_COMMAND:
        payload = command.get("payload") or {}
        inverter_id = payload.get("inverterId")

        if hass is None or entry is None:
            _LOGGER.warning(
                "add_inverter rejected — no ConfigEntry (YAML install?). cmd_id=%s", cmd_id
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="yaml_config_no_entry",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        if not inverter_id:
            _LOGGER.error("add_inverter rejected — payload names no inverterId. cmd_id=%s", cmd_id)
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="missing_inverter_id",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        existing = list(entry.data.get("inverters") or [])

        # Already here. The cloud retries any command whose ACK it did not see,
        # so this is the ordinary case on a flaky link — and appending twice
        # would poll the inverter twice and publish every reading twice.
        # SUCCESS rather than rejection: the requested state is the state we
        # are in, and an error here would show the owner a failure for
        # something that worked.
        if any(inv.get("inverter_id") == inverter_id for inv in existing):
            _LOGGER.info(
                "add_inverter: %s already configured — nothing to do. cmd_id=%s",
                inverter_id,
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=True,
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # The same cap /api/svitgrid/hello promises the app and the API
        # enforces at claim. Accepting past it is how an inverter ends up
        # stored and never polled.
        if len(existing) >= MAX_INVERTERS:
            _LOGGER.error(
                "add_inverter rejected — already carrying %d inverters. cmd_id=%s",
                len(existing),
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="too_many_inverters",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # ACK before apply/reload: the reload tears down the api_client
        # mid-flight, the same race the arms above avoid the same way.
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )
        await apply_add_inverter(hass, entry, inverter_entry_from_api(payload))
        return False

    # The owner deleted one of several inverters in the app: its Wi-Fi stick must
    # not be called any more. Another kind of inverter keeps the old behavior.
    if cmd_type == REMOVE_INVERTER_COMMAND and entry is not None:
        inverter_id = (command.get("payload") or {}).get("inverterId")
        existing = {i.get("inverter_id"): i for i in entry.data.get("inverters") or []}
        inverter = existing.get(inverter_id)
        if inverter_id and (inverter is None or is_eybond_harvest(inverter.get("harvest_config"))):
            # An entry without inverters has no poller that could hear of a new one.
            last = inverter is not None and len(existing) == 1
            # ACK before the reload, for the same race as above.
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=not last,
                rejected=True if last else None,
                reason="last_inverter" if last else None,
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            if inverter is not None and not last:
                _LOGGER.info("%s was deleted in the app. Its stick is let go", inverter_id)
                await apply_remove_inverter(hass, entry, inverter_id)
            return False

    # === Arm 1c-ter: set_read_source (relay <-> native harvest) ===
    # Internal (RBAC-gated at the API). Payload:
    #   { inverterId, mode: 'native'|'relay', harvestConfig?: {...camelCase...} }
    # native → probe the Modbus endpoint, then CREATE harvest_config on that
    # inverter; relay → CLEAR harvest_config (entity_map retained). ACK before
    # apply/reload (the reload tears down the api_client mid-flight — same race
    # as Arm 1c/1c-bis/1d).
    # relay mode is additionally guarded: an inverter with no (or empty)
    # entity_map is rejected with reason="no_entity_map" — nothing to relay
    # readings from, so applying the switch would leave it a dead relay.
    if cmd_type == SET_READ_SOURCE_COMMAND:
        payload = command.get("payload") or {}
        inverter_id = payload.get("inverterId")
        mode = payload.get("mode")

        if hass is None or entry is None:
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="yaml_config_no_entry",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        if not inverter_id or mode not in ("native", "relay"):
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="invalid_payload",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        configured_inverters = entry.data.get("inverters") or []
        target_inv = next(
            (inv for inv in configured_inverters if inv.get("inverter_id") == inverter_id),
            None,
        )
        if target_inv is None:
            _LOGGER.warning(
                "set_read_source rejected — inverter %s not configured on this entry. cmd_id=%s",
                inverter_id,
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="unknown_inverter",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # Finding I1: reverting to relay clears harvest_config and falls back
        # to relaying entity_map-driven sensor readings. An inverter with no
        # (or empty) entity_map has nothing to relay — applying the switch
        # would drop it into a dead relay (permanently offline) rather than
        # restore a working read path. Defense-in-depth: the API-side switch
        # endpoint and mobile UI should already prevent this, but a stale
        # mobile client or a direct API call must still be caught here.
        if mode == "relay" and not target_inv.get("entity_map"):
            _LOGGER.warning(
                "set_read_source (relay) rejected — inverter %s has no entity_map; "
                "reverting would leave it a dead relay. cmd_id=%s",
                inverter_id,
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="no_entity_map",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        harvest_config = None
        if mode == "native":
            hc_wire = payload.get("harvestConfig") or {}
            if not hc_wire.get("ip") or not hc_wire.get("port"):
                await _send_signed_ack(
                    api_client=api_client,
                    api_key=api_key,
                    command_id=cmd_id,
                    success=False,
                    rejected=True,
                    reason="invalid_payload",
                    our_private_key=our_private_key,
                    our_signing_key_id=our_signing_key_id,
                    executor_version=executor_version,
                )
                return False
            if not await probe_modbus_reachable(hc_wire["ip"], hc_wire["port"]):
                _LOGGER.error(
                    "set_read_source probe failed — %s:%s not reachable. cmd_id=%s",
                    hc_wire.get("ip"),
                    hc_wire.get("port"),
                    cmd_id,
                )
                await _send_signed_ack(
                    api_client=api_client,
                    api_key=api_key,
                    command_id=cmd_id,
                    success=False,
                    rejected=True,
                    reason="probe_failed",
                    our_private_key=our_private_key,
                    our_signing_key_id=our_signing_key_id,
                    executor_version=executor_version,
                )
                return False
            # snake-case for storage, through the same converter as /finalize
            # and add_inverter, with this arm's defaults for absent fields.
            harvest_config = {
                "protocol": "solarman_v5",
                "slave_id": 1,
                "model_id": None,
                "logger_serial": "",
                **harvest_config_from_api(hc_wire),
            }

        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            result={"mode": mode, "inverterId": inverter_id},
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )
        try:
            await apply_read_source_change(hass, entry, inverter_id, harvest_config)
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "set_read_source apply failed AFTER successful ACK — cmd_id=%s "
                "inverter=%s mode=%s manual recovery required.",
                cmd_id,
                inverter_id,
                mode,
            )
        return False

    # === Arm 1d: enable_island / disable_island ===
    # Trusted via the command channel (RBAC-gated at the API level — household
    # owner/admin + paid entitlement); no ECDSA admin-signature required.
    # enable_island: seed the island key + set cloud_ingest_enabled=False + reload.
    # disable_island: set cloud_ingest_enabled=True + reload; island key retained.
    if cmd_type in (ENABLE_ISLAND_COMMAND, DISABLE_ISLAND_COMMAND):
        if hass is None or entry is None:
            _LOGGER.warning(
                "%s rejected — no ConfigEntry (YAML install?). cmd_id=%s",
                cmd_type,
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="yaml_config_no_entry",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        payload = command.get("payload") or {}

        if cmd_type == ENABLE_ISLAND_COMMAND:
            island_key = payload.get("islandKey")
            # Apps from before the multi-device change send no deviceId.  Bucket
            # them together under a fixed id so their repeated setups reuse one
            # slot (preserving the old single-slot behaviour for those apps)
            # without evicting devices that DO identify themselves.
            #
            # `deviceId` is unvalidated end-to-end (the API hand-parses this
            # body with no schema — see household-island-mode.ts). It is used
            # directly as a dict key in async_add_island_key, so anything that
            # isn't a non-empty string must also fall back to "legacy":
            # dict/list would raise `TypeError: unhashable type` and crash the
            # command-poller loop for the whole add-on; an int/bool "works" in
            # memory but gets stringified by json.dump on persist, silently
            # losing the credential after a restart.
            raw_device_id = payload.get("deviceId")
            island_device_id = (
                raw_device_id if isinstance(raw_device_id, str) and raw_device_id else "legacy"
            )

            # `__legacy__` is reserved for the synthetic pre-0.16.0 row in the
            # roster (see keystore.py's async_revoke_island_key /
            # async_list_island_devices). A client pairing under it could hide
            # behind that row and make its key un-revocable, so it falls back
            # to the ordinary old-app bucket instead.
            if island_device_id == LEGACY_ISLAND_DEVICE_ID:
                island_device_id = "legacy"

            raw_label = payload.get("deviceLabel")
            island_device_label = raw_label if isinstance(raw_label, str) and raw_label else None
            paired_at = _now_iso()

            if not island_key:
                _LOGGER.warning(
                    "enable_island rejected — missing/empty islandKey. cmd_id=%s",
                    cmd_id,
                )
                await _send_signed_ack(
                    api_client=api_client,
                    api_key=api_key,
                    command_id=cmd_id,
                    success=False,
                    rejected=True,
                    reason="missing_island_key",
                    our_private_key=our_private_key,
                    our_signing_key_id=our_signing_key_id,
                    executor_version=executor_version,
                )
                return False

            # Without a keystore we cannot seed the island key. Applying the
            # cloud_ingest flip + reload anyway would bring the add-on up with
            # cloud-ingest OFF and NO island key → every island API call 401s
            # while the app believes island is active (unrecoverable without a
            # re-send). Reject BEFORE mutating entry so nothing half-applies.
            if keystore is None:
                _LOGGER.warning(
                    "enable_island rejected — keystore unavailable, cannot seed "
                    "island key. cmd_id=%s",
                    cmd_id,
                )
                await _send_signed_ack(
                    api_client=api_client,
                    api_key=api_key,
                    command_id=cmd_id,
                    success=False,
                    rejected=True,
                    reason="keystore_unavailable",
                    our_private_key=our_private_key,
                    our_signing_key_id=our_signing_key_id,
                    executor_version=executor_version,
                )
                return False

            await keystore.async_add_island_key(
                island_device_id,
                island_key,
                label=island_device_label,
                paired_at=paired_at,
            )

            # Honour the payload's cloudIngest so island can be enabled while
            # cloud upload keeps running ("store in HA *and* send to the
            # cloud"). This used to be hardcoded False, which silently
            # overrode that choice and left the household with no remote data.
            #
            # Strict `is True` rather than truthiness: absent (an API older
            # than this flag) and malformed values both fail CLOSED to pure
            # island, which is the pre-existing behaviour.
            cloud_ingest = payload.get("cloudIngest") is True
        else:
            # disable_island — island key intentionally retained in keystore
            cloud_ingest = True

        # ACK SUCCESS FIRST, THEN apply the config change + schedule the reload.
        # The reload's unload step cancels THIS poller task (the one suspended
        # at the ACK's network I/O); if we applied + reloaded first, the ACK
        # would be aborted mid-flight and the command's status would stick in
        # `delivered` forever. Same guard as set_cloud_endpoint (Arm 1c) — see
        # "If apply came first, the reload would tear down the api_client
        # mid-flight and the ACK would never reach the cloud". All reject-ACK
        # guards above already returned early before any mutation, so reaching
        # here means the apply is safe to promise.
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )

        new_data = {**entry.data, "cloud_ingest_enabled": cloud_ingest}
        # The reload below is the only one: skip the update listener's.
        update_entry_skipping_listener_reload(hass, entry, new_data)
        _LOGGER.info(
            "%s: cloud_ingest_enabled -> %s, reloading entry. cmd_id=%s",
            cmd_type,
            cloud_ingest,
            cmd_id,
        )
        hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
        return False

    # === Arm 1d-bis: set_cloud_ingest ===
    # Flips the cloud sender ONLY — island key and island routing untouched.
    # This is what makes "island + cloud" reachable (and revocable) after
    # pairing; enable_island/disable_island each pin the flag to one value and
    # so can never express it. Trusted via the command channel like its
    # neighbours (RBAC-gated at the API level).
    if cmd_type == SET_CLOUD_INGEST_COMMAND:
        if hass is None or entry is None:
            _LOGGER.warning(
                "set_cloud_ingest rejected — no ConfigEntry (YAML install?). cmd_id=%s",
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="yaml_config_no_entry",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        payload = command.get("payload") or {}
        enabled = payload.get("enabled")
        # Strict bool. A truthiness coerce would let a malformed payload
        # ("", 0, "false", None) silently flip where a household's data goes,
        # and absent-means-False would turn a garbled command into a data
        # blackout. Reject instead of guessing.
        if not isinstance(enabled, bool):
            _LOGGER.warning(
                "set_cloud_ingest rejected — 'enabled' must be a bool, got %r. cmd_id=%s",
                enabled,
                cmd_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="invalid_enabled",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            )
            return False

        # ACK BEFORE applying — the reload cancels this poller task while it is
        # suspended on the ACK's network I/O, so an apply-first ordering would
        # abort the ACK mid-flight and strand the command in `delivered`.
        # Same ordering rule as enable_island/disable_island above.
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=True,
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )

        new_data = {**entry.data, "cloud_ingest_enabled": enabled}
        # The reload below is the only one: skip the update listener's.
        update_entry_skipping_listener_reload(hass, entry, new_data)
        _LOGGER.info(
            "set_cloud_ingest: cloud_ingest_enabled -> %s, reloading entry. cmd_id=%s",
            enabled,
            cmd_id,
        )
        hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
        return False

    # === Arm 1e: poll_now ("Refresh now") ===
    # Internal (no admin signature) — the app queues this to force an immediate
    # reading, device-targeted like the edge firmware's poll_now.
    #
    # A direct-harvest inverter reads the logger itself on a cadence that
    # defaults to 300 s, so the refresh wakes its loop for ONE immediate poll
    # (refused while a poll is already in flight: the logger takes one
    # connection).
    #
    # Every inverter that is read here is read, whichever one the command names,
    # when that was not asked for lately: an older cloud sends one refresh per
    # add-on in 30 s. Now it sends one per inverter, so the commands that follow
    # wake only their own. Those on one logger or stick take turns there. The
    # named one goes first and decides the ACK; the log has the results of the
    # others, which come later. Without an inverterId all are read, and one read
    # that started is a success.
    #
    # An inverter behind a SmartESS Wi-Fi stick answers once its read starts.
    # When none can start (the stick is away, or a write holds it), the ACK is
    # a failure with the reason, and the app stops waiting (svitgrid D-3743).
    #
    # An entity-relay inverter has no trigger: it republishes HA sensor states
    # on its own cadence, and reading those states sooner would not make the
    # sensors fresher, so the command stays a plain ACK.
    #
    # Either way the ACK is what keeps the command from falling through to the
    # signature gate below and being dropped as "unsigned", which left
    # pendingCommandCount stuck > 0 and the poller re-skipping it every cycle.
    if cmd_type == POLL_NOW_COMMAND:
        target = (command.get("payload") or {}).get("inverterId")
        triggers = find_triggers(hass, None, getattr(entry, "entry_id", None))
        answer = partial(
            _send_signed_ack,
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )
        if not triggers:
            if _is_loading(hass, entry, target):
                # The command loop starts before the triggers are stored.
                await answer(success=False, rejected=False, reason="starting")
                return False
            _LOGGER.debug(
                "poll_now acknowledged (no direct-harvest inverter — HA republishes on "
                "cadence). cmd_id=%s",
                cmd_id,
            )
        if isinstance(target, str) and target not in triggers:
            _LOGGER.info("poll_now: %s is not read here. cmd_id=%s", target, cmd_id)
        requests = _request_reads(triggers, target)
        asked = [target] if isinstance(target, str) else list(requests)
        waited_for = {inv_id: requests[inv_id] for inv_id in asked if inv_id in requests}
        if not waited_for:
            await answer(success=True)
            return False
        # On a free stick the read starts at once, before a write that comes
        # next. On a busy one the wait must not hold up the next command.
        refresh = _beside_the_loop(
            _answer_refresh(triggers, waited_for, answer, cmd_id), entry, cmd_id
        )
        await asyncio.wait({refresh}, timeout=_REFRESH_HOLDS_S)
        return refresh

    # === Arm 1f: upload_logs ===
    # Internal (no admin signature), for parity with the ED-1. Ack at once and
    # upload in a task, as the board does: the ack says whether the upload
    # started, and the summary posted to the logs route carries the outcome.
    if cmd_type == UPLOAD_LOGS_COMMAND:
        payload = command.get("payload") or {}
        file_log = (hass.data.get(DOMAIN) or {}).get("file_log") if hass else None
        if file_log is None:
            reason = "no_log"
        elif _UPLOAD_LOCK.locked():
            reason = "busy"
        else:
            reason = window_error(payload, time.time())
        if reason is not None:
            _LOGGER.info("upload_logs refused: %s. cmd_id=%s", reason, cmd_id)
        else:
            hass.async_create_task(
                run_upload(
                    api_client=api_client,
                    api_key=api_key,
                    command_id=cmd_id,
                    from_ts=payload["from"],
                    to_ts=payload["to"],
                    root=hass.config.path(READINGS_DB_SUBDIR, LOG_SUBDIR),
                    flush=file_log.flush,
                )
            )
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=reason is None,
            result={"started": True} if reason is None else {"error": reason},
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
        )
        return False

    # === Arm 1g: the operator probe's unsigned reads (svitgrid D-4285) ===
    # read_inverter_settings, scan_registers and register_dump with no
    # signature. No owner signed them, so they run only through a read-only
    # window (function code 03, no write method), only on an SMG II inverter
    # on an EyBond collector, at most 12 an hour per inverter. A signed
    # command goes on to Arm 2 as before.
    if cmd_type in UNSIGNED_PROBE_COMMANDS and not command.get("signature"):
        probe = _beside_the_loop(
            _run_unsigned_probe(
                command=command,
                executors_by_inverter=executors_by_inverter,
                hass=hass,
                api_client=api_client,
                api_key=api_key,
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
            ),
            entry,
            cmd_id,
        )
        # A long scan does not hold up the commands of other inverters.
        await asyncio.wait({probe}, timeout=_PROBE_HOLDS_S)
        return probe

    # === Arms 2 and 3 require a verified admin signature ===
    sig = command.get("signature")
    sig_key_id = command.get("signingKeyId")
    signed_event_data = command.get("signedEventData")

    if not sig or not sig_key_id or signed_event_data is None:
        _LOGGER.warning("Skipping unsigned non-internal command %s", cmd_id)
        return True

    if not sig_key_id or sig_key_id not in trusted_public_keys_hex:
        _LOGGER.warning(
            "Skipping command %s — signingKeyId %s not in trusted keys (cache has %d)",
            cmd_id,
            sig_key_id,
            len(trusted_public_keys_hex),
        )
        return True

    if not verify_signed_command(trusted_public_keys_hex, sig_key_id, signed_event_data, sig):
        _LOGGER.warning("Skipping command %s — admin signature verification failed", cmd_id)
        return True

    # === Arm 2: Dispatchable commands ===
    # svitgrid D-4127: a Tuya Wi-Fi socket's `set_state` names the socket by
    # its Tuya id and takes the same envelope checks as the board runs before
    # a Zigbee `set_state`; the Tuya host switches it on the LAN.
    tuya_set_state = (
        cmd_type == "set_state" and tuya_host is not None and bool(command.get("tuyaDeviceId"))
    )
    # A rule or an event of an Anern on its Wi-Fi stick (svitgrid D-3743). Two
    # of its commands are for no other inverter of this add-on.
    rule_executor = _anern_rule_executor(cmd_type, command, executors_by_inverter)
    # A Matter Wi-Fi socket's names its Matter node, and takes the same checks.
    matter_set_state = (
        cmd_type == "set_state" and matter_host is not None and bool(command.get("matterNodeId"))
    )
    if (
        cmd_type in DISPATCHABLE_COMMANDS
        or tuya_set_state
        or matter_set_state
        or rule_executor is not None
    ):
        payload = command.get("payload") or {}
        inverter_id = payload.get("inverterId")
        # svitgrid D-1939: the signature covers `signedEventData` only, and
        # what runs is the unsigned `command` and `payload`. Check that the
        # verified envelope authorizes this command for this inverter while
        # it is still valid. Every failure rides on the ack as
        # `envelopeCheck`; the poll's `envelopeEnforce` decides whether it
        # refuses (the S3's ENVELOPE_ENFORCE_MASK). A planner delegation is
        # refused with the switch off too (svitgrid D-1714), since the
        # signature verified against a held trusted key. The validity checks
        # trust this host's clock; only the signed window waits for one.
        now_s = int(time.time())
        failed = envelope_failures(
            signed_event_data,
            str(cmd_type),
            inverter_id if isinstance(inverter_id, str) else "",
            now_s,
        )
        # svitgrid D-1714: the value check and the signed window. The window
        # waits for a clock known to be set (after 2025-01-01), as on the
        # board and the phone.
        value_failed = [
            f
            for f in value_bounds_failures(
                signed_event_data,
                str(cmd_type),
                value_bounds_target_id(command, str(cmd_type)),
                payload,
                datetime.fromtimestamp(now_s, UTC),
            )
            if f != "envelope_outside_window" or now_s >= _CLOCK_SET_EPOCH_S
        ]
        envelope_report = envelope_check_report(
            failed + value_failed, signed_event_data, str(cmd_type), sig_key_id, now_s
        )
        if envelope_report is not None:
            _LOGGER.warning(
                "Envelope check for %s (%s, command %s): %s",
                cmd_type,
                envelope_report["shape"],
                cmd_id,
                envelope_report["failed"],
            )
        action, refusal = envelope_verdict(
            failed,
            str(cmd_type),
            signed_event_data,
            LEVEL_SWITCH if envelope_enforce else LEVEL_OFF,
        )
        if action == ACTION_RETRY_LATER:
            # Neither run nor ack: the API delivers it again.
            return True
        # D-1714: a value outside the rule's signed limits, a command the
        # limits do not name, or a time outside the signed window is refused at
        # every level. `value_bounds_missing` is only reported.
        if action != ACTION_REFUSE and value_bounds_refusal(value_failed) is not None:
            action, refusal = ACTION_REFUSE, value_bounds_refusal(value_failed)
        # The poller receives a separate payload. Never authorize a manual
        # SMG write here, even when envelope checks are report-only. The same
        # holds for an Anenji GES write (D-3840).
        if action != ACTION_REFUSE and (
            is_manual_smg_write(cmd_type, payload) or is_manual_ges_write(cmd_type, payload)
        ):
            action, refusal = ACTION_REFUSE, "unsupported"
        # A rule of an Anern runs only when the signature names the command and
        # the inverter, at every level: `command` and `payload` are unsigned.
        if action != ACTION_REFUSE and rule_executor is not None:
            unnamed = next((f for f in failed if f in _NAMED_BY_THE_SIGNATURE), None)
            if unnamed is not None:
                action, refusal = ACTION_REFUSE, f"envelope_{unnamed}"
        # An SRNE schedule command (svitgrid D-4094) runs only the identity,
        # values and expected values its signature carries, at every level.
        if action != ACTION_REFUSE:
            schedule_refusal = srne_schedule_binding_failure(
                str(cmd_type), signed_event_data, payload
            )
            if schedule_refusal is not None:
                action, refusal = ACTION_REFUSE, schedule_refusal
        if action == ACTION_REFUSE:
            _LOGGER.warning("Refusing command %s (%s): %s", cmd_id, cmd_type, refusal)
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason=refusal,
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
                envelope_check=envelope_report,
            )
            return False
        if tuya_set_state:
            await _run_tuya_set_state(
                command=command,
                tuya_host=tuya_host,
                api_client=api_client,
                api_key=api_key,
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
                envelope_report=envelope_report,
            )
            return False
        if matter_set_state:
            await _run_matter_set_state(
                command=command,
                matter_host=matter_host,
                api_client=api_client,
                api_key=api_key,
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
                envelope_report=envelope_report,
            )
            return False
        # None inverter_id (missing from payload) also falls through to the
        # no-executor rejection below — .get(None) misses on a str-keyed dict.
        executor = (executors_by_inverter or {}).get(inverter_id)
        if executor is None:
            _LOGGER.warning(
                "Command %s (%s) for inverter %s has no executor; rejecting",
                cmd_id,
                cmd_type,
                inverter_id,
            )
            await _send_signed_ack(
                api_client=api_client,
                api_key=api_key,
                command_id=cmd_id,
                success=False,
                rejected=True,
                reason="no_executor_configured",
                our_private_key=our_private_key,
                our_signing_key_id=our_signing_key_id,
                executor_version=executor_version,
                envelope_check=envelope_report,
            )
            return False

        run = _run_on_executor(
            command=command,
            executor=executor,
            rule_executor=rule_executor,
            api_client=api_client,
            api_key=api_key,
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
            envelope_report=envelope_report,
        )
        if rule_executor is not None and rule_executor.waits_for_stick:
            # The commands of other inverters go on meanwhile. Those of this one
            # keep their order: the first step takes the place in its queue.
            beside = _beside_the_loop(run, entry, cmd_id)
            await asyncio.sleep(0)
            return beside
        await run
        return False

    # === Arm 3: Unrecognized command — reject as unsupported ===
    await _send_signed_ack(
        api_client=api_client,
        api_key=api_key,
        command_id=cmd_id,
        success=False,
        rejected=True,
        reason="unsupported",
        our_private_key=our_private_key,
        our_signing_key_id=our_signing_key_id,
        executor_version=executor_version,
    )
    return False


async def _run_on_executor(
    *,
    command: dict[str, Any],
    executor: BaseExecutor,
    rule_executor: Pi30RuleExecutor | None,
    api_client: SvitgridApiClient,
    api_key: str,
    our_private_key: ec.EllipticCurvePrivateKey,
    our_signing_key_id: str,
    executor_version: str,
    envelope_report: dict | None,
) -> None:
    """Runs a command that passed every check, and ACKs what it did."""
    cmd_id, cmd_type = command["commandId"], command.get("command")
    payload = command.get("payload") or {}
    success = True
    try:
        if rule_executor is not None:
            success, result = await rule_executor.dispatch_rule(cmd_id, cmd_type, payload)
        elif getattr(executor, "manual_only", None) is True:
            raise NotImplementedError("written only from the home network")
        # P2A A5: generic dispatch instead of hardcoded
        # set_battery_charge. BaseExecutor.dispatch routes unknown
        # command names to NotImplementedError so SmgIiExecutor (which
        # only knows set_battery_charge) keeps working unchanged;
        # YamlDispatcher overrides dispatch to handle all 4 commands.
        else:
            result = await executor.dispatch(cmd_type, payload)
    except NotImplementedError as err:
        _LOGGER.info(
            "Executor doesn't support %s — ACKing as unsupported",
            cmd_type,
        )
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=False,
            rejected=True,
            reason=f"unsupported: {err}",
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
            envelope_check=envelope_report,
        )
        return
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Executor failed on command %s", cmd_id)
        # A battery charge current failure carries the board's failed-ACK
        # result: a bare `error` code and the prev/target/verify it knew.
        ack_result = getattr(err, "ack", None)
        await _send_signed_ack(
            api_client=api_client,
            api_key=api_key,
            command_id=cmd_id,
            success=False,
            rejected=False,
            result=ack_result if isinstance(ack_result, dict) else None,
            reason=f"executor_error: {err}",
            our_private_key=our_private_key,
            our_signing_key_id=our_signing_key_id,
            executor_version=executor_version,
            envelope_check=envelope_report,
        )
        return
    await _send_signed_ack(
        api_client=api_client,
        api_key=api_key,
        command_id=cmd_id,
        success=success,
        result=result,
        our_private_key=our_private_key,
        our_signing_key_id=our_signing_key_id,
        executor_version=executor_version,
        envelope_check=envelope_report,
    )


def _anern_rule_executor(
    cmd_type: Any, command: dict[str, Any], executors_by_inverter: dict | None
) -> Pi30RuleExecutor | None:
    """The executor of an Anern on its Wi-Fi stick, for one of the signed rule
    commands. An Anern on an ED board has another executor, and takes none."""
    if cmd_type not in RULE_COMMANDS:
        return None
    inverter_id = (command.get("payload") or {}).get("inverterId")
    if not isinstance(inverter_id, str):
        return None
    executor = (executors_by_inverter or {}).get(inverter_id)
    return executor if isinstance(executor, Pi30RuleExecutor) else None


# The envelope checks that say what a signature was given for.
_NAMED_BY_THE_SIGNATURE = frozenset(
    {
        "authorized_commands_missing",
        "command_not_authorized",
        "inverter_id_missing",
        "inverter_mismatch",
    }
)


async def _run_unsigned_probe(
    *,
    command: dict[str, Any],
    executors_by_inverter: dict[str, BaseExecutor] | None,
    hass: HomeAssistant | None,
    api_client: SvitgridApiClient,
    api_key: str,
    our_private_key: ec.EllipticCurvePrivateKey,
    our_signing_key_id: str,
    executor_version: str,
) -> None:
    """Runs one of the operator probe's unsigned reads and acks it (D-4285).

    The answer has the ED-1 board's shape, plus ``modelId``; the API stores
    a settings read as the settings mirror. Every refusal acks false with its
    reason.
    """
    from .executors.smg_settings_executor import EybondSmgSettingsExecutor
    from .settings_sync import find_known_inverter, known_inverter_model_id

    cmd_id = command["commandId"]
    cmd_type = command["command"]
    payload = command.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    inverter_id = payload.get("inverterId")
    executor = (executors_by_inverter or {}).get(inverter_id) if inverter_id else None
    success = False
    result: dict[str, Any]
    if executor is None:
        result = {"rejected": True, "reason": "unknown_inverter"}
    elif not isinstance(executor, EybondSmgSettingsExecutor):
        result = {"rejected": True, "reason": "unsupported_inverter"}
    elif cmd_type == "scan_registers" and not (
        type(payload.get("startRegister")) is int and type(payload.get("count")) is int
    ):
        result = {"rejected": True, "reason": "bad_payload"}
    elif (refusal := PROBE_LIMITER.take(inverter_id)) is not None:
        result = refusal
    else:
        known = find_known_inverter(hass, inverter_id) if hass is not None else None
        model_id = known_inverter_model_id(known) if known else None
        try:
            success, result = await executor.run_probe(cmd_type, payload)
        except Exception as err:  # noqa: BLE001 — any collector failure is the ack's reason
            result = {"error": str(err) or type(err).__name__}
        else:
            if cmd_type == "register_dump":
                result = {**result, "inverterId": inverter_id}
            if model_id and cmd_type != "scan_registers":
                result = {**result, "modelId": model_id}
    if not success:
        _LOGGER.info("Unsigned %s %s for %s: %s", cmd_type, cmd_id, inverter_id, result)
    await _send_signed_ack(
        api_client=api_client,
        api_key=api_key,
        command_id=cmd_id,
        success=success,
        result=result,
        our_private_key=our_private_key,
        our_signing_key_id=our_signing_key_id,
        executor_version=executor_version,
    )


async def _run_tuya_set_state(
    *,
    command: dict[str, Any],
    tuya_host: Any,
    api_client: SvitgridApiClient,
    api_key: str,
    our_private_key: ec.EllipticCurvePrivateKey,
    our_signing_key_id: str,
    executor_version: str,
    envelope_report: dict | None,
) -> None:
    """Switches a Tuya Wi-Fi socket (svitgrid D-4127) and acks the result,
    with the reasons the phone acks: `unknown_socket`, `socket_not_found`,
    `key_refused` or `socket_timeout`."""
    from .tuya.host import TuyaCommandFailure

    cmd_id = command["commandId"]
    on = command.get("on")
    if not isinstance(on, bool):
        payload = command.get("payload")
        on = isinstance(payload, dict) and payload.get("on") is True
    ack = {
        "api_client": api_client,
        "api_key": api_key,
        "command_id": cmd_id,
        "our_private_key": our_private_key,
        "our_signing_key_id": our_signing_key_id,
        "executor_version": executor_version,
        "envelope_check": envelope_report,
    }
    try:
        result = await tuya_host.execute_set_state(
            str(command.get("smartDeviceId") or ""), on, command.get("ip") or None
        )
    except TuyaCommandFailure as err:
        _LOGGER.warning("Tuya set_state %s failed: %s", cmd_id, err.reason)
        await _send_signed_ack(success=False, rejected=False, reason=err.reason, **ack)
        return
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Tuya set_state %s failed", cmd_id)
        await _send_signed_ack(
            success=False, rejected=False, reason=f"executor_error: {err}", **ack
        )
        return
    await _send_signed_ack(success=True, result=result, **ack)


def _signed_socket_state(command: dict[str, Any]) -> bool | None:
    """The state a socket's `set_state` may set, or None to refuse it.

    A tap signs `on` and its `smartDeviceId` at the top level of the event, and
    an island event signs `on` under `payload`. What is signed runs, whatever
    the unsigned copies say. A rule's event signs neither, only that it may
    send `set_state`, so the command's own `payload.on` runs, as for a Tuya
    socket."""
    signed = command["signedEventData"]
    if signed.get("smartDeviceId", command.get("smartDeviceId")) != command.get("smartDeviceId"):
        return None
    stated = [
        part["on"]
        for part in (signed, signed.get("payload"))
        if isinstance(part, dict) and "on" in part
    ]
    if not stated:
        payload = command.get("payload")
        stated = [payload.get("on") if isinstance(payload, dict) else None]
    on = stated[0]
    return on if isinstance(on, bool) and all(value is on for value in stated) else None


async def _run_matter_set_state(
    *,
    command: dict[str, Any],
    matter_host: Any,
    api_client: SvitgridApiClient,
    api_key: str,
    our_private_key: ec.EllipticCurvePrivateKey,
    our_signing_key_id: str,
    executor_version: str,
    envelope_report: dict | None,
) -> None:
    """Switches a Matter Wi-Fi socket and acks the result: `unknown_socket`,
    `socket_not_found` or `socket_timeout` when it fails, `command_mismatch`
    when the signed event is for another socket or states no single value."""
    from .matter.adapter import MatterFailure

    cmd_id = command["commandId"]
    ack = {
        "api_client": api_client,
        "api_key": api_key,
        "command_id": cmd_id,
        "our_private_key": our_private_key,
        "our_signing_key_id": our_signing_key_id,
        "executor_version": executor_version,
        "envelope_check": envelope_report,
    }
    on = _signed_socket_state(command)
    if on is None:
        _LOGGER.warning("Refusing Matter set_state %s: command_mismatch", cmd_id)
        await _send_signed_ack(success=False, rejected=True, reason="command_mismatch", **ack)
        return
    try:
        result = await matter_host.execute_set_state(str(command.get("smartDeviceId") or ""), on)
    except MatterFailure as err:
        _LOGGER.warning("Matter set_state %s failed: %s", cmd_id, err.reason)
        await _send_signed_ack(success=False, rejected=False, reason=err.reason, **ack)
        return
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Matter set_state %s failed", cmd_id)
        await _send_signed_ack(
            success=False, rejected=False, reason=f"executor_error: {err}", **ack
        )
        return
    await _send_signed_ack(success=True, result=result, **ack)


async def _process_charger_command(
    *,
    command: dict[str, Any],
    charger_type: str,
    api_client: SvitgridApiClient,
    api_key: str,
    trusted_public_keys_hex: dict[str, str],
    executor_version: str,
    ocpp_host: Any | None,
    device_id: str,
) -> bool:
    """An `evse_ocpp` command goes to the OCPP host after its signature
    check (ocpp/command_check.py); the host acks it when the charger answers.
    Any other charger command, and an OCPP one with no host running, is
    acked as `unsupported`: this integration drives no other charger. True when
    it was left alone, as in `process_command`."""
    cmd_id = str(command["commandId"])

    async def _ack(body: dict[str, Any]) -> None:
        try:
            await api_client.ack_charger_command(
                api_key, cmd_id, {**body, "executorVersion": executor_version}
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Charger command %s: ack failed", cmd_id)

    if charger_type != OCPP_COMMAND_TYPE or ocpp_host is None:
        _LOGGER.warning("Charger command %s (%s): unsupported here", cmd_id, charger_type)
        await _ack({"status": "failed", "error": "unsupported"})
        return False
    refusal, report, retry_later = ocpp_command_check(
        command, trusted_public_keys_hex, device_id, int(time.time())
    )
    if retry_later:
        # No clock yet: neither sent nor acked; the API delivers it again.
        return True
    if refusal is not None:
        _LOGGER.warning("Refusing OCPP command %s: %s (%s)", cmd_id, refusal, report)
        await _ack(
            {"status": "failed", "error": refusal, **({"envelopeCheck": report} if report else {})}
        )
        return False
    await ocpp_host.handle_command(command, report)
    return False


# Commands that wait for a stick, or read long, while the command loop goes on, and their
# config entries.
_BESIDE_THE_LOOP: dict[asyncio.Task, str | None] = {}
_ANSWER_LIMIT_S = 30.0

# How long a refresh holds up the next command. One poll brings five at most.
_REFRESH_HOLDS_S = 1.0

# The same for a read of the operator probe.
_PROBE_HOLDS_S = 1.0

# An older cloud sends one refresh per add-on in 30 s. The first of two may take
# some seconds longer to arrive than the second.
_FULL_ROUND_S = 25.0


def _beside_the_loop(
    work: Coroutine[Any, Any, None], entry: ConfigEntry | None, cmd_id: str
) -> asyncio.Task:
    async def safely() -> None:
        try:
            await work
        except Exception:  # noqa: BLE001 - a key that was revoked stops the next poll
            _LOGGER.exception("Command %s could not be answered", cmd_id)

    task = asyncio.create_task(safely())
    _BESIDE_THE_LOOP[task] = getattr(entry, "entry_id", None)
    task.add_done_callback(_BESIDE_THE_LOOP.pop)
    return task


def _request_reads(
    triggers: dict[str, ReadNowTrigger], named: Any
) -> dict[str, asyncio.Future | None]:
    """Wake the read loops that a refresh is for, the named one first."""
    now = time.monotonic()
    if not isinstance(named, str) or any(
        now - trigger.round_at >= _FULL_ROUND_S for trigger in triggers.values()
    ):
        ordered = sorted(triggers, key=lambda inv_id: inv_id != named)
        for trigger in triggers.values():
            trigger.round_at = now
    else:
        ordered = [named] if named in triggers else []
    requests = {inv_id: triggers[inv_id].request() for inv_id in ordered}
    for inv_id, request in requests.items():
        if isinstance(named, str) and inv_id != named and request is not None:
            request.add_done_callback(partial(_log_read_with, inv_id, named))
    return requests


async def _answer_refresh(
    triggers: dict[str, ReadNowTrigger],
    requests: dict[str, asyncio.Future | None],
    answer: Callable[..., Awaitable[None]],
    cmd_id: str,
) -> None:
    """ACK a refresh once one of its reads starts, or none can."""
    reasons = await asyncio.gather(
        *(triggers[inv_id].started(request) for inv_id, request in requests.items())
    )
    not_started = {
        inv_id: reason
        for inv_id, reason in zip(requests, reasons, strict=True)
        if reason is not None
    }
    _LOGGER.info(
        "poll_now: immediate read requested for %s (already reading: %s, "
        "not started: %s). cmd_id=%s",
        list(requests),
        [inv_id for inv_id, request in requests.items() if request is None] or "none",
        not_started or "none",
        cmd_id,
    )
    ack: dict[str, Any] = {"success": True}
    if len(not_started) == len(requests):
        ack = {"success": False, "rejected": False, "reason": next(iter(not_started.values()))}
    await asyncio.wait_for(answer(**ack), _ANSWER_LIMIT_S)


def _is_loading(hass, entry, target: Any) -> bool:
    """Whether the setup of ``entry`` still runs, and ``target`` will be read here."""
    if hass is None or entry is None or entry.entry_id in (hass.data.get(DOMAIN) or {}):
        return False
    return any(
        inv.get("harvest_config") and (inv["inverter_id"] == target or not isinstance(target, str))
        for inv in entry.data.get("inverters") or []
    )


def _log_read_with(inverter_id: str, named: str, request: asyncio.Future) -> None:
    """The result of an inverter that a refresh of another one read too."""
    if request.cancelled():
        return
    outcome = request.result()
    _LOGGER.info(
        "poll_now: %s, read with %s: %s %s",
        inverter_id,
        named,
        outcome.get("outcome"),
        outcome.get("detail") or "",
    )


def signed_ack_body(
    *,
    command_id: str,
    success: bool,
    our_private_key: ec.EllipticCurvePrivateKey,
    our_signing_key_id: str,
    executor_version: str,
    result: dict | None = None,
    rejected: bool | None = None,
    reason: str | None = None,
    envelope_check: dict | None = None,
    key_auth: dict | None = None,
) -> dict[str, Any]:
    """Build + sign an ACK. commandId is FIRST in the signed payload
    (Plan A's enforceHaSignedAck requires it for replay protection).

    ``envelope_check`` (svitgrid D-1939) rides in the body OUTSIDE the
    signature: the API rebuilds the signed payload from the fixed ack fields
    only, so a signed one would fail verification.

    ``key_auth`` (svitgrid D-2339) is the board's `keyAuth` for a clear or
    revoke, and rides outside the signature for the same reason."""
    ack_fields: dict[str, Any] = {
        "success": success,
        "executorTime": _now_iso(),
        "executorVersion": executor_version,
    }
    if result is not None:
        ack_fields["result"] = result
    if rejected is not None:
        ack_fields["rejected"] = rejected
    if reason is not None:
        ack_fields["reason"] = reason

    signature = sign_payload({"commandId": command_id, **ack_fields}, our_private_key)
    return {
        **ack_fields,
        **({"envelopeCheck": envelope_check} if envelope_check else {}),
        **({"keyAuth": key_auth} if key_auth is not None else {}),
        "signature": signature,
        "signingKeyId": our_signing_key_id,
    }


async def _send_signed_ack(
    *, api_client: SvitgridApiClient, api_key: str, command_id: str, **ack: Any
) -> None:
    """Sends `signed_ack_body` of `ack`."""
    body = signed_ack_body(command_id=command_id, **ack)
    try:
        await api_client.ack_command(api_key=api_key, command_id=command_id, body=body)
    except CommandAckFailed:
        _LOGGER.exception("ACK for command %s rejected by server", command_id)


def _refusal_body(
    command_id: str, charger: bool, *, state: KeystoreState, executor_version: str, **fields: Any
) -> dict[str, Any]:
    """The ack of a command that direct_commands.py did not run, in the shape
    of its queue."""
    if charger:
        error = (fields.get("result") or {}).get("error") or fields.get("reason")
        return {"status": "failed", "error": error, "executorVersion": executor_version}
    return signed_ack_body(
        command_id=command_id,
        success=False,
        our_private_key=state.load_private_key(),
        our_signing_key_id=state.signing_key_id,
        executor_version=executor_version,
        **fields,
    )


async def run_loop(
    *,
    hass: HomeAssistant,
    api_client: SvitgridApiClient,
    keystore: SvitgridKeystore | None,
    trusted_public_keys_hex: dict[str, str] | None = None,
    executor_version: str = "0.2.0",
    integration_version: str | None = None,
    executors_by_inverter: dict[str, BaseExecutor] | None = None,
    interval_s: int = COMMAND_POLL_INTERVAL_S,
    entry_data: dict | None = None,
    wake_event: asyncio.Event | None = None,
    activity: Any = None,  # ActivityTracker; None acceptable
    lifecycle: Any = None,  # LifecycleState; None acceptable (keeps existing callers working)
    store: Any = None,  # store with async set_lifecycle; None acceptable
    entry: ConfigEntry | None = None,
    control: Any = None,  # MqttControlState; None acceptable
    ocpp_host: Any = None,  # ocpp.host.OcppHost; None on a host without OCPP
    tuya_host: Any = None,  # tuya.host.TuyaHost; None on a host without it
    matter_host: Any = None,  # matter.host.MatterHost; None on a host without it
    lan_ip: Any = None,  # async () -> str | None, sent as X-Lan-Ip
    direct: DirectCommands | None = None,  # None: every command comes from the poll
) -> None:
    """Polling coroutine. Exits when hass.is_stopping becomes True.

    `trusted_public_keys_hex` is a dict signingKeyId → publicKeyHex. Initially
    populated from the bootstrap response; mutated live when add_trusted_key /
    revoke_trusted_key commands arrive (persisted via keystore).

    When called from the config-entry path, `keystore` is None and `entry_data`
    carries the key material from ConfigEntry.data. In that case a transient
    KeystoreState is built on each iteration from entry_data (no persistence
    write-back; trust mutations are not persisted in Phase 1)."""
    _LOGGER.info("Command poller started (interval=%ss)", interval_s)
    # Mutable cache — shared across iterations so add/revoke live-mutations work.
    # Seeded once, from the keystore when there is one and from entry_data
    # otherwise. The keystore WINS whenever it holds anything: it is the live
    # trust store (add_trusted_key / revoke_trusted_key write straight to it),
    # whereas entry_data["trusted_keys"] is frozen at pairing and never updated.
    # Preferring it also honours revocation — falling back to the pairing
    # snapshot would resurrect a key the household had deliberately removed.
    if trusted_public_keys_hex is None:
        trusted_public_keys_hex = {}
        if keystore is not None:
            seed_state = await keystore.load()
            if seed_state is not None:
                trusted_public_keys_hex.update(seed_state.trusted_public_keys_hex)
        if not trusted_public_keys_hex and entry_data:
            for item in entry_data.get("trusted_keys", []):
                if isinstance(item, dict):
                    # `keyId` is the shape /finalize sends and config_flow
                    # stores verbatim. Reading only the other two spellings
                    # silently produced an empty cache on EVERY config-entry
                    # install, so every signed command was skipped after a
                    # reload with "not in trusted keys (cache has 0)".
                    kid = item.get("keyId") or item.get("signingKeyId") or item.get("key_id")
                    pub = item.get("publicKeyHex") or item.get("public_key_hex")
                    if kid and pub:
                        trusted_public_keys_hex[kid] = pub
    _LOGGER.info("Trusted admin keys loaded from local state: %d", len(trusted_public_keys_hex))

    # Follow the keystore from here on. A key revoked or trusted over the LAN
    # (island_lan.py, local pairing) changes only the keystore, and the copy
    # above would otherwise keep the old set until the entry reloads.
    _unsubscribe_trust = None
    if isinstance(keystore, SvitgridKeystore):
        _cache = trusted_public_keys_hex

        def _on_trust_change(keys: dict[str, str]) -> None:
            _cache.clear()
            _cache.update(keys)

        _unsubscribe_trust = keystore.subscribe_trust(_on_trust_change)
    try:
        await _run_loop_body(
            hass=hass,
            api_client=api_client,
            keystore=keystore,
            trusted_public_keys_hex=trusted_public_keys_hex,
            executor_version=executor_version,
            integration_version=integration_version,
            executors_by_inverter=executors_by_inverter,
            interval_s=interval_s,
            entry_data=entry_data,
            wake_event=wake_event,
            activity=activity,
            lifecycle=lifecycle,
            store=store,
            entry=entry,
            control=control,
            ocpp_host=ocpp_host,
            tuya_host=tuya_host,
            matter_host=matter_host,
            lan_ip=lan_ip,
            direct=direct,
        )
    finally:
        if direct is not None:
            direct.unbind()
        if _unsubscribe_trust is not None:
            _unsubscribe_trust()
        # The station may be home-only from now on: nothing more goes to the cloud.
        for task, entry_id in list(_BESIDE_THE_LOOP.items()):
            if entry_id == getattr(entry, "entry_id", None):
                task.cancel()


async def _run_loop_body(
    *,
    hass: HomeAssistant,
    api_client: SvitgridApiClient,
    keystore: SvitgridKeystore | None,
    trusted_public_keys_hex: dict[str, str],
    executor_version: str,
    integration_version: str | None,
    executors_by_inverter: dict[str, BaseExecutor] | None,
    interval_s: int,
    entry_data: dict | None,
    wake_event: asyncio.Event | None,
    activity: Any,
    lifecycle: Any,
    store: Any,
    entry: ConfigEntry | None,
    control: Any = None,
    ocpp_host: Any = None,
    tuya_host: Any = None,
    matter_host: Any = None,
    lan_ip: Any = None,
    direct: DirectCommands | None = None,
) -> None:
    """`run_loop` after the trusted keys are seeded: resync, then poll."""

    # Then repair from the server, which holds the authoritative set. Trusted
    # keys otherwise only ever arrive as pushed `add_trusted_key` commands with
    # no replay, so an install that lost its cache was deaf to every signed
    # command for good — the user saw a spinner that never resolved and no
    # error. This is the one call that gets it back, with nobody touching prod.
    _resync_state = {"at": None}

    async def _resync_trusted_keys(reason: str) -> None:
        """Bring the cache in line with the server's approved set, within
        the board's rules (svitgrid D-2336): a key the server no longer lists
        is dropped, but a key it lists and this store does not hold is never
        added, because the list carries no signature. A new key arrives as a
        signed `add_trusted_key`. The one exception is the board's
        trust-on-first-use: a store that has never held a key, or one a new
        pairing left empty, takes the whole list.

        Any failure (404 from an older API, network blip) leaves the existing
        cache untouched — a resync must never be able to disarm a working
        install."""
        _resync_state["at"] = asyncio.get_running_loop().time()
        api_key = (entry_data or {}).get("api_key")
        revoked: set[str] = set()
        lan_paired: dict[str, str] = {}
        ks_state = None
        if keystore is not None:
            ks_state = await keystore.load()
            if ks_state is not None:
                api_key = ks_state.api_key
                revoked = _revoked_ids(ks_state)
                lan_paired = _lan_paired_keys(ks_state)
        if not api_key:
            return
        try:
            keys = await api_client.get_trusted_keys(api_key)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Trusted-key resync (%s) failed, keeping the %d cached key(s): %s",
                reason,
                len(trusted_public_keys_hex),
                err,
            )
            return
        # The server never hears of a revoke made over the LAN, so its list
        # can still name a revoked key. Drop those, or a restart trusts it again.
        fetched = {
            k["keyId"]: k["publicKeyHex"]
            for k in keys
            if isinstance(k, dict)
            and k.get("keyId")
            and k.get("publicKeyHex")
            and k["keyId"] not in revoked
        }
        # A LAN pairing never reaches the server either, so its list lacks
        # the keys of phones paired over the LAN. Keep those, or a restart
        # with the cloud copy on takes control away from the phone.
        if fetched:
            fetched = {**fetched, **lan_paired}
        if fetched == trusted_public_keys_hex:
            return
        if not trusted_public_keys_hex:
            if not fetched:
                return
            if not _tofu_open(ks_state):
                _LOGGER.warning(
                    "Trusted-key resync (%s): the key store is empty and has held keys "
                    "before, so it takes none of the %d key(s) the cloud lists. Add the "
                    "Svitgrid integration again in Home Assistant to trust them.",
                    reason,
                    len(fetched),
                )
                return
            updated = dict(fetched)
        else:
            # An EMPTY set is the one answer that could silently disarm control
            # for a whole fleet if the endpoint ever got it wrong, and it is not
            # a response a real household produces (its own integration key is
            # approved too). Revocation keeps its own working push path
            # (`revoke_trusted_key`), so refusing to act here costs nothing and
            # removes the only way this repair could cause the outage it fixes.
            if not fetched:
                _LOGGER.warning(
                    "Trusted-key resync (%s) returned no approved keys; keeping the %d "
                    "cached key(s). Revocation arrives as revoke_trusted_key, not here.",
                    reason,
                    len(trusted_public_keys_hex),
                )
                return
            updated = {k: v for k, v in trusted_public_keys_hex.items() if k in fetched}
            unsigned = sorted(set(fetched) - set(trusted_public_keys_hex))
            if unsigned:
                _LOGGER.info(
                    "Trusted-key resync (%s): not trusting %d key(s) the cloud lists "
                    "without a signature: %s",
                    reason,
                    len(unsigned),
                    ", ".join(k[:12] for k in unsigned),
                )
            # The board refuses to revoke its last key (#1569 item 3), and a
            # resync that would drop every held key is the same lockout: the
            # store, now empty, could take no key again without a new pairing.
            if not updated:
                _LOGGER.warning(
                    "Trusted-key resync (%s): the cloud lists none of the %d held key(s); "
                    "keeping them. A key is removed with a signed revoke_trusted_key.",
                    reason,
                    len(trusted_public_keys_hex),
                )
                return
            if updated == trusted_public_keys_hex:
                return
        trusted_public_keys_hex.clear()
        trusted_public_keys_hex.update(updated)
        if keystore is not None:
            await keystore.update_trusted_keys_hex(dict(trusted_public_keys_hex))
        _LOGGER.info(
            "Trusted-key resync (%s): now %d approved key(s)",
            reason,
            len(trusted_public_keys_hex),
        )

    async def _run_command(
        command: dict[str, Any], *, state: KeystoreState, envelope_enforce: bool
    ) -> bool | asyncio.Task:
        """Every command goes through here, from the poll and from MQTT."""
        if activity is not None:
            activity.record_command(
                kind=str(command.get("command") or command.get("type") or "unknown"),
                payload=command.get("payload") or {},
                result=None,
                success=True,
            )
        # A signed command whose key we don't know is the exact
        # signature of a lost cache. Repair before judging it, so the
        # user's very first control action after the loss succeeds
        # instead of vanishing. Throttled: a household really can send
        # a command signed by a key we're right to reject, and that
        # must not turn into a request per command per poll.
        _sig_key_id = command.get("signingKeyId")
        if (
            _sig_key_id
            and command.get("signature")
            and _sig_key_id not in trusted_public_keys_hex
            and (
                _resync_state["at"] is None
                or asyncio.get_running_loop().time() - _resync_state["at"]
                >= TRUSTED_KEY_RESYNC_MIN_INTERVAL_S
            )
        ):
            await _resync_trusted_keys(f"unknown key {_sig_key_id[:12]}")
        return await process_command(
            command=command,
            api_client=direct.route if direct is not None else api_client,
            api_key=state.api_key,
            trusted_public_keys_hex=trusted_public_keys_hex,
            our_private_key=state.load_private_key(),
            our_signing_key_id=state.signing_key_id,
            executor_version=executor_version,
            keystore=keystore,  # type: ignore[arg-type]
            executors_by_inverter=executors_by_inverter,
            hass=hass,
            entry=entry,
            activity=activity,
            envelope_enforce=envelope_enforce,
            ocpp_host=ocpp_host,
            tuya_host=tuya_host,
            matter_host=matter_host,
            device_id=(entry_data or {}).get("edge_device_id"),
        )

    await _resync_trusted_keys("startup")

    while not hass.is_stopping and (lifecycle is None or lifecycle.active):
        next_interval_s = float(interval_s)  # floor; updated from each poll response
        try:
            if keystore is not None:
                state = await keystore.load()
                if state is None:
                    _LOGGER.error("Command poller: keystore empty; stopping loop")
                    return
            else:
                if not entry_data:
                    _LOGGER.error("Command poller: no keystore and no entry_data; stopping loop")
                    return
                from .keystore import KeystoreState  # local import avoids circular dep

                state = KeystoreState(
                    api_key=entry_data["api_key"],
                    public_key_hex=entry_data["public_key_hex"],
                    private_key_pem=entry_data["private_key_pem"],
                    signing_key_id=entry_data["signing_key_id"],
                    trusted_key_ids=list(trusted_public_keys_hex.keys()),
                    trusted_public_keys_hex=dict(trusted_public_keys_hex),
                )
            lan = None
            if lan_ip is not None:
                try:
                    lan = await lan_ip()
                except Exception:  # noqa: BLE001
                    lan = None
            if lan:
                resp = await api_client.poll_commands(
                    api_key=state.api_key, integration_version=integration_version, lan_ip=lan
                )
            else:
                resp = await api_client.poll_commands(
                    api_key=state.api_key, integration_version=integration_version
                )
            next_interval_s = _next_poll_interval_s(resp, interval_s)
            # svitgrid D-3732: a full poll carries the config, and with it the
            # OCPP chargers this host serves; a missing key clears them.
            config = resp.get("config") if isinstance(resp, dict) else None
            if ocpp_host is not None and isinstance(config, dict):
                await ocpp_host.apply_config(config.get("ocppChargers"))
            # svitgrid D-4127: and the Tuya Wi-Fi sockets this host controls.
            if tuya_host is not None and isinstance(config, dict):
                await tuya_host.apply_config(config.get("tuyaSockets"))
            # And the Matter ones it paired, with a pairing that waits for it.
            if matter_host is not None and isinstance(config, dict):
                await matter_host.apply_config(
                    config.get("matterSockets"), config.get("matterPairing")
                )
            # The poll carries the server's cadence too: the fallback when a
            # config push was lost, and the only cadence channel an
            # MQTT-primary install hears from between HTTP acks.
            if control is not None and isinstance(resp, dict):
                apply_cadence(control, resp)
            received_at = time.monotonic()
            run = partial(
                _run_command, state=state, envelope_enforce=resp.get("envelopeEnforce") is True
            )
            if direct is not None:
                await direct.bind(
                    Runner(
                        run=run,
                        refusal=partial(
                            _refusal_body, state=state, executor_version=executor_version
                        ),
                    )
                )
            for command in resp.get("commands", []):
                if direct is not None:
                    await direct.run_polled(command, received_at)
                else:
                    await run(command)
        except DeviceEvicted:
            # 410 Gone — owning household deleted. Authoritative eviction:
            # stop all command polling (matches ESP32 firmware behavior).
            _LOGGER.error(
                "Command poller: device key revoked (410); stopping. "
                "Re-pair the integration to resume."
            )
            if lifecycle is not None:
                lifecycle.deprovision("Device key revoked (owner household removed)", _now_iso())
                if store is not None:
                    await store.set_lifecycle(lifecycle.state, lifecycle.reason, lifecycle.since)
            return
        except DeviceStopped as e:
            _LOGGER.warning(
                "Command poller: server signaled stop (%s); stopping loop. "
                "Operator can re-enable the device and you can reload the "
                "integration to resume.",
                e.reason,
            )
            if lifecycle is not None:
                lifecycle.pause(str(e.reason), _now_iso())
                if store is not None:
                    await store.set_lifecycle(lifecycle.state, lifecycle.reason, lifecycle.since)
            return
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Command poll iteration failed; retrying next tick")
        # Sleep until the server-driven interval OR an MQTT wake-bell, whichever
        # comes first. next_interval_s reflects the latest poll's pollIntervalMs.
        if wake_event is not None:
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=next_interval_s)
                wake_event.clear()
            except TimeoutError:
                pass  # normal interval elapse — proceed to poll
        else:
            await asyncio.sleep(next_interval_s)
    _LOGGER.info("Command poller stopped")
