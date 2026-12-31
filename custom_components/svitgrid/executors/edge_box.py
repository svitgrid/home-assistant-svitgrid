"""Executor for an inverter read by an adopted edge box.

The integration has no write path of its own to such an inverter: the box
does. A dispatch becomes a command in the edge command queue, the box drains
it on its next poll (`GET /api/v3/executors/commands`, `edge_api.py`) and acks
it, and the executor answers with that ack. The phone's signature travels
untouched: the box checks it, and the integration holds no key the box trusts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..bms_roster import parse_semver
from ..eybond_at.pi30_settings import CLOSED_MODELS, LOCKED
from ..eybond_at.smg_settings import (
    BATTERY_A11,
    BATTERY_ROWS_MIN_S3,
    MANUAL_SMG_BY_KEY,
    OPTIONAL_MANUAL_WORDS,
    OUTPUT_AND_TIME_A11,
    P1_BULK,
    P1_CONTROLS,
    P1_MODES,
    P1_RATINGS,
    P1_USER,
    P2_CONTROLS,
    P2_RATINGS,
    PRIMARY_PRIORITIES,
    STRICT_A11_SETTINGS,
    WINDOW_BASE,
    WINDOW_FIELDS,
    WINDOW_GROUPS,
    BatteryNeed,
    BatteryRow,
    valid_manual_smg_target,
)
from ..harvest.brand_commands import brand_kind, is_smg_priority_inverter
from ..harvest.srne_settings import CATALOGUE as SRNE_CATALOGUE
from ..harvest.srne_settings import SRNE_MODELS
from ..settings_read_plan import ANENJI_MODELS, ANERN_MODELS
from ..settings_sync import SMG_IDENTITY_CONFLICT
from .base import BaseExecutor

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..edge_command_queue import EdgeCommandQueue
    from ..reading_store import ReadingStore

# Keep in sync with SMG_DISPLAY_MIN_S3 in the API. The first panel
# candidate is 2.195.0. The 2.194 release line lacks panel commands.
SMG_DISPLAY_MIN_S3 = (2, 195, 0)
SMG_OP2_MIN_S3 = (2, 196, 0)
SMG_RANGE_MIN_S3 = (2, 197, 0)
SMG_PROTECTION_MIN_S3 = (2, 199, 0)
SMG_CLASSIC_204_MIN_S3 = (2, 204, 0)
SMG_P1_MODE_MIN_S3 = (2, 202, 0)
SMG_P1_SWITCH_MIN_S3 = (2, 201, 0)
SMG_OUTPUT_MIN_S3 = (2, 200, 0)
# Output and charger priority by hand, refused under a priority profile.
SMG_PRIORITY_MIN_S3 = (2, 207, 0)
# Com A11 battery rows on protocols 3 to 6 (D-2304).
SMG_BATTERY_MIN_S3 = (2, 207, 0)
# The first S3 with an SRNE settings writer (svitgrid D-2304). The API's
# 409 FIRMWARE_TOO_OLD uses the same version.
SRNE_SETTINGS_MIN_S3 = (2, 207, 0)
_SRNE_SETTING_KEYS = frozenset(s.key for s in SRNE_CATALOGUE.settings)

# The commands the box refuses without a phone signature
# (`command_requires_signature`, firmware `command_auth.c`), vendored from the
# monorepo's `packages/inverter_protocol/fixtures/firmware_signed_commands.json`.
EDGE_SIGNED_COMMANDS = frozenset(
    {
        "apply_priority_profile",
        "clear_island_endpoint",
        "factory_reset",
        "permit_join",
        "restore_battery_charge",
        "restore_battery_charge_current",
        "restore_energy_pattern",
        "restore_gen_force",
        "restore_grid_charge_current",
        "restore_grid_charge_master",
        "restore_grid_charge_toggle",
        "restore_must_thresholds",
        "restore_p17_hold",
        "restore_peak_shaving",
        "restore_pi30_thresholds",
        "restore_priority_profile",
        "restore_sell_power_cap",
        "restore_smg_soc_thresholds",
        "restore_srne_schedule",
        "restore_solar_sell",
        "restore_work_mode",
        "set_battery_charge",
        "set_battery_charge_current",
        "set_energy_pattern",
        "set_gen_force",
        "set_grid_charge_current",
        "set_grid_charge_master",
        "set_grid_charge_toggle",
        "set_inverter_setting",
        "set_island_endpoint",
        "set_must_thresholds",
        "set_p17_hold",
        "set_peak_shaving",
        "set_pi30_thresholds",
        "set_sell_power_cap",
        "set_smg_soc_thresholds",
        "set_srne_schedule",
        "set_solar_sell",
        "set_state",
        "set_work_mode",
        "zigbee_factory_reset",
    }
)


class EdgeBoxExecutor(BaseExecutor):
    """Turns dispatches for one inverter into queued commands for its box."""

    relays_signature = True

    def __init__(
        self,
        queue: EdgeCommandQueue,
        device_id: str,
        inverter_id: str,
        *,
        ack_timeout_s: float = 90,
        store: ReadingStore | None = None,
        inverter: dict | None = None,
        settings_for: Callable[[str], Awaitable[dict | None]] | None = None,
    ) -> None:
        self._inverter = inverter
        # An Anern has settings of its own under the names of SMG II ones, and
        # no rule or calendar event writes to it (svitgrid D-3743).
        model_id = (inverter or {}).get("modelId")
        self._locked = model_id in CLOSED_MODELS
        # `dispatch` tells why a locked model takes nothing.
        self.manual_only = model_id in ANERN_MODELS and not self._locked
        self._settings_for = settings_for
        self._store = store
        self._queue = queue
        self._device_id = device_id
        self._inverter_id = inverter_id
        self._ack_timeout_s = ack_timeout_s

    async def set_battery_charge(self, payload: dict[str, Any]) -> dict[str, Any]:
        # The legacy entry point carries no signature, so the box would refuse it.
        return await self.dispatch("set_battery_charge", payload)

    async def dispatch(
        self,
        command_name: str,
        payload: dict[str, Any],
        *,
        signing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Queue the command and wait for the box's ack.

        Returns the ack's `result` plus `commandId`, the queued command's id: a
        `restore_priority_profile` names the apply it undoes by it. Raises `PermissionError("unsigned_write")`
        for a signed-only command without a signature (the box would refuse it,
        so it is never queued), `NotImplementedError(reason)` when the box
        rejects it as unsupported, `RuntimeError(reason)` on any other failure
        and `TimeoutError("edge_ack_timeout")` when no ack comes in time.
        For a model that takes no write it raises what the box would answer,
        `RuntimeError("pi30_locked")`, and queues nothing.
        """
        if self._locked and command_name in EDGE_SIGNED_COMMANDS:
            raise RuntimeError(LOCKED)
        if signing is None and command_name in EDGE_SIGNED_COMMANDS:
            raise PermissionError("unsigned_write")
        # Cancelling an event restores the priorities without running the
        # scheduler's capability check. Recheck the latest map before queuing.
        if (
            command_name in ("apply_priority_profile", "restore_priority_profile")
            and self._inverter is not None
            and is_smg_priority_inverter(self._inverter)
            and self._settings_for is not None
        ):
            if command_name == "restore_priority_profile":
                prev = payload.get("prev")
                if not isinstance(prev, dict) or prev.get("protocol") != "smg2":
                    raise NotImplementedError("unsupported_priority_profile")
            settings = await self._settings_for(self._inverter_id)
            if brand_kind(self._inverter, settings) != "priority":
                raise NotImplementedError("unsupported_priority_profile")
        if (
            command_name in ("set_srne_schedule", "restore_srne_schedule")
            or command_name == "set_inverter_setting"
            and payload.get("setting") in _SRNE_SETTING_KEYS
        ) and (self._inverter is not None and self._inverter.get("modelId") in SRNE_MODELS):
            # Relayed unchanged: the board checks the identity, the bounds and
            # the priority profile itself. An older board has no SRNE writer,
            # and no schedule writer (svitgrid D-4094).
            state = (
                await self._store.get_edge_box_state(self._device_id)
                if self._store is not None
                else None
            )
            version = parse_semver(state.get("version")) if isinstance(state, dict) else None
            if version is None or version < SRNE_SETTINGS_MIN_S3:
                raise NotImplementedError("unsupported_srne_firmware")
        protection = False
        require_readback = False
        if (
            command_name == "set_inverter_setting"
            and not self.manual_only
            and payload.get("setting")
            in (
                "backlight",
                "autoReturn",
                "buzzerModeA11",
                "powerSavingA11",
                *MANUAL_SMG_BY_KEY,
            )
        ):
            state = (
                await self._store.get_edge_box_state(self._device_id)
                if self._store is not None
                else None
            )
            version = parse_semver(state.get("version")) if isinstance(state, dict) else None
            manual = MANUAL_SMG_BY_KEY.get(payload["setting"])
            minimum = SMG_DISPLAY_MIN_S3
            window = WINDOW_BASE.get(payload["setting"])
            battery = manual if isinstance(manual, BatteryRow) else None
            classic = manual in P1_CONTROLS or manual in P2_CONTROLS or battery is not None
            # Output and charger priority (D-2304): the S3 also refuses one
            # while a priority profile holds the inverter or owes a restore.
            priority = manual in PRIMARY_PRIORITIES
            protection = classic or priority or manual in STRICT_A11_SETTINGS
            require_readback = (
                window is not None
                or classic
                or priority
                or manual in OUTPUT_AND_TIME_A11
                or manual in BATTERY_A11
            )
            if priority:
                minimum = SMG_PRIORITY_MIN_S3
            elif battery is not None:
                minimum = BATTERY_ROWS_MIN_S3
            elif manual in BATTERY_A11:
                minimum = SMG_BATTERY_MIN_S3
            elif window is not None:
                minimum = (2, 206, 0) if manual in P2_CONTROLS else (2, 203, 0)
            elif manual == P1_BULK or manual in P2_RATINGS:
                minimum = (2, 205, 0)
            elif manual in P1_RATINGS or manual in P2_CONTROLS:
                minimum = SMG_CLASSIC_204_MIN_S3
            elif manual in P1_MODES:
                minimum = SMG_P1_MODE_MIN_S3
            elif classic:
                minimum = SMG_P1_SWITCH_MIN_S3
            elif require_readback:
                minimum = SMG_OUTPUT_MIN_S3
            elif protection:
                minimum = SMG_PROTECTION_MIN_S3
            elif manual:
                minimum = (
                    SMG_RANGE_MIN_S3 if manual.address in OPTIONAL_MANUAL_WORDS else SMG_OP2_MIN_S3
                )
            if version is None or version < minimum:
                raise NotImplementedError("unsupported_lcd_firmware")
            # The queue adds the adopted inverter ID. Never redirect a signed
            # panel command to a different inverter or a replacement board.
            event = signing.get("signedEventData") if signing else None
            model = self._inverter.get("modelId") if self._inverter else None
            if (
                not isinstance(model, str)
                or (manual and not valid_manual_smg_target(payload))
                or model not in ANENJI_MODELS
                or not self._inverter_id
                or payload.get("inverterId") != self._inverter_id
                or not isinstance(event, dict)
                or event.get("inverterId") != self._inverter_id
                or event.get("deviceId") != self._device_id
                or (
                    window is not None
                    and any(
                        (k in event) != (k in payload)
                        or type(event.get(k)) is not type(payload.get(k))
                        or event.get(k) != payload.get(k)
                        for k in (
                            "protocolNumber",
                            "deviceType",
                            "firmware",
                            "setting",
                            "value",
                            *WINDOW_FIELDS,
                        )
                    )
                )
                or (
                    (priority or battery is not None)
                    and any(
                        (k in event) != (k in payload)
                        or type(event.get(k)) is not type(payload.get(k))
                        or event.get(k) != payload.get(k)
                        for k in ("protocolNumber", "deviceType", "firmware", "setting", "value")
                    )
                )
                or (
                    classic
                    and battery is None
                    and any(
                        type(event.get(k)) is not type(payload[k]) or event[k] != payload[k]
                        for k in ("protocolNumber", "deviceType", "firmware", "setting", "value")
                    )
                )
            ):
                raise NotImplementedError("unsupported_panel_target")
        if (
            command_name == "set_inverter_setting"
            and self._settings_for is not None
            and self._inverter
            and self._inverter.get("modelId") in ANENJI_MODELS
        ):
            settings = await self._settings_for(self._inverter_id)
            if settings and settings.get("kind") == SMG_IDENTITY_CONFLICT:
                raise NotImplementedError("unsupported_panel_target")
            if protection:
                identity = (
                    settings.get("body") if settings and settings.get("kind") == "smg" else None
                )
                if (
                    not isinstance(identity, dict)
                    or ("firmware" in payload) != ("firmware" in identity)
                    or any(
                        field not in identity
                        or type(identity[field]) is not type(payload[field])
                        or identity[field] != payload[field]
                        for field in ("protocolNumber", "deviceType", "firmware")
                        if field in payload
                    )
                ):
                    raise NotImplementedError("unsupported_panel_target")
                if require_readback:
                    blocks = identity.get("blocks")
                    # A stored operating state cannot prove standby. The S3
                    # checks register 201 immediately before changing a rating.
                    expected = (
                        {
                            item.address: payload[field]
                            for item, field in zip(
                                WINDOW_GROUPS[window], WINDOW_FIELDS, strict=True
                            )
                        }
                        if window is not None
                        else {}
                    )
                    if battery is not None:
                        # The S3 rechecks the type and every relation live.
                        required = {battery.address: battery}
                        type_address = battery.spec.battery_type_address
                        if battery.address != type_address:
                            required[type_address] = BatteryNeed(battery)
                    elif manual == P1_BULK:
                        required = {322: P1_USER, 330: P1_BULK}
                    elif manual in P1_RATINGS or manual in P2_RATINGS:
                        pair = P1_RATINGS if manual in P1_RATINGS else P2_RATINGS
                        required = {rating.address: rating for rating in pair}
                    elif window is not None:
                        required = {field.address: field for field in WINDOW_GROUPS[window]}
                    else:
                        required = {manual.address: manual}
                    seen = set()
                    for block in blocks if isinstance(blocks, list) else []:
                        if (
                            not isinstance(block, dict)
                            or type(block.get("startRegister")) is not int
                            or not isinstance(block.get("registers"), list)
                        ):
                            raise NotImplementedError("unsupported_panel_target")
                        for address, word in enumerate(block["registers"], block["startRegister"]):
                            if address not in required:
                                continue
                            if (
                                address in seen
                                or type(word) is not int
                                or not required[address].contains(word)
                                or (window is not None and word != expected[address])
                            ):
                                raise NotImplementedError("unsupported_panel_target")
                            seen.add(address)
                    if seen != required.keys():
                        raise NotImplementedError("unsupported_panel_target")
        elif protection:
            raise NotImplementedError("unsupported_panel_target")
        command_id = await self._queue.async_enqueue(
            self._device_id,
            command_name,
            {**payload, "inverterId": self._inverter_id},
            signing=signing,
            inverter_id=self._inverter_id,
            source="executor",
        )
        row = await self._queue.async_wait(command_id, self._ack_timeout_s)
        if row is None:
            # The box was forgotten while the command waited.
            raise RuntimeError("edge_box_forgotten")
        if row["state"] == "success":
            if require_readback:
                result = row.get("result")
                actual = result.get("readBack") if isinstance(result, dict) else None
                if (
                    type(actual) not in (int, float)
                    or actual != payload["value"]
                    or result.get("ok") is not True
                ):
                    return {
                        "ok": False,
                        "readBack": None,
                        "message": "Unconfirmed SMG write",
                        "commandId": command_id,
                    }
            return {**(row["result"] or {}), "commandId": command_id}
        if row["state"] == "failed":
            # The box puts a refusal in the ack's `result`, as `{rejected:
            # true, reason}` (`ack_command_rejected`, zigbee_poller.c), and
            # sends no top-level reason (svitgrid D-2323).
            result = row["result"] if isinstance(row["result"], dict) else {}
            result_reason = result.get("reason")
            reason = (
                row["reason"]
                or (result_reason if isinstance(result_reason, str) and result_reason else None)
                or "edge_command_failed"
            )
            rejected = row["rejected"] or result.get("rejected") is True
            if rejected and reason.startswith("unsupported"):
                raise NotImplementedError(reason)
            raise RuntimeError(reason)
        raise TimeoutError("edge_ack_timeout")
