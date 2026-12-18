"""The EdgeBoxExecutor (edge island, Phase 2, Task 10, svitgrid#1230).

An inverter read by an adopted edge box has no local write path: its commands
go into the edge command queue, the box drains them on its next poll and acks
them. The executor waits for that ack and answers like any other executor, so
the scheduler's `_reason_for` and the commands view need no edge branch. The
phone's signature travels untouched; a write the box would refuse unsigned is
never queued.
"""

from __future__ import annotations

import asyncio

import pytest

from custom_components.svitgrid.edge_command_queue import EdgeCommandQueue
from custom_components.svitgrid.executors.edge_box import EdgeBoxExecutor
from custom_components.svitgrid.harvest.event_scheduler_loop import _reason_for

SIGNING = {"signedEventData": '{"a":1}', "signature": "MEUC", "signingKeyId": "phone-1"}


async def _queue(tmp_path) -> EdgeCommandQueue:
    queue = EdgeCommandQueue(str(tmp_path / "edge_commands.db"), None)
    # Create the database before the executor and the box open it at once.
    await queue.async_pending_count("EC-1")
    return queue


async def _box_acks(queue: EdgeCommandQueue, device_id: str, **ack) -> dict:
    """Play the box: wait for the next poll to hand a command out, then ack it."""
    for _ in range(200):
        row = await queue.async_next_pending(device_id)
        if row is not None:
            await queue.async_ack(row["id"], device_id=device_id, **ack)
            return row
        await asyncio.sleep(0.01)
    raise AssertionError("the executor never queued a command")


