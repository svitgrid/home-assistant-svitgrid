"""Aiohttp wrapper for the Svitgrid cloud API. All errors mapped to typed
exceptions so callers can branch by meaning, not HTTP status code."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

import aiohttp


@lru_cache(maxsize=1)
def _integration_version() -> str | None:
    """The installed integration version (manifest.json next to this module),
    reported as `haVersion` on batch ingests so the cloud can census HA
    installs. Fail-open: any read/parse problem returns None and the field is
    simply omitted — version reporting must never break ingestion."""
    try:
        manifest = json.loads((Path(__file__).parent / "manifest.json").read_text())
        v = manifest.get("version")
        return str(v) if v else None
    except Exception:  # noqa: BLE001 — census is best-effort
        return None


async def async_integration_version(hass: Any) -> str | None:
    """`_integration_version` for callers on the event loop. The first call reads
    manifest.json in the executor — a read on the loop makes Home Assistant log
    a blocking-call warning with a stack trace — and every later one is a cache
    hit. async_setup and async_setup_entry warm it, so the sync call inside
    push_readings_batch never reads either."""
    if _integration_version.cache_info().currsize:
        return _integration_version()
    return await hass.async_add_executor_job(_integration_version)


def version_header(integration_version: str | None) -> dict[str, str]:
    """How a call says which build it is. The cloud takes silence for an old one."""
    return {"x-integration-version": integration_version} if integration_version else {}


_LOGGER = logging.getLogger(__name__)


class SvitgridApiError(Exception):
    """Base class for all API client errors."""


class BootstrapFailed(SvitgridApiError):
    """Generic bootstrap failure (5xx or unexpected response)."""


class AddInverterRefused(SvitgridApiError):
    """The cloud answered, and will not add this inverter."""

    def __init__(self, status: int, code: str | None, message: str, detail: dict) -> None:
        super().__init__(f"add_inverter refused (HTTP {status}, {code}): {message}")
        self.code = code
        self.message = message
        self.detail = detail


class DeviceNotFound(SvitgridApiError):
    """Device was not pre-associated, or the mobile app didn't open a bootstrap window."""


class PublicKeyMismatch(SvitgridApiError):
    """signingKeyId is already registered with a different publicKeyHex."""


class BootstrapWindowExpired(SvitgridApiError):
    """The 10-minute bootstrap window has closed; re-associate in the mobile app."""


class RateLimited(SvitgridApiError):
    """Too many bootstrap attempts for this deviceId."""


class LogUploadRefused(SvitgridApiError):
    """403 from the logs route: no upload_logs command for this device."""


class IslandLogsRefused(SvitgridApiError):
    """403/409 from island-logs/start; `error` is the server's code
    (closed, already_sent, not_island, not_your_box)."""

    def __init__(self, error: str, message: str | None = None) -> None:
        super().__init__(message or f"island_logs_start refused: {error}")
        self.error = error


