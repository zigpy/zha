"""Test the virtual entities driving cluster-level background work."""

from unittest.mock import AsyncMock, call, patch

import pytest
import zigpy.profiles.zha
from zigpy.zcl.clusters.closures import DoorLock
from zigpy.zcl.clusters.lightlink import GroupInfoRecord, LightLink

from tests.common import (
    SIG_EP_INPUT,
    SIG_EP_OUTPUT,
    SIG_EP_PROFILE,
    SIG_EP_TYPE,
    create_mock_zigpy_device,
    join_zigpy_device,
    make_zcl_header,
)
from zha.application.gateway import Gateway
from zha.zigbee.device import ZHAEvent


@pytest.mark.parametrize(
    ("group_ids", "expected_calls"),
    [
        ([0x1234, 0x5678], [call(0x1234), call(0x5678)]),
        ([], [call(0x0000, name="Lightlink Group")]),
    ],
)
async def test_lightlink_coordinator_joins_groups(
    zha_gateway: Gateway, group_ids: list[int], expected_calls: list
) -> None:
    """Test the coordinator is added to the groups of a joining LightLink remote."""
    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [LightLink.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.NON_COLOR_CONTROLLER,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    rsp_schema = LightLink.ClientCommandDefs.get_group_identifiers_rsp.schema
    zigpy_device.endpoints[1].lightlink.get_group_identifiers = AsyncMock(
        return_value=rsp_schema(
            total=len(group_ids),
            start_index=0,
            group_info_records=[
                GroupInfoRecord(group_id=group_id, group_type=0)
                for group_id in group_ids
            ],
        )
    )

    app = zha_gateway.application_controller
    coordinator = app.get_device(app.state.node_info.ieee)
    with patch.object(coordinator, "add_to_group", AsyncMock()) as add_to_group:
        await join_zigpy_device(zha_gateway, zigpy_device)

    lightlink = zigpy_device.endpoints[1].lightlink
    assert lightlink.get_group_identifiers.mock_calls == [call(0)]
    assert add_to_group.mock_calls == expected_calls


async def test_door_lock_operation_event(zha_gateway: Gateway) -> None:
    """Test a lock operation is relayed as a zha_event with a 1-based code slot."""
    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [DoorLock.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.DOOR_LOCK,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    events: list[ZHAEvent] = []
    zha_device.on_event("zha_event", events.append)

    command = DoorLock.ClientCommandDefs.operation_event_notification
    zigpy_device.endpoints[1].door_lock.handle_message(
        make_zcl_header(command.id, global_command=False),
        [
            DoorLock.OperationEventSource.Keypad,
            DoorLock.OperationEvent.Unlock,
            3,
            0,
            0,
            "",
        ],
    )
    await zha_gateway.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["command"] == "operation_event_notification"
    assert events[0].data["args"] == {
        "source": "Keypad",
        "operation": "Unlock",
        "code_slot": 4,
    }