async def test_dispatch_enqueues_with_inverter_id_and_signing(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    _, row = await asyncio.gather(
        executor.dispatch("set_work_mode", {"mode": 1}, signing=SIGNING),
        _box_acks(queue, "EC-1", success=True, result={}, rejected=None, reason=None),
    )

    assert row["device_id"] == "EC-1"
    assert row["inverter_id"] == "inv-1"
    assert row["command"] == "set_work_mode"
    assert row["payload"] == {"mode": 1, "inverterId": "inv-1"}
    assert row["signing"] == SIGNING
    assert row["source"] == "executor"
    assert executor.relays_signature is True


async def test_success_ack_returns_result(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    result, row = await asyncio.gather(
        executor.dispatch("set_work_mode", {"mode": 1}, signing=SIGNING),
        _box_acks(queue, "EC-1", success=True, result={"written": 1}, rejected=None, reason=None),
    )

    # The ack's result, plus the queued command's id (svitgrid#1254): a
    # restore_priority_profile names the apply it undoes.
    assert result == {"written": 1, "commandId": row["id"]}


async def test_unsupported_ack_raises_not_implemented(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    with pytest.raises(NotImplementedError) as info:
        await asyncio.gather(
            executor.dispatch("set_inverter_setting", {"key": "x"}, signing=SIGNING),
            _box_acks(
                queue,
                "EC-1",
                success=False,
                result=None,
                rejected=True,
                reason="unsupported_model",
            ),
        )

    assert str(info.value) == "unsupported_model"
    assert _reason_for(info.value) == "unsupported_field"


async def test_other_failed_ack_raises_runtime_error(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    with pytest.raises(RuntimeError) as info:
        await asyncio.gather(
            executor.dispatch("set_work_mode", {"mode": 1}, signing=SIGNING),
            _box_acks(
                queue, "EC-1", success=False, result=None, rejected=False, reason="modbus_timeout"
            ),
        )

    assert str(info.value) == "modbus_timeout"
    assert _reason_for(info.value) == "write_failed"


async def test_a_refusal_in_the_ack_result_raises_its_reason(tmp_path):
    """The box puts a refusal's reason in `result` (`ack_command_rejected`,
    zigbee_poller.c), not at the top of the ack (svitgrid D-2323)."""
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    with pytest.raises(RuntimeError) as info:
        await asyncio.gather(
            executor.dispatch("set_work_mode", {"mode": 1}, signing=SIGNING),
            _box_acks(
                queue,
                "EC-1",
                success=False,
                result={"rejected": True, "reason": "unknown_key"},
                rejected=None,
                reason=None,
            ),
        )

    assert str(info.value) == "unknown_key"
    assert _reason_for(info.value) == "unknown_key"


async def test_an_unsupported_refusal_in_the_ack_result_raises_not_implemented(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    with pytest.raises(NotImplementedError) as info:
        await asyncio.gather(
            executor.dispatch("set_inverter_setting", {"key": "x"}, signing=SIGNING),
            _box_acks(
                queue,
                "EC-1",
                success=False,
                result={"rejected": True, "reason": "unsupported_model"},
                rejected=None,
                reason=None,
            ),
        )

    assert str(info.value) == "unsupported_model"


async def test_timeout_raises_timeout_error(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1", ack_timeout_s=0.05)

    with pytest.raises(TimeoutError) as info:
        await executor.dispatch("set_work_mode", {"mode": 1}, signing=SIGNING)

    assert str(info.value) == "edge_ack_timeout"
    assert _reason_for(info.value) == "write_failed"


async def test_unsigned_write_is_refused_before_enqueue(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1", ack_timeout_s=0.05)

    with pytest.raises(PermissionError) as info:
        await executor.dispatch("set_work_mode", {"mode": 1})

    assert str(info.value) == "unsigned_write"
    assert await queue.async_recent("EC-1") == []


async def test_unsigned_read_command_is_allowed(tmp_path):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1")

    result, row = await asyncio.gather(
        executor.dispatch("read_inverter_settings", {}),
        _box_acks(queue, "EC-1", success=True, result={"settings": {}}, rejected=None, reason=None),
    )

    assert result == {"settings": {}, "commandId": row["id"]}
    assert row["signing"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting",
    [
        "backlight",
        "autoReturn",
        "buzzerModeA11",
        "powerSavingA11",
        "op2OutputA11",
        "op2OnHourA11",
        "op2OffHourA11",
    ],
)
@pytest.mark.parametrize("version", [None, "unknown", "2.193.0", "2.193.99", "2.194.0", "2.194.99"])
async def test_lcd_rejects_unsupported_board_before_enqueue(tmp_path, setting, version):
    class Store:
        async def get_edge_box_state(self, device_id):
            assert device_id == "EC-1"
            return {"version": version}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1", ack_timeout_s=0.05, store=Store())
    with pytest.raises(NotImplementedError, match="unsupported_lcd_firmware"):
        await executor.dispatch(
            "set_inverter_setting", {"setting": setting, "value": 1}, signing=SIGNING
        )
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize(
    ("model", "requested", "signed", "board"),
    [
        (None, "inv-1", "inv-1", "EC-1"),
        ("srne_anenji_12k", "inv-1", "inv-1", "EC-1"),
        ("anenji_anj_11kw", None, "inv-1", "EC-1"),
        ("anenji_anj_11kw", "inv-2", "inv-1", "EC-1"),
        ("anenji_anj_11kw", "inv-1", "inv-2", "EC-1"),
        ("anenji_anj_11kw", "inv-1", "inv-1", "EC-2"),
    ],
)
async def test_panel_relay_rejects_a_missing_or_different_target(
    tmp_path, model, requested, signed, board
):
    class Store:
        async def get_edge_box_state(self, device_id):
            return {"version": "2.195.0"}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        ack_timeout_s=0.05,
        store=Store(),
        inverter={"modelId": model, "protocolId": "eybond_at"},
    )
    payload = {"setting": "backlight", "value": 1}
    if requested is not None:
        payload["inverterId"] = requested
    event = {**payload, "inverterId": signed, "deviceId": board, "command": "set_inverter_setting"}
    with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
        await executor.dispatch(
            "set_inverter_setting", payload, signing={**SIGNING, "signedEventData": event}
        )
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize("number", [1, 2, 3, 4, 5, 6, 7, "11", None])
async def test_unsupported_smg_map_never_queues_a_signed_priority_apply(tmp_path, number):
    queue = await _queue(tmp_path)

    async def settings_for(inverter_id):
        assert inverter_id == "inv-1"
        return {"kind": "smg", "model_id": "anenji_anj_11kw", "body": {"protocolNumber": number}}

    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        inverter={"modelId": "anenji_anj_11kw", "protocolId": "eybond_at"},
        settings_for=settings_for,
        ack_timeout_s=0.05,
    )
    with pytest.raises(NotImplementedError, match="unsupported_priority_profile"):
        await executor.dispatch(
            "apply_priority_profile", {"profile": "grid_charge"}, signing=SIGNING
        )
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize("prev", [{"protocol": "srne"}, {}, None])
async def test_smartess_restore_requires_a_matching_saved_driver(tmp_path, prev):
    queue = await _queue(tmp_path)

    async def settings_for(_):
        return {"kind": "smg", "model_id": "anenji_anj_4200", "body": {"protocolNumber": 11}}

    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        inverter={"modelId": "anenji_anj_4200", "protocolId": "eybond_at"},
        settings_for=settings_for,
        ack_timeout_s=0.05,
    )
    with pytest.raises(NotImplementedError, match="unsupported_priority_profile"):
        await executor.dispatch("restore_priority_profile", {"prev": prev}, signing=SIGNING)
    assert await queue.async_pending_count("EC-1") == 0


async def test_op2_refuses_panel_only_firmware(tmp_path):
    class Store:
        async def get_edge_box_state(self, device_id):
            return {"version": "2.195.0"}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1", ack_timeout_s=0.05, store=Store())
    with pytest.raises(NotImplementedError, match="unsupported_lcd_firmware"):
        await executor.dispatch(
            "set_inverter_setting", {"setting": "op2OnHourA11", "value": 1}, signing=SIGNING
        )
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize(
    "change", [{"deviceType": 0}, {"protocolNumber": 5}, {"value": 24}, {"value": 1.5}]
)
async def test_op2_relay_refuses_invalid_command_before_enqueue(tmp_path, change):
    class Store:
        async def get_edge_box_state(self, device_id):
            return {"version": "2.196.0"}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        store=Store(),
        ack_timeout_s=0.05,
        inverter={"modelId": "anenji_anj_11kw", "protocolId": "eybond_at"},
    )
    payload = {
        "inverterId": "inv-1",
        "setting": "op2OnHourA11",
        "value": 1,
        "protocolNumber": 4,
        "deviceType": 0x8401,
    } | change
    event = {**payload, "deviceId": "EC-1", "command": "set_inverter_setting"}
    with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
        await executor.dispatch(
            "set_inverter_setting", payload, signing={**SIGNING, "signedEventData": event}
        )
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize(
    "setting,version",
    [
        ("op2OverloadWarningA11", "2.196.99"),
        ("acInputRangeA11", "2.196.99"),
        ("overloadRestartA11", "2.198.99"),
        ("overTempRestartA11", "2.198.99"),
        ("overloadBypassA11", "2.198.99"),
        ("dryContactModeA11", "2.198.99"),
        ("autoMainsOutputA11", "2.198.99"),
        ("secondaryOutputModeP2", "2.205.99"),
        ("outputPriorityP1", "2.206.99"),
        ("chargerPriorityP2", "2.206.99"),
        ("outputPriorityA11", "2.206.99"),
        ("chargerPriorityP11", "2.206.99"),
        ("outputVoltageP2", "2.204.99"),
        ("bulkTimeP1", "2.204.99"),
        ("maxChargeCurrentP1", "2.206.99"),
        ("op2CutoffSocP11", "2.206.99"),
        ("powerSavingP2", "2.203.99"),
        ("acInputRangeP1", "2.201.99"),
        ("outputVoltageP1", "2.203.99"),
        ("outputFrequencyP1", "2.203.99"),
        ("overloadRestartP1", "2.200.99"),
        ("outputVoltageA11", "2.199.99"),
        ("outputFrequencyA11", "2.199.99"),
        ("bulkTimeA11", "2.199.99"),
        ("maxDischargeCurrentA11", "2.206.99"),
        ("equalizationEnabledA11", "2.206.99"),
        ("equalizationMinutesA11", "2.206.99"),
        ("equalizationTimeoutA11", "2.206.99"),
        ("equalizationIntervalA11", "2.206.99"),
        ("lithiumAutoActivationA11", "2.206.99"),
    ],
)
async def test_manual_a11_requires_new_firmware(tmp_path, setting, version):
    class Store:
        async def get_edge_box_state(self, device_id):
            return {"version": version}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(queue, "EC-1", "inv-1", ack_timeout_s=0.05, store=Store())
    with pytest.raises(NotImplementedError, match="unsupported_lcd_firmware"):
        await executor.dispatch(
            "set_inverter_setting",
            {"setting": setting, "value": 10 if setting.startswith("op2") else 1},
            signing=SIGNING,
        )
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize(
    "change",
    [
        None,
        {"protocolNumber": 6},
        {"deviceType": 0x7803},
        {"firmware": "other"},
        {"deviceType": None},
        {"firmware": None},
        {},
    ],
)
async def test_protection_relay_requires_matching_snapshot(tmp_path, change):
    class Store:
        async def get_edge_box_state(self, device_id):
            return {"version": "2.199.0"}

    identity = {"protocolNumber": 4, "deviceType": 0x8401, "firmware": "bench"}

    async def settings_for(_):
        if change is None:
            return None
        body = {k: v for k, v in (identity | change).items() if v is not None}
        return {"kind": "smg", "body": body}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        inverter={"modelId": "anenji_anj_11kw", "protocolId": "eybond_at"},
        settings_for=settings_for,
        store=Store(),
        ack_timeout_s=0.05,
    )
    payload = {**identity, "inverterId": "inv-1", "setting": "autoMainsOutputA11", "value": 1}
    if change == {}:
        payload.pop("firmware")
    if change == {"firmware": None}:
        payload["firmware"] = None
    with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
        await executor.dispatch(
            "set_inverter_setting",
            payload,
            signing={**SIGNING, "signedEventData": {**payload, "deviceId": "EC-1"}},
        )
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize(
    "address,key,value,raw",
    [
        (330, "bulkTimeP1", 10, 0),
        (318, "secondaryOutputModeP2", 2, 0),
        (301, "outputPriorityP1", 4, 0),
        (331, "chargerPriorityP1", 3, 1),
        (301, "outputPriorityP2", 4, 1),
        (331, "chargerPriorityP2", 4, 1),
        (601, "outputPriorityA11", 3, 1),
        (632, "chargerPriorityA11", 4, 1),
        (301, "outputPriorityP11", 4, 0),
        (331, "chargerPriorityP11", 3, 1),
        (320, "outputVoltageP2", 240.0, 2200),
        (321, "outputFrequencyP2", 60, 5000),
        (320, "outputVoltageP1", 240.0, 2200),
        (321, "outputFrequencyP1", 60, 5000),
        (302, "acInputRangeP2", 2, 0),
        (303, "buzzerModeP2", 3, 0),
        (307, "powerSavingP2", 1, 0),
        (308, "overloadRestartP2", 1, 0),
        (309, "overTempRestartP2", 1, 0),
        (310, "overloadBypassP2", 1, 0),
        (302, "acInputRangeP1", 2, 0),
        (303, "buzzerModeP1", 3, 0),
        (338, "autoMainsOutputP1", 1, 0),
        (308, "overloadRestartP1", 1, 0),
        (309, "overTempRestartP1", 1, 0),
        (310, "overloadBypassP1", 1, 0),
        (606, "outputVoltageA11", 230, 2200),
        (607, "outputFrequencyA11", 60, 5000),
        (639, "bulkTimeA11", 0, 900),
        (642, "maxDischargeCurrentA11", 500, 0),
        (655, "equalizationIntervalA11", 1, 30),
        (858, "lithiumAutoActivationA11", 1, 0),
    ],
)
async def test_adopted_manual_setting_requires_valid_preimage_and_readback(
    tmp_path, address, key, value, raw
):
    class Store:
        async def get_edge_box_state(self, device_id):
            return {
                "version": "2.207.0"
                if "Priority" in key
                else "2.206.0"
                if address == 318
                else "2.205.0"
                if address == 330 or key in ("outputVoltageP2", "outputFrequencyP2")
                else "2.204.0"
                if address in (320, 321) or key.endswith("P2")
                else "2.202.0"
                if address in (302, 303, 338)
                else "2.201.0"
                if address < 400
                else "2.207.0"
                if address in (642, 655, 858)
                else "2.200.0"
            }

    identity = {"protocolNumber": 4, "deviceType": 0x8401, "firmware": "unit"}
    if address < 400:
        identity = {"protocolNumber": 1, "deviceType": 0x3501, "firmware": "3501_A6250322v1"}
    if key.endswith("P2"):
        identity = {"protocolNumber": 2, "deviceType": 0x2300, "firmware": "2300_B0250426p1"}
    if key.endswith("P11"):
        identity = {"protocolNumber": 11, "deviceType": 0x7803, "firmware": "7803_A6260126v1"}
    body = dict(identity)

    async def settings_for(_):
        return {"kind": "smg", "body": body}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        inverter={"modelId": "anenji_anj_11kw", "protocolId": "eybond_at"},
        settings_for=settings_for,
        store=Store(),
        ack_timeout_s=2,
    )
    payload = {**identity, "inverterId": "inv-1", "setting": key, "value": value}

    async def send():
        return await executor.dispatch(
            "set_inverter_setting",
            payload,
            signing={**SIGNING, "signedEventData": {**payload, "deviceId": "EC-1"}},
        )

    if address == 318:
        payload.update(expectedMode=0, expectedStart=830, expectedEnd=1715)
    start, count = {
        318: (313, 31),
        301: (300, 3),
        331: (313, 31),
        302: (300, 3),
        303: (303, 1),
        320: (313, 31),
        321: (313, 31),
        338: (313, 31),
        330: (313, 31),
    }.get(
        address,
        (305, 6)
        if address < 400
        else (600, 10)
        if address < 630
        else (858, 1)
        if address == 858
        else (630, 27),
    )
    words = [0] * count
    for bad in (None, 65535, True):
        if bad is not None:
            words[address - start] = bad
            body["blocks"] = [{"startRegister": start, "registers": words}]
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send()
    words[address - start] = raw
    if address == 318:
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send()
        times = [0, 830, 1716] + [0] * 6
        body["blocks"].append({"startRegister": 344, "registers": times})
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send()
        times[2] = 1715
    if address == 330:
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send()
        words[322 - start] = 2
    if address in (320, 321):
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send()
        words[320 - start : 322 - start] = [2200, 5000]
        payload["value"] = 225 if address == 320 else 55
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send()
        payload["value"] = value
    payload.pop("firmware")
    with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
        await send()
    payload["firmware"] = identity["firmware"]
    for received in (value, value + 1, None, False):
        result, _ = await asyncio.gather(
            send(),
            _box_acks(
                queue,
                "EC-1",
                success=True,
                result={"ok": True, "readBack": received},
                rejected=None,
                reason=None,
            ),
        )
        assert result["ok"] is (type(received) in (int, float) and received == value)


@pytest.mark.parametrize(
    "identity,key,value,address,raw,battery",
    [
        (
            {"protocolNumber": 1, "deviceType": 0x3501, "firmware": "3501_A6250322v1"},
            "equalizationEnabledP1",
            1,
            313,
            0,
            2,
        ),
        (
            {"protocolNumber": 2, "deviceType": 0x2300, "firmware": "2300_B0250426p1"},
            "maxChargeVoltageP2",
            56.5,
            324,
            564,
            2,
        ),
        ({"protocolNumber": 11, "deviceType": 0x7801}, "op2CutoffSocP11", 12, 344, 15, 0),
        # D-2304 batch 4.
        ({"protocolNumber": 11, "deviceType": 0x7803}, "overloadBypassP11", 1, 310, 0, 0),
        (
            {"protocolNumber": 2, "deviceType": 0x2300, "firmware": "2300_B0250426p1"},
            "pvGridMaxPowerP2",
            3000,
            344,
            1000,
            0,
        ),
        ({"protocolNumber": 4, "deviceType": 0x8003}, "maxChargeVoltageA11", 57.0, 637, 564, 2),
        ({"protocolNumber": 4, "deviceType": 0x8003}, "socLowDcCutoffA11", 5, 650, 2, 0),
    ],
)
async def test_battery_row_relay_needs_s3_207_identity_and_battery_type(
    tmp_path, identity, key, value, address, raw, battery
):
    version = "2.206.99"

    class Store:
        async def get_edge_box_state(self, device_id):
            return {"version": version}

    a11 = identity["protocolNumber"] in (3, 4, 5, 6)
    start = 600 if a11 else 300
    # The battery type: 630 on Com A11, 322 on the classic maps.
    type_index = (630 if a11 else 322) - start
    words = [0] * 60
    body = {**identity, "blocks": [{"startRegister": start, "registers": words}]}

    async def settings_for(_):
        return {"kind": "smg", "body": body}

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        inverter={"modelId": "anenji_anj_11kw", "protocolId": "eybond_at"},
        settings_for=settings_for,
        store=Store(),
        ack_timeout_s=2,
    )
    payload = {**identity, "inverterId": "inv-1", "setting": key, "value": value}

    async def send(**changes):
        sent = {**payload, **changes}
        return await executor.dispatch(
            "set_inverter_setting",
            sent,
            signing={**SIGNING, "signedEventData": {**sent, "deviceId": "EC-1"}},
        )

    with pytest.raises(NotImplementedError, match="unsupported_lcd_firmware"):
        await send()
    version = "2.207.0"
    words[type_index] = battery
    words[address - start] = 65534
    with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
        await send()
    words[address - start] = raw
    if battery == 2:
        # Battery type 6 permits neither equalization nor the USER rows.
        words[type_index] = 6
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send()
        words[type_index] = battery
    for wrong in (
        {"deviceType": 0x7803 if identity["protocolNumber"] != 11 else 0x7804},
        {"value": value + 0.05},
        {"protocolNumber": 11 if a11 else 3},
    ):
        with pytest.raises(NotImplementedError, match="unsupported_panel_target"):
            await send(**wrong)
    result, _ = await asyncio.gather(
        send(),
        _box_acks(
            queue,
            "EC-1",
            success=True,
            result={"ok": True, "readBack": value},
            rejected=None,
            reason=None,
        ),
    )
    assert result["ok"] is True