class LogUploadFailed(SvitgridApiError):
    """Any other refusal of a log part or summary. `status` is the HTTP
    status and `error` the cloud's error code, when it sent one."""

    def __init__(self, message: str, status: int | None = None, error: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.error = error


class CommandAckFailed(SvitgridApiError):
    """POST /commands/:id/ack returned non-2xx."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class DeviceEvicted(SvitgridApiError):
    """Server returned 410 Gone on an authenticated poll — the device key was
    revoked (owning household deleted). Authoritative: callers must STOP
    polling, not retry."""


class ReadingRejected(SvitgridApiError):
    """`push_reading` got a 4xx (client error) on `/ingest/reading`.

    The payload is structurally wrong, incomplete, or unauthorized — retrying
    at the normal cadence just hammers the server with requests it will keep
    rejecting (each one still costs a Cloud Run request + auth read). Callers
    should back off HARD until the underlying config/firmware changes; the
    readings_publisher parks at its ceiling interval. Distinct from a 5xx /
    network blip, which is transient and returns None (normal-cadence retry)."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status


class SettingsSyncRejected(SvitgridApiError):
    """`sync_settings` got a 4xx (client error — e.g. 403 for a device that's
    unbound/evicted, or a validation rejection) on
    `/edge-devices/sync-settings`.

    Retrying every settings-sync cycle (every 5 min) just hammers the server
    with a request it will keep rejecting forever — the settings_sync loop
    backs this specific inverter off for several hours rather than retrying
    at the normal cadence. Distinct from a 5xx / transport error, which is
    transient and returns False (normal-cadence retry, unchanged behavior)."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status


class DeviceStopped(SvitgridApiError):
    """Server responded 200 with body `{stopped: true, stoppedReason: "..."}` on
    an authenticated request. An operator flipped `disabled: true` on this
    integration's edge-device doc — typically to evict a runaway/zombie poller.
    Callers should treat this as a graceful, soft eviction: stop polling/pushing
    and exit the loop. Recovery: operator clears the flag and the user reloads
    the integration."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SvitgridApiClient:
    """Thin wrapper around a shared aiohttp session."""

    def __init__(self, session: aiohttp.ClientSession, api_base: str) -> None:
        self._session = session
        self._base = api_base.rstrip("/")
        # The trusted-key store as the board reports it (`trustedKeyCount`,
        # `trustedKeyIdPrefixes`), sent as the batch's `telemetry` (svitgrid
        # D-2339). Set by setup and kept current by a keystore trust
        # listener; None sends no telemetry, as before.
        self.key_store_report: dict[str, Any] | None = None
        # How the holds of an Anern ended without a command, as `lastLocalRevert`
        # of an ED board. An older cloud drops the fields that it does not know.
        self.hold_ends: Callable[[], dict[str, Any] | None] | None = None

    async def bootstrap(
        self, device_id: str, public_key_hex: str, signing_key_id: str
    ) -> dict[str, Any]:
        url = f"{self._base}/api/v1/edge-devices/bootstrap"
        body = {
            "deviceId": device_id,
            "publicKeyHex": public_key_hex,
            "signingKeyId": signing_key_id,
        }
        async with self._session.post(url, json=body) as resp:
            if resp.status == 200:
                return await resp.json()
            if resp.status == 404:
                raise DeviceNotFound(await _err(resp))
            if resp.status == 409:
                raise PublicKeyMismatch(await _err(resp))
            if resp.status == 410:
                raise BootstrapWindowExpired(await _err(resp))
            if resp.status == 429:
                raise RateLimited(await _err(resp))
            raise BootstrapFailed(f"HTTP {resp.status}: {await _err(resp)}")

    async def push_reading(self, api_key: str, reading: dict[str, Any]) -> dict[str, Any] | None:
        """POST one reading. Returns the parsed response body on 2xx, else None.
        The caller (readings_publisher) uses `ingestIntervalMs` from the body
        to drive its adaptive sleep cadence."""
        url = f"{self._base}/api/v1/ingest/reading"
        async with self._session.post(url, headers={"x-api-key": api_key}, json=reading) as resp:
            if resp.status >= 500:
                # Transient (server outage / overload) — caller retries at the
                # normal cadence.
                _LOGGER.warning(
                    "push_reading failed (transient): status=%s body=%s",
                    resp.status,
                    await _err(resp),
                )
                return None
            if resp.status >= 400:
                # Hard client error (validation, auth, gone). Re-POSTing the
                # same payload won't help — raise so the caller backs off hard
                # instead of hammering once per cadence tick.
                body = await _err(resp)
                _LOGGER.warning("push_reading rejected: status=%s body=%s", resp.status, body)
                raise ReadingRejected(resp.status, body)
            try:
                body = await resp.json()
            except Exception:  # noqa: BLE001
                # 2xx with non-JSON body — log and treat as success with no
                # cadence hint (caller falls back to default).
                _LOGGER.debug("push_reading: 2xx with non-JSON body")
                return {}
            if isinstance(body, dict) and body.get("stopped") is True:
                raise DeviceStopped(str(body.get("stoppedReason") or "unknown"))
            return body

    async def poll_commands(
        self,
        api_key: str,
        integration_version: str | None = None,
        lan_ip: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base}/api/v3/executors/commands"
        # svitgrid D-1939: this build checks the signed envelope and refuses
        # what it does not authorize while the poll's `envelopeEnforce` is
        # true, as the board and the phone do. The API stamps
        # `envelopeCapable` from this header.
        headers = {
            "x-api-key": api_key,
            "X-Envelope-Enforced": "1",
            **version_header(integration_version),
        }
        # svitgrid D-3732: an OCPP charger's URL names this address; the API
        # stores it as the host's `lanIp`, as it does for an edge board.
        if lan_ip:
            headers["X-Lan-Ip"] = lan_ip
        async with self._session.get(url, headers=headers) as resp:
            if resp.status == 410:
                raise DeviceEvicted(await _err(resp))
            if resp.status >= 400:
                _LOGGER.warning(
                    "poll_commands failed: status=%s body=%s", resp.status, await _err(resp)
                )
                return {"commands": [], "serverTime": None}
            data = await resp.json()
            # Normalize: server sends `id` as the doc ID; downstream code
            # (command_poller.process_command) reads `commandId`. Aliasing
            # here keeps the wire format change contained at the boundary.
            for cmd in data.get("commands", []):
                if "id" in cmd and "commandId" not in cmd:
                    cmd["commandId"] = cmd["id"]
            if data.get("stopped") is True:
                raise DeviceStopped(str(data.get("stoppedReason") or "unknown"))
            return data

    async def get_trusted_keys(self, api_key: str) -> list[dict[str, Any]]:
        """Fetch the household's APPROVED admin keys — the authoritative set.

        The pull half of a design that was push-only: trusted keys normally
        arrive as `add_trusted_key` commands, and nothing ever re-sent them, so
        an executor that lost its cache stayed deaf to every signed command with
        no way back. Raises on any non-2xx (including 404 from an API that
        predates the route) so callers can keep whatever they already had —
        never treat a failed resync as "the household has no keys"."""
        url = f"{self._base}/api/v3/executors/trusted-keys"
        async with self._session.get(url, headers={"x-api-key": api_key}) as resp:
            if resp.status >= 400:
                raise SvitgridApiError(
                    f"get_trusted_keys failed: status={resp.status} body={await _err(resp)}"
                )
            data = await resp.json()
        keys = data.get("trustedKeys")
        if not isinstance(keys, list):
            raise SvitgridApiError(f"get_trusted_keys: malformed body {data!r}")
        return keys

    async def get_mqtt_token(self, api_key: str) -> dict[str, Any]:
        """Mint a short-lived JWT for the MQTT wake-bell broker. Returns
        `{token, expiresAt, broker: {host, port, topic}}`.

        `directCommands` (svitgrid P-159) holds the keys that commands over
        MQTT are checked with. Only an answer over HTTPS may carry it. The
        request names this version, because the server still has the old one
        stored after an update.

        The :id path parameter is informational — identity comes from the
        x-api-key header. The bridge maps the api-key to the Firestore
        edgeDevices doc id, which is what the wake topic keys on.

        Used by mqtt_wake.run_loop; called on initial connect and again
        on every reconnect (JWTs are short-lived and re-minted)."""
        # Path param value doesn't matter — server identifies the device
        # from x-api-key. Use a placeholder so the route matches.
        url = f"{self._base}/api/v3/edge-devices/_/mqtt-token"
        version = _integration_version()
        async with self._session.post(
            url,
            headers={"x-api-key": api_key},
            json={"version": version} if version else {},
        ) as resp:
            if resp.status >= 400:
                raise SvitgridApiError(f"mqtt-token failed: HTTP {resp.status}: {await _err(resp)}")
            data = await resp.json()
            if isinstance(data, dict) and "directCommands" in data:
                hops = [url, *(str(r.url) for r in resp.history), str(resp.url)]
                if not all(hop.startswith("https://") for hop in hops):
                    _LOGGER.warning("mqtt-token: direct command keys refused, not over https")
                    data = {k: v for k, v in data.items() if k != "directCommands"}
            return data

    async def report_island_status(
        self, api_key: str, inverters: list[dict[str, Any]]
    ) -> tuple[int, dict[str, Any] | None]:
        """POST the hourly island status (svitgrid D-1715). Returns the status
        and the parsed body for every answer, refusals included: each carries
        the `{nextReportAfterSec, stop}` directive the caller obeys. The body
        is None when it is not a JSON object."""
        url = f"{self._base}/api/v1/island-report"
        async with self._session.post(
            url, headers={"x-api-key": api_key}, json={"inverters": inverters}
        ) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:  # noqa: BLE001
                body = None
            if resp.status >= 400:
                _LOGGER.warning("island report refused: status=%s body=%s", resp.status, body)
            return resp.status, body if isinstance(body, dict) else None

    async def get_island_outage_schedule(self, api_key: str) -> dict[str, Any]:
        """GET the household's outage schedule (svitgrid D-2153).

        `{region, group, factual}`, `factual` holding only the household's
        group. Sends no readings. Raises on any non-2xx, including the 404 of
        an API that predates the route, so the caller keeps the last answer.
        `DeviceEvicted` on a 410: the key was revoked.
        """
        url = f"{self._base}/api/v1/island-outage-schedule"
        async with self._session.get(url, headers={"x-api-key": api_key}) as resp:
            if resp.status == 410:
                raise DeviceEvicted(await _err(resp))
            if resp.status >= 400:
                raise SvitgridApiError(
                    f"island outage schedule failed: status={resp.status} body={await _err(resp)}"
                )
            return await resp.json()

    async def post_ocpp_relay(self, api_key: str, body: dict[str, Any]) -> int:
        """POST a batch of OCPP relay events (svitgrid D-3732). Returns the
        HTTP status: the host drops a batch on 400 and keeps it otherwise."""
        url = f"{self._base}/api/v3/executors/ocpp-relay"
        async with self._session.post(url, headers={"x-api-key": api_key}, json=body) as resp:
            if resp.status >= 400:
                _LOGGER.warning("ocpp relay: status=%s body=%s", resp.status, await _err(resp))
            return resp.status

    async def ack_charger_command(self, api_key: str, command_id: str, body: dict[str, Any]) -> int:
        """POST a charger command's ack, `{status, error?, responseFrame?}`, to
        the route the board uses. Returns the HTTP status."""
        url = f"{self._base}/api/v3/executors/chargers/commands/{command_id}/ack"
        async with self._session.post(url, headers={"x-api-key": api_key}, json=body) as resp:
            if resp.status >= 400:
                _LOGGER.warning(
                    "charger ack %s: status=%s body=%s", command_id, resp.status, await _err(resp)
                )
            return resp.status

    async def get_tuya_key(
        self, api_key: str, smart_device_id: str
    ) -> tuple[int, dict[str, Any] | None]:
        """GET the local key of a Tuya Wi-Fi socket this integration controls
        (svitgrid D-4127). Returns the HTTP status and, on 200, the body
        `{tuyaDeviceId, localKey, protocolVersion}`. The caller keeps the key
        and never logs it."""
        url = f"{self._base}/api/v3/executors/smart-devices/{smart_device_id}/tuya-key"
        async with self._session.get(url, headers={"x-api-key": api_key}) as resp:
            if resp.status != 200:
                _LOGGER.warning("tuya key %s: status=%s", smart_device_id, resp.status)
                return resp.status, None
            return resp.status, await resp.json()

    async def post_tuya_readings(self, api_key: str, readings: list[dict[str, Any]]) -> int:
        """POST readings of the Wi-Fi sockets this integration controls: Tuya
        (svitgrid D-4127) and Matter. Returns the HTTP status."""
        url = f"{self._base}/api/v3/executors/smart-devices/readings"
        async with self._session.post(
            url, headers={"x-api-key": api_key}, json={"readings": readings}
        ) as resp:
            if resp.status >= 400:
                _LOGGER.warning("tuya readings: status=%s body=%s", resp.status, await _err(resp))
            return resp.status

    async def get_matter_setup_code(self, api_key: str, pairing_id: str) -> tuple[int, str | None]:
        """GET the setup code of a pending Matter pairing that names this
        integration as its host. Returns the HTTP status and, on 200, the
        code. The caller never logs or stores the code."""
        url = f"{self._base}/api/v3/executors/matter/pairing/{pairing_id}"
        async with self._session.get(url, headers={"x-api-key": api_key}) as resp:
            if resp.status != 200:
                _LOGGER.warning("matter pairing %s: status=%s", pairing_id, resp.status)
                return resp.status, None
            body = await resp.json()
            code = body.get("setupCode") if isinstance(body, dict) else None
            return resp.status, code if isinstance(code, str) else None

    async def post_matter_pairing_result(
        self, api_key: str, pairing_id: str, result: dict[str, Any]
    ) -> int:
        """POST how a Matter pairing ended: `{ok: true, nodeId, endpoint,
        powerEndpoint, vendorId, productId}` or `{ok: false, reason}`. A repeat
        is safe. Returns the HTTP status."""
        url = f"{self._base}/api/v3/executors/matter/pairing/{pairing_id}/result"
        async with self._session.post(url, headers={"x-api-key": api_key}, json=result) as resp:
            if resp.status >= 400:
                _LOGGER.warning("matter pairing result %s: status=%s", pairing_id, resp.status)
            return resp.status

    async def ack_command(self, api_key: str, command_id: str, body: dict[str, Any]) -> None:
        url = f"{self._base}/api/v3/executors/commands/{command_id}/ack"
        async with self._session.post(url, headers={"x-api-key": api_key}, json=body) as resp:
            if resp.status >= 400:
                raise CommandAckFailed(f"HTTP {resp.status}: {await _err(resp)}", resp.status)

    async def post_coredump(
        self, api_key: str, body: dict[str, Any], *, for_device_id: str
    ) -> tuple[int, dict[str, Any] | None]:
        """POST an island board's crash dump on its behalf (svitgrid D-2112).
        Returns the status and the parsed body for every answer, refusals
        included; the body is None when it is not a JSON object."""
        url = f"{self._base}/api/v1/edge-devices/coredump"
        payload = {**body, "forDeviceId": for_device_id}
        async with self._session.post(url, headers={"x-api-key": api_key}, json=payload) as resp:
            try:
                answer = await resp.json(content_type=None)
            except Exception:  # noqa: BLE001
                answer = None
            return resp.status, answer if isinstance(answer, dict) else None

    async def import_history(
        self,
        api_key: str,
        household_id: str,
        inverter_id: str,
        buckets: list[dict[str, Any]],
        *,
        grant: str | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """POST up to 288 island 5-minute buckets to the history import
        (svitgrid D-2102), by the device key, or by a history `grant` in its
        place (svitgrid D-2313, a local-only entry). Returns the status and the
        parsed body for every answer, refusals included; a dropped connection
        raises."""
        url = (
            f"{self._base}/api/v1/households/{household_id}/inverters/{inverter_id}/history-import"
        )
        return await self._post_answer(url, api_key, {"buckets": buckets}, grant=grant)

    async def import_history_totals(
        self,
        api_key: str,
        household_id: str,
        inverter_id: str,
        *,
        hours: list[dict[str, Any]] | None = None,
        days: list[dict[str, Any]] | None = None,
        grant: str | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """POST island hourly and daily totals to the history import's totals
        route (svitgrid D-2101). Same answer as `import_history`."""
        url = (
            f"{self._base}/api/v1/households/{household_id}/inverters/{inverter_id}"
            "/history-import/totals"
        )
        body: dict[str, Any] = {}
        if hours:
            body["hours"] = hours
        if days:
            body["days"] = days
        return await self._post_answer(url, api_key, body, grant=grant)

    async def _post_answer(
        self, url: str, api_key: str, body: dict[str, Any], *, grant: str | None = None
    ) -> tuple[int, dict[str, Any] | None]:
        headers = {"x-history-grant": grant} if grant else {"x-api-key": api_key}
        async with self._session.post(url, headers=headers, json=body) as resp:
            try:
                answer = await resp.json(content_type=None)
            except Exception:  # noqa: BLE001
                answer = None
            return resp.status, answer if isinstance(answer, dict) else None

    async def post_log_part(self, api_key: str, body: dict[str, Any]) -> None:
        """POST one upload_logs part to the logs route the ED-1 uses."""
        await self._post_log(api_key, body)

    async def post_log_summary(self, api_key: str, body: dict[str, Any]) -> None:
        """POST the upload_logs summary that closes the upload."""
        await self._post_log(api_key, body)

    async def _post_log(self, api_key: str, body: dict[str, Any]) -> None:
        url = f"{self._base}/api/v1/edge-devices/logs"
        async with self._session.post(url, headers={"x-api-key": api_key}, json=body) as resp:
            if resp.status == 403:
                raise LogUploadRefused(f"HTTP 403: {await _err(resp)}")
            if resp.status >= 400:
                code = None
                try:
                    payload = await resp.json()
                    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
                        code = payload["error"]
                except Exception:  # noqa: BLE001
                    pass
                raise LogUploadFailed(
                    f"HTTP {resp.status}: {code or '<no error code>'}",
                    status=resp.status,
                    error=code,
                )

    async def push_readings_batch(
        self, api_key: str, readings: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """POST a batch of readings. Returns parsed body on 2xx, None on 5xx
        (transient), raises ReadingRejected on 4xx (permanent)."""
        url = f"{self._base}/api/v1/ingest/readings"
        body: dict[str, Any] = {"readings": readings}
        # v0.15.3: report the integration version so the cloud can census HA
        # installs (server stamps edgeDevices.version only when it changes).
        ha_version = _integration_version()
        if ha_version:
            body["haVersion"] = ha_version
        if self.key_store_report is not None:
            body["telemetry"] = dict(self.key_store_report)
        if self.hold_ends is not None and (ends := self.hold_ends()):
            body["telemetry"] = body.get("telemetry", {}) | {"lastLocalRevert": ends}
        async with self._session.post(url, headers={"x-api-key": api_key}, json=body) as resp:
            if resp.status >= 500:
                _LOGGER.warning(
                    "push_readings_batch failed (transient): status=%s body=%s",
                    resp.status,
                    await _err(resp),
                )
                return None
            if resp.status == 410:
                raise DeviceEvicted(await _err(resp))
            if resp.status >= 400:
                body = await _err(resp)
                _LOGGER.warning(
                    "push_readings_batch rejected: status=%s body=%s", resp.status, body
                )
                raise ReadingRejected(resp.status, body)
            try:
                return await resp.json()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("push_readings_batch: 2xx with non-JSON body")
                return {}

    async def sync_settings(
        self,
        *,
        api_key: str,
        inverter_id: str,
        model_id: str,
        start_register: int,
        registers: list[int],
        battery_mode_register: int | None = None,
        read_at: str | None = None,
        read_chunks: list[list[int]] | None = None,
    ) -> bool:
        """POST one inverter's config-register block (TOU/work-mode mirror).

        Returns True on 2xx, False on 5xx or a transport error (transient —
        caller retries next cycle, unchanged from before). Raises
        [SettingsSyncRejected] on 4xx (permanent — e.g. the device's api-key
        no longer resolves to a bound household, so the same request would
        be rejected forever): the caller backs this inverter off instead of
        retrying every cycle, rather than looping on a request that can
        never succeed (the A2 permanent-403-loop gap)."""
        body = {
            "inverterId": inverter_id,
            "modelId": model_id,
            "startRegister": start_register,
            "registers": registers,
        }
        if battery_mode_register is not None:
            body["batteryModeRegister"] = battery_mode_register
        if read_at is not None and read_chunks:
            body["readAt"] = read_at
            body["readChunks"] = read_chunks
        return await self._post_settings(api_key, body)

    async def sync_smg_settings(
        self, *, api_key: str, inverter_id: str, model_id: str, body: dict
    ) -> bool:
        """Send a native EyBond sweep with the same disjoint blocks as Edge."""
        return await self._post_settings(
            api_key, {**body, "inverterId": inverter_id, "modelId": model_id}
        )

    async def sync_srne_settings(
        self, *, api_key: str, inverter_id: str, model_id: str, body: dict
    ) -> bool:
        """Send an SRNE settings read (svitgrid D-2304), the body an Edge board
        posts: ``{protocol: "srne", identity?, blocks}``."""
        return await self._post_settings(
            api_key, {**body, "inverterId": inverter_id, "modelId": model_id}
        )

    async def sync_pi30_settings(
        self, *, api_key: str, inverter_id: str, model_id: str, body: dict
    ) -> bool:
        """Send the settings of an Anern EVO behind its Wi-Fi stick (svitgrid
        D-3743): ``{protocol: "pi30", qpiri, qflag?, qmod?, qmchgcr?, qmuchgcr?,
        framing, collectorPn?}``, each reply as its text alone."""
        return await self._post_settings(
            api_key, {**body, "inverterId": inverter_id, "modelId": model_id}
        )

    async def _post_settings(self, api_key: str, body: dict) -> bool:
        url = f"{self._base}/api/v1/edge-devices/sync-settings"
        inverter_id = body["inverterId"]
        try:
            async with self._session.post(url, headers={"x-api-key": api_key}, json=body) as resp:
                if 200 <= resp.status < 300:
                    return True
                err_body = await _err(resp)
                if 400 <= resp.status < 500:
                    _LOGGER.warning(
                        "sync_settings rejected (permanent): status=%s body=%s inverter=%s",
                        resp.status,
                        err_body,
                        inverter_id,
                    )
                    raise SettingsSyncRejected(resp.status, err_body)
                _LOGGER.warning(
                    "sync_settings failed (transient): status=%s body=%s inverter=%s",
                    resp.status,
                    err_body,
                    inverter_id,
                )
                return False
        except SettingsSyncRejected:
            raise
        except Exception:  # noqa: BLE001 — any transport failure -> retry next cycle
            _LOGGER.warning(
                "sync_settings failed (transport error) inverter=%s", inverter_id, exc_info=True
            )
            return False

    async def get_preset(self, preset_id: str) -> dict | None:
        """GET a live preset (entityMap + version) from the public presets endpoint.

        Returns the parsed JSON dict on 200, or None on any non-200 status.
        The endpoint is public — no api-key header is required."""
        url = f"{self._base}/api/v1/ha-presets/{preset_id}"
        async with self._session.get(url) as resp:
            if resp.status == 200:
                return await resp.json()
            _LOGGER.debug("get_preset(%s) returned status=%s", preset_id, resp.status)
            return None

    async def get_register_spec(self, model_id: str) -> dict | None:
        """GET a register spec (registers + version) from the public register-specs endpoint.

        Returns the parsed JSON dict on 200, or None on any non-200 status.
        The endpoint is public — no api-key header is required."""
        url = f"{self._base}/api/v1/register-specs/{model_id}"
        async with self._session.get(url) as resp:
            if resp.status == 200:
                return await resp.json()
            # NOT debug: without a spec the direct-harvest loop publishes
            # nothing at all, for ever. A 404 means the model is not seeded in
            # the cloud; a 500 means it failed the API's own schema. Either way
            # the user's inverter goes dark and this is the only breadcrumb.
            _LOGGER.warning(
                "get_register_spec(%s) returned status=%s — this model has no usable "
                "register spec, so direct harvesting for it cannot start",
                model_id,
                resp.status,
            )
            return None

    async def add_inverter(
        self,
        *,
        api_key: str,
        preset_id: str | None = None,
        inverter: dict[str, Any] | None = None,
        integration_version: str | None = None,
        model_id: str | None = None,
        stick: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST /api/v1/ha/inverters — register an additional inverter under
        this add-on's edge device. Exactly one of preset_id / inverter.
        `model_id` is for a stick inverter whose preset names no model; one
        that the cloud does not know is a 400. `stick` is the number of a found
        stick (`stick_number`): the cloud continues the inverter that it knows
        by it, so `inverterId` can be an old id of any form.
        Returns {inverterId, entityMap, brand, model, phases, hasBattery,
        pvStrings, commands, presetId}."""
        if bool(preset_id) == bool(inverter):
            raise SvitgridApiError("add_inverter requires exactly one of preset_id or inverter")
        body: dict[str, Any] = {"presetId": preset_id} if preset_id else {"inverter": inverter}
        if model_id:
            body["modelId"] = model_id
        body.update(stick or {})
        url = f"{self._base}/api/v1/ha/inverters"
        headers = {"x-api-key": api_key, **version_header(integration_version)}
        async with self._session.post(url, headers=headers, json=body) as resp:
            if resp.status >= 400:
                try:
                    detail = await resp.json()
                except Exception:  # noqa: BLE001 -- not JSON, so no reason given
                    detail = None
                if resp.status < 500 and isinstance(detail, dict):
                    raise AddInverterRefused(
                        resp.status, detail.get("code"), str(detail.get("error") or ""), detail
                    )
                raise SvitgridApiError(
                    f"add_inverter failed: HTTP {resp.status}: {await _err(resp)}"
                )
            return await resp.json()

    async def island_logs_start(
        self,
        *,
        api_key: str,
        from_ts: int,
        to_ts: int,
        for_device_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """POST /api/v1/island-logs/start — returns the unfinished slices
        [{commandId, from, to}]. Raises IslandLogsRefused on 403/409."""
        body: dict[str, Any] = {"from": from_ts, "to": to_ts}
        if for_device_id:
            body["forDeviceId"] = for_device_id
        url = f"{self._base}/api/v1/island-logs/start"
        async with self._session.post(url, headers={"x-api-key": api_key}, json=body) as resp:
            if resp.status in (403, 409):
                code = ""
                try:
                    data = await resp.json()
                    if isinstance(data, dict) and isinstance(data.get("error"), str):
                        code = data["error"]
                except Exception:  # noqa: BLE001
                    pass
                raise IslandLogsRefused(code or f"http_{resp.status}")
            if resp.status >= 400:
                raise SvitgridApiError(
                    f"island_logs_start failed: HTTP {resp.status}: {await _err(resp)}"
                )
            data = await resp.json()
            slices = data.get("slices") if isinstance(data, dict) else None
            return slices if isinstance(slices, list) else []


async def _err(resp: aiohttp.ClientResponse) -> str:
    """Render a server error for logs. Includes the full JSON body so
    Zod's `details[]` (which names the offending fields) is visible — the
    previous `body.get("error", body)` form hid that array and forced
    every validation regression into a print-statement debug session."""
    try:
        body = await resp.json()
        return str(body)
    except Exception:  # noqa: BLE001
        return "<non-JSON body>"
