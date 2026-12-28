"""Test ZHA groups."""

import asyncio
import time
from unittest.mock import patch

from zigpy.application import ControllerApplication
import zigpy.device
import zigpy.types
from zigpy.zcl.clusters.general import OnOff

from tests.common import (
    get_group_entity,
    join_zigpy_device,
    send_attributes_report,
    zigpy_device_from_json,
)
from zha.application import Platform
from zha.application.const import (
    ZHA_GW_MSG_GROUP_ADDED,
    ZHA_GW_MSG_GROUP_MEMBER_ADDED,
    ZHA_GW_MSG_GROUP_MEMBER_REMOVED,
    ZHA_GW_MSG_GROUP_REMOVED,
)
from zha.application.gateway import Gateway, GroupEvent
from zha.application.helpers import ZHAData
from zha.zigbee.group import GroupMemberReference

LIGHT_JSON = "tests/data/devices/philips-lct014-0x01001a02.json"
LIGHT_ENDPOINT_ID = 11


async def zigpy_lights(app: ControllerApplication) -> list[zigpy.device.ZigbeeDevice]:
    """Return two lights with different addresses."""
    lights = []
    for index in range(2):
        light = await zigpy_device_from_json(app, LIGHT_JSON)
        light._ieee = zigpy.types.EUI64.convert(f"01:2d:6f:00:0a:90:69:e{index}")
        light.nwk = 0x1000 + index
        light.last_seen = time.time()
        lights.append(light)

    return lights


async def test_group_events(zha_gateway: Gateway) -> None:
    """Test the events of a group that is created, changed and removed."""
    lights = [
        await join_zigpy_device(zha_gateway, light)
        for light in await zigpy_lights(zha_gateway.application_controller)
    ]
    members = [
        GroupMemberReference(ieee=light.ieee, endpoint_id=LIGHT_ENDPOINT_ID)
        for light in lights
    ]

    events: list[GroupEvent] = []
    topics: list[str] = []

    def subscribe(topic: str) -> None:
        def listener(event: GroupEvent) -> None:
            topics.append(topic)
            events.append(event)

        zha_gateway.on_event(topic, listener)

    for event_type in (
        ZHA_GW_MSG_GROUP_ADDED,
        ZHA_GW_MSG_GROUP_MEMBER_ADDED,
        ZHA_GW_MSG_GROUP_MEMBER_REMOVED,
        ZHA_GW_MSG_GROUP_REMOVED,
    ):
        subscribe(event_type)

    group = await zha_gateway.async_create_zigpy_group("Lights", members)
    light_entity = get_group_entity(group, Platform.LIGHT)

    # The group only has an entity as long as it has two members
    group_entities = {light_entity.unique_id}
    both, second = [m.ieee for m in members], [members[1].ieee]
    assert [
        (event.event, [m.ieee for m in event.group_info.members]) for event in events
    ] == [
        (ZHA_GW_MSG_GROUP_ADDED, []),
        (ZHA_GW_MSG_GROUP_MEMBER_ADDED, [members[0].ieee]),
        (ZHA_GW_MSG_GROUP_MEMBER_ADDED, both),
    ]
    assert [set(event.group_info.entities) for event in events] == [
        set(),
        set(),
        group_entities,
    ]

    group_info = events[-1].group_info
    assert (group_info.group_id, group_info.name) == (group.group_id, "Lights")
    assert group_info.members[0].endpoint_id == LIGHT_ENDPOINT_ID
    assert group_info.members[0].device_info.ieee == lights[0].ieee
    assert {e.platform for e in group_info.members[0].entities.values()} == {
        Platform.LIGHT
    }
    # Each event is sent to the listeners of its own type
    assert topics == [event.event for event in events]
    events.clear()
    topics.clear()

    await group.async_remove_members(members[:1])
    groups_cluster = lights[1].device.endpoints[LIGHT_ENDPOINT_ID].groups
    with patch.object(groups_cluster, "remove", wraps=groups_cluster.remove) as remove:
        await zha_gateway.async_remove_zigpy_group(group.group_id)

    # The remaining member is told to leave the group
    remove.assert_called_once_with(group.group_id)
    assert group.group_id not in zha_gateway.groups
    assert [
        (event.event, [m.ieee for m in event.group_info.members]) for event in events
    ] == [
        (ZHA_GW_MSG_GROUP_MEMBER_REMOVED, second),
        (ZHA_GW_MSG_GROUP_MEMBER_REMOVED, []),
        (ZHA_GW_MSG_GROUP_REMOVED, []),
    ]
    assert topics == [event.event for event in events]
    assert not any(event.group_info.entities for event in events)


async def test_group_restored_at_startup(
    zha_data: ZHAData, zigpy_app_controller: ControllerApplication
) -> None:
    """Test that a stored group follows its members after a restart."""
    lights = await zigpy_lights(zigpy_app_controller)
    zigpy_group = zigpy_app_controller.groups.add_group(
        0x1234, "Lights", suppress_event=True
    )
    for light in lights:
        zigpy_app_controller.devices[light.ieee] = light
        zigpy_group.add_member(light.endpoints[LIGHT_ENDPOINT_ID], suppress_event=True)

    zha_gateway = Gateway(zha_data)
    with patch(
        "bellows.zigbee.application.ControllerApplication.new",
        return_value=zigpy_app_controller,
    ):
        await zha_gateway.async_initialize()

    try:
        entity = get_group_entity(zha_gateway.groups[0x1234], Platform.LIGHT)

        # One light is enough to keep the group on
        for index, on_off, expected in (
            (0, True, True),
            (1, True, True),
            (0, False, True),
            (1, False, False),
            (1, True, True),
        ):
            await send_attributes_report(
                zha_gateway,
                lights[index].endpoints[LIGHT_ENDPOINT_ID].on_off,
                {OnOff.AttributeDefs.on_off: on_off},
            )
            # Group entities collect the changes of their members
            await asyncio.sleep(1)
            assert entity.state.on is expected
    finally:
        await zha_gateway.shutdown()