@pytest.mark.parametrize("fault", ["old", "stale", "missing", "tamper", "duplicate"])
async def test_relay_blocks_unreviewed_schedule(tmp_path, fault):
    class Store:
        async def get_edge_box_state(self, device_id):
            return {"version": "2.202.99" if fault == "old" else "2.203.0"}

    identity = {"protocolNumber": 4, "deviceType": 0x8401}
    words = [0, 830, 1715]
    if fault == "stale":
        words[2] = 1716
    if fault == "missing":
        words.pop()
    block = {"startRegister": 633, "registers": words}

    async def settings_for(_):
        return {
            "kind": "smg",
            "body": {**identity, "blocks": [block, block] if fault == "duplicate" else [block]},
        }

    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        inverter={"modelId": "anenji_anj_11kw", "protocolId": "eybond_at"},
        settings_for=settings_for,
        store=Store(),
        ack_timeout_s=1,
    )
    payload = dict(
        identity,
        inverterId="inv-1",
        setting="secondaryChargeModeA11",
        value=3,
        expectedMode=0,
        expectedStart=830,
        expectedEnd=1715,
    )
    event = dict(payload, deviceId="EC-1")
    if fault == "tamper":
        event["expectedStart"] = 900
    with pytest.raises(
        NotImplementedError,
        match="unsupported_lcd_firmware" if fault == "old" else "unsupported_panel_target",
    ):
        await executor.dispatch(
            "set_inverter_setting", payload, signing={**SIGNING, "signedEventData": event}
        )
    assert await queue.async_pending_count("EC-1") == 0


# The SRNE Anenji 12 kW's settings (svitgrid D-2304) go to the board
# unchanged; the board checks the identity, bounds and priority profile. A
# board older than S3 2.207.0 has no SRNE writer, so the command never queues.
_SRNE_IDENTITY = {"versions": [1, 2, 3, 4], "serial": "AJ2412000123"}


def _srne_store(version):
    class Store:
        async def get_edge_box_state(self, device_id):
            assert device_id == "EC-1"
            return {"version": version}

    return Store()


@pytest.mark.parametrize(
    "setting", ["outputPriority", "chargerPriority", "buzzer", "stopChargeSoc"]
)
@pytest.mark.parametrize("version", [None, "2.206.99", "2.193.0"])
async def test_srne_setting_waits_for_s3_2_207_0(tmp_path, setting, version):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        ack_timeout_s=0.05,
        store=_srne_store(version),
        inverter={"modelId": "srne_anenji_12k", "transport": "solarman_v5"},
    )
    with pytest.raises(NotImplementedError, match="unsupported_srne_firmware"):
        await executor.dispatch(
            "set_inverter_setting",
            {"inverterId": "inv-1", "setting": setting, "value": 1, "identity": _SRNE_IDENTITY},
            signing=SIGNING,
        )
    assert await queue.async_pending_count("EC-1") == 0


# The SRNE schedule action (svitgrid D-4094) needs the same board: older ones
# have no schedule writer.
_SRNE_SCHEDULE = {
    "inverterId": "inv-1",
    "identity": _SRNE_IDENTITY,
    "values": {"chargeSlot1End": "06:00"},
    "expected": {"chargeSlot1End": "07:00"},
}


@pytest.mark.parametrize("command", ["set_srne_schedule", "restore_srne_schedule"])
@pytest.mark.parametrize("version", [None, "2.206.99"])
async def test_srne_schedule_waits_for_s3_2_207_0(tmp_path, command, version):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        ack_timeout_s=0.05,
        store=_srne_store(version),
        inverter={"modelId": "srne_anenji_12k", "transport": "solarman_v5"},
    )
    with pytest.raises(NotImplementedError, match="unsupported_srne_firmware"):
        await executor.dispatch(command, dict(_SRNE_SCHEDULE), signing=SIGNING)
    assert await queue.async_pending_count("EC-1") == 0


@pytest.mark.parametrize("command", ["set_srne_schedule", "restore_srne_schedule"])
async def test_srne_schedule_needs_a_signature_and_relays_unchanged(tmp_path, command):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        store=_srne_store("2.207.0"),
        inverter={"modelId": "srne_anenji_12k", "transport": "solarman_v5"},
    )
    with pytest.raises(PermissionError, match="unsigned_write"):
        await executor.dispatch(command, dict(_SRNE_SCHEDULE))
    result, row = await asyncio.gather(
        executor.dispatch(command, dict(_SRNE_SCHEDULE), signing=SIGNING),
        _box_acks(
            queue,
            "EC-1",
            success=True,
            result={"ok": True, "written": ["chargeSlot1End"], "readBack": {}, "message": None},
            rejected=None,
            reason=None,
        ),
    )
    assert row["payload"] == _SRNE_SCHEDULE
    assert result["ok"] is True


@pytest.mark.parametrize("version", ["2.207.0", "2.210.3"])
async def test_srne_setting_relays_unchanged_to_a_current_board(tmp_path, version):
    queue = await _queue(tmp_path)
    executor = EdgeBoxExecutor(
        queue,
        "EC-1",
        "inv-1",
        store=_srne_store(version),
        inverter={"modelId": "srne_anenji_12k", "transport": "solarman_v5"},
    )
    payload = {
        "inverterId": "inv-1",
        "setting": "outputPriority",
        "value": 1,
        "identity": _SRNE_IDENTITY,
    }
    result, row = await asyncio.gather(
        executor.dispatch("set_inverter_setting", dict(payload), signing=SIGNING),
        _box_acks(
            queue,
            "EC-1",
            success=True,
            result={"ok": True, "readBack": 1, "message": None},
            rejected=None,
            reason=None,
        ),
    )
    assert row["payload"] == payload
    assert row["signing"] == SIGNING
    assert result == {"ok": True, "readBack": 1, "message": None, "commandId": row["id"]}
