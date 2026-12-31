"""Test ZHA Gateway."""

import asyncio
from contextlib import suppress
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch
import zoneinfo

import pytest
from zhaquirks.builder import QuirkBuilder
from zigpy.application import ControllerApplication
from zigpy.config import CONF_NWK, CONF_NWK_COUNTRY_CODE
import zigpy.device
from zigpy.profiles import zha
import zigpy.types
from zigpy.zcl.clusters import general, lighting, measurement
import zigpy.zdo.types
import zigpy.zdo.types as zdo_t
from zigpy.zdo.types import LogicalType, NodeDescriptor
from zigpy.zgp import GP_GROUP_ID

from tests.common import (
    SIG_EP_INPUT,
    SIG_EP_OUTPUT,
    SIG_EP_PROFILE,
    SIG_EP_TYPE,
    create_mock_zigpy_device,
    get_entity,
    get_group_entity,
    join_zigpy_device,
    zigpy_device_from_json,
)
from zha.application import Platform
from zha.application.const import ZHA_GW_MSG, ZHA_GW_MSG_CONNECTION_LOST, RadioType
from zha.application.gateway import (
    GROUP_ID_ALLOCATION_ATTEMPTS,
    MAX_ALLOCATED_GROUP_ID,
    MIN_ALLOCATED_GROUP_ID,
    ConnectionLostEvent,
    DeviceFullInitEvent,
    DeviceJoinedDeviceInfo,
    DeviceJoinedEvent,
    DevicePairingStatus,
    DeviceRemovedEvent,
    Gateway,
    RawDeviceInitializedDeviceInfo,
    RawDeviceInitializedEvent,
)
from zha.application.helpers import ZHAData
from zha.application.platforms import GroupEntity
from zha.application.platforms.light.const import EFFECT_OFF, LightEntityFeature
from zha.exceptions import ZHAException
from zha.quirks import DeviceMatch, DeviceRegistry, ModelInfo, QuirkRegistryEntry
from zha.zigbee.device import Device, DeviceEntityAddedEvent, DeviceEntityRemovedEvent
from zha.zigbee.group import Group, GroupMember, GroupMemberReference

IEEE_GROUPABLE_DEVICE = "01:2d:6f:00:0a:90:69:e8"
IEEE_GROUPABLE_DEVICE2 = "02:2d:6f:00:0a:90:69:e8"


ZIGPY_DEVICE_BASIC = {
    1: {
        SIG_EP_INPUT: [general.Basic.cluster_id],
        SIG_EP_OUTPUT: [],
        SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
        SIG_EP_PROFILE: zha.PROFILE_ID,
    }
}


# An enabled light has a polling task, so tearing one down has to wait for it to end
ZIGPY_DEVICE_LIGHT = {
    1: {
        SIG_EP_INPUT: [
            general.Basic.cluster_id,
            general.OnOff.cluster_id,
            general.LevelControl.cluster_id,
            lighting.Color.cluster_id,
        ],
        SIG_EP_OUTPUT: [],
        SIG_EP_TYPE: zha.DeviceType.COLOR_DIMMABLE_LIGHT,
        SIG_EP_PROFILE: zha.PROFILE_ID,
    }
}


async def coordinator_mock(zha_gateway: Gateway) -> Device:
    """Test ZHA light platform."""

    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.COLOR_DIMMABLE_LIGHT,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee="00:15:8d:00:02:32:4f:32",
        nwk=0x0000,
        node_descriptor=zdo_t.NodeDescriptor(
            logical_type=zdo_t.LogicalType.Coordinator,
            complex_descriptor_available=0,
            user_descriptor_available=0,
            reserved=0,
            aps_flags=0,
            frequency_band=zdo_t.NodeDescriptor.FrequencyBand.Freq2400MHz,
            mac_capability_flags=(
                zdo_t.NodeDescriptor.MACCapabilityFlags.AlternatePanCoordinator
                | zdo_t.NodeDescriptor.MACCapabilityFlags.FullFunctionDevice
                | zdo_t.NodeDescriptor.MACCapabilityFlags.MainsPowered
                | zdo_t.NodeDescriptor.MACCapabilityFlags.RxOnWhenIdle
                | zdo_t.NodeDescriptor.MACCapabilityFlags.AllocateAddress
            ),
            manufacturer_code=43981,
            maximum_buffer_size=82,
            maximum_incoming_transfer_size=128,
            server_mask=11329,
            maximum_outgoing_transfer_size=128,
            descriptor_capability_field=zdo_t.NodeDescriptor.DescriptorCapability.NONE,
        ),
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    return zha_device


async def device_light_1_mock(zha_gateway: Gateway) -> Device:
    """Test ZHA light platform."""

    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [
                    general.OnOff.cluster_id,
                    general.LevelControl.cluster_id,
                    lighting.Color.cluster_id,
                    general.Groups.cluster_id,
                ],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.COLOR_DIMMABLE_LIGHT,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee=IEEE_GROUPABLE_DEVICE,
        manufacturer="Philips",
        model="LWA004",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    return zha_device


async def device_light_2_mock(zha_gateway: Gateway) -> Device:
    """Test ZHA light platform."""

    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [
                    general.OnOff.cluster_id,
                    general.LevelControl.cluster_id,
                    lighting.Color.cluster_id,
                    general.Groups.cluster_id,
                ],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.COLOR_DIMMABLE_LIGHT,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee=IEEE_GROUPABLE_DEVICE2,
        manufacturer="Sengled",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    return zha_device


async def test_device_left(zha_gateway: Gateway) -> None:
    """Device leaving the network should become unavailable."""
    zigpy_dev_basic = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)
    zha_dev_basic = await join_zigpy_device(zha_gateway, zigpy_dev_basic)
    assert zha_dev_basic.available is True

    zha_gateway.device_left(zigpy_dev_basic)
    await zha_gateway.async_block_till_done()
    assert zha_dev_basic.available is False
    assert zha_dev_basic.on_network is False


async def test_gateway_startup_failure(
    zha_data: ZHAData,
    zigpy_app_controller: ControllerApplication,
) -> None:
    """Test shutdown called when gateway init fails."""

    zha_gateway = await Gateway.async_from_config(zha_data)

    with (
        patch(
            "bellows.zigbee.application.ControllerApplication.new",
            return_value=zigpy_app_controller,
        ),
        patch(
            "zha.application.gateway.Gateway.load_devices",
            side_effect=RuntimeError("load_devices failed"),
        ),
        pytest.raises(RuntimeError, match="load_devices failed"),
    ):
        zha_gateway.shutdown = AsyncMock(wraps=zha_gateway.shutdown)
        await zha_gateway.async_initialize()
        await zha_gateway.async_block_till_done()

    assert zha_gateway.shutdown.await_count == 1


@pytest.mark.parametrize("blocking_call", ["start_network", "load_devices"])
async def test_gateway_startup_cancelled(
    zha_data: ZHAData,
    zigpy_app_controller: ControllerApplication,
    blocking_call: str,
) -> None:
    """Test shutdown called when gateway init is cancelled, e.g. by a setup timeout."""

    entered = asyncio.Event()

    async def block_forever(*args, **kwargs) -> None:
        entered.set()
        await asyncio.Future()

    with (
        patch(
            "bellows.zigbee.application.ControllerApplication.new",
            return_value=zigpy_app_controller,
        ),
        patch.object(
            zigpy_app_controller,
            "shutdown",
            AsyncMock(wraps=zigpy_app_controller.shutdown),
        ) as app_shutdown,
    ):
        zha_gateway = await Gateway.async_from_config(zha_data)
        zha_gateway.shutdown = AsyncMock(wraps=zha_gateway.shutdown)

        with patch.object(
            zigpy_app_controller if blocking_call == "start_network" else zha_gateway,
            blocking_call,
            block_forever,
        ):
            init_task = asyncio.create_task(zha_gateway.async_initialize())
            await entered.wait()
            init_task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await init_task

    assert zha_gateway.shutdown.await_count == 1
    assert app_shutdown.await_count == 1
    assert zha_gateway.application_controller is None
    assert zigpy_app_controller._watchdog_task.cancelled()


async def test_gateway_starts_entity_exception(
    zha_data: ZHAData,
    zigpy_app_controller: ControllerApplication,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test gateway starts when we fail to create an entity."""

    with (
        patch(
            "bellows.zigbee.application.ControllerApplication.new",
            return_value=zigpy_app_controller,
        ),
        patch(
            "bellows.zigbee.application.ControllerApplication",
            return_value=zigpy_app_controller,
        ),
        patch(
            "zha.application.platforms.sensor.DeviceCounterSensor.__init__",
            side_effect=Exception,
        ),
    ):
        zha_gateway = await Gateway.async_from_config(zha_data)
        await zha_gateway.async_initialize()
        await zha_gateway.async_block_till_done()
        await zha_gateway.async_initialize_devices_and_entities()

        assert "Failed to create entity" in caplog.text

        await zha_gateway.shutdown()


async def test_startup_initializes_devices_from_cache_once(
    zha_data: ZHAData,
    zigpy_app_controller: ControllerApplication,
) -> None:
    """Test that startup initializes devices from the zigpy cache only once."""

    zha_data.config.device_options.enable_mains_startup_polling = False
    zigpy_app_controller.add_device(
        nwk=0x1234, ieee=zigpy.types.EUI64.convert("11:22:33:44:55:66:77:88")
    )

    with (
        patch(
            "bellows.zigbee.application.ControllerApplication.new",
            return_value=zigpy_app_controller,
        ),
        patch.object(
            Device,
            "async_initialize",
            autospec=True,
            side_effect=Device.async_initialize,
        ) as mock_initialize,
    ):
        zha_gateway = await Gateway.async_from_config(zha_data)
        await zha_gateway.async_initialize()

        coordinator = zha_gateway.coordinator_zha_device
        assert len(zha_gateway.devices) == 2
        assert mock_initialize.mock_calls == [
            call(device, from_cache=True) for device in zha_gateway.devices.values()
        ]
        mock_initialize.reset_mock()

        # A message received in between, but not handled yet, adds a counter
        counters = zigpy_app_controller.state.counters["ezsp_counters"]
        asyncio.get_running_loop().call_soon(counters.__getitem__, "new_counter")
        await zha_gateway.async_initialize_devices_and_entities()
        await zha_gateway.async_block_till_done(wait_background_tasks=True)

    # Only the coordinator is initialized again, to add a sensor for the counter
    assert mock_initialize.mock_calls == [call(coordinator, from_cache=True)]
    assert any(
        "new_counter" in unique_id for _, unique_id in coordinator.platform_entities
    )
    assert zha_gateway.config.allow_polling is True

    await zha_gateway.shutdown()


@pytest.mark.parametrize(("enabled", "await_count"), [(True, 1), (False, 0)])
async def test_mains_devices_startup_polling_config(
    zha_data: ZHAData,
    zigpy_app_controller: ControllerApplication,
    enabled: bool,
    await_count: int,
) -> None:
    """Test mains powered device startup polling config is respected."""

    with (
        patch(
            "bellows.zigbee.application.ControllerApplication.new",
            return_value=zigpy_app_controller,
        ),
        patch(
            "bellows.zigbee.application.ControllerApplication",
            return_value=zigpy_app_controller,
        ),
    ):
        zha_data.config.device_options.enable_mains_startup_polling = enabled
        zha_gateway = await Gateway.async_from_config(zha_data)
        zha_gateway.async_fetch_updated_state_mains = AsyncMock(
            wraps=zha_gateway.async_fetch_updated_state_mains
        )
        await zha_gateway.async_initialize()
        await zha_gateway.async_block_till_done()
        await zha_gateway.async_initialize_devices_and_entities()
        await zha_gateway.async_block_till_done()

        assert zha_gateway.async_fetch_updated_state_mains.await_count == await_count

        await zha_gateway.shutdown()
        await zha_gateway.async_block_till_done()


async def test_gateway_group_methods(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test creating a group with 2 members."""
    coordinator = await coordinator_mock(zha_gateway)
    zha_gateway.coordinator_zha_device = coordinator
    coordinator._zha_gateway = zha_gateway
    device_light_1 = await device_light_1_mock(zha_gateway)
    device_light_2 = await device_light_2_mock(zha_gateway)
    device_light_1._zha_gateway = zha_gateway
    device_light_2._zha_gateway = zha_gateway

    member_ieee_addresses = [device_light_1.ieee, device_light_2.ieee]
    members = [
        GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1),
        GroupMemberReference(ieee=device_light_2.ieee, endpoint_id=1),
    ]

    # test creating a group with 2 members
    zha_group: Group = await zha_gateway.async_create_zigpy_group("Test Group", members)
    await zha_gateway.async_block_till_done()

    assert zha_group is not None
    assert len(zha_group.members) == 2
    for member in zha_group.members:
        assert member.device.ieee in member_ieee_addresses
        assert member.group == zha_group
        assert member.endpoint is not None

    entity: GroupEntity | None = get_group_entity(zha_group, platform=Platform.LIGHT)
    assert entity is not None

    info = entity.state
    assert info.class_name == "LightGroup"
    assert info.platform == Platform.LIGHT
    assert info.unique_id == f"light_zha_group_0x{zha_group.group_id:04x}"
    assert info.fallback_name == "Test Group"
    assert info.group_id == zha_group.group_id
    assert info.supported_features == LightEntityFeature.TRANSITION
    assert info.min_mireds == 153
    assert info.max_mireds == 500
    assert info.effect_list == [EFFECT_OFF]

    device_1_light_entity = get_entity(device_light_1, platform=Platform.LIGHT)
    device_2_light_entity = get_entity(device_light_2, platform=Platform.LIGHT)
    assert device_1_light_entity != device_2_light_entity

    assert device_1_light_entity is not None
    assert device_2_light_entity is not None

    # test get group by name
    assert zha_group == zha_gateway.get_group(zha_group.name)

    # test removing a group
    await zha_gateway.async_remove_zigpy_group(zha_group.group_id)
    await zha_gateway.async_block_till_done()

    # we shouldn't have the group anymore
    assert zha_gateway.get_group(zha_group.name) is None

    # the group entity should be cleaned up
    with pytest.raises(KeyError):
        get_group_entity(zha_group, platform=Platform.LIGHT)

    # test creating a group with 1 member
    zha_group = await zha_gateway.async_create_zigpy_group(
        "Test Group", [GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1)]
    )
    await zha_gateway.async_block_till_done()

    assert zha_group is not None
    assert len(zha_group.members) == 1
    for member in zha_group.members:
        assert member.device.ieee in [device_light_1.ieee]

    # no entity should be created for a group with a single member
    with pytest.raises(KeyError):
        get_group_entity(zha_group, platform=Platform.LIGHT)

    with patch("zigpy.zcl.Cluster.request", side_effect=TimeoutError):
        await zha_group.members[0].async_remove_from_group()
        assert len(zha_group.members) == 1
        for member in zha_group.members:
            assert member.device.ieee in [device_light_1.ieee]

    await zha_gateway.async_remove_zigpy_group(23)
    await zha_gateway.async_block_till_done()
    assert "Group: 0x0017 could not be found" in caplog.text

    assert zha_gateway.get_group(zha_group.group_id) is not None
    assert zha_gateway.get_group(zha_group.group_id) == zha_group


async def test_group_clear_caches(zha_gateway: Gateway) -> None:
    """Test clearing the caches of a group drops the members without building them."""
    device_light_1 = await device_light_1_mock(zha_gateway)
    device_light_2 = await device_light_2_mock(zha_gateway)

    zha_group = await zha_gateway.async_create_zigpy_group(
        "Test Group",
        [
            GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1),
            GroupMemberReference(ieee=device_light_2.ieee, endpoint_id=1),
        ],
    )
    await zha_gateway.async_block_till_done()

    # both properties are cached
    members = zha_group.members
    entity_unique_ids = zha_group.all_member_entity_unique_ids
    assert len(members) == 2
    assert zha_group.members is members
    assert zha_group.all_member_entity_unique_ids is entity_unique_ids

    with patch("zha.zigbee.group.GroupMember", wraps=GroupMember) as group_member:
        zha_group.clear_caches()

        # nothing is cached anymore, clearing again doesn't build the members
        zha_group.clear_caches()
        assert group_member.call_count == 0

        # the members are only built when they are read
        assert zha_group.members is not members
        assert group_member.call_count == 2

    assert zha_group.all_member_entity_unique_ids is not entity_unique_ids
    assert zha_group.all_member_entity_unique_ids == entity_unique_ids


async def test_group_state_follows_members(zha_gateway: Gateway) -> None:
    """Test the state of a group has the current state of its members."""
    device_light_1 = await device_light_1_mock(zha_gateway)
    device_light_2 = await device_light_2_mock(zha_gateway)

    zha_group = await zha_gateway.async_create_zigpy_group(
        "Test Group",
        [
            GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1),
            GroupMemberReference(ieee=device_light_2.ieee, endpoint_id=1),
        ],
    )
    await zha_gateway.async_block_till_done()

    light = get_entity(device_light_1, platform=Platform.LIGHT)
    on_off = device_light_1.device.endpoints[1].on_off

    for on in (True, False):
        on_off.update_attribute(general.OnOff.AttributeDefs.on_off.id, on)
        await zha_gateway.async_block_till_done()

        members = {member.ieee: member for member in zha_group.state.members}
        assert members[device_light_1.ieee].entities[light.unique_id].on is on


async def test_gateway_create_group_with_id_without_id(zha_gateway: Gateway) -> None:
    """Test creating a group with a specific ID."""

    assert zha_gateway is not None
    coordinator = await coordinator_mock(zha_gateway)
    zha_gateway.coordinator_zha_device = coordinator
    device_light_1 = await device_light_1_mock(zha_gateway)
    coordinator._zha_gateway = zha_gateway
    device_light_1._zha_gateway = zha_gateway

    zha_group = await zha_gateway.async_create_zigpy_group(
        "Test Group",
        [GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1)],
        group_id=0x1234,
    )
    await zha_gateway.async_block_till_done()

    assert len(zha_group.members) == 1
    assert zha_group.members[0].device is device_light_1
    assert zha_group.group_id == 0x1234

    # create group with no group id passed in
    zha_group2 = await zha_gateway.async_create_zigpy_group(
        "Test Group2",
        [GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1)],
    )

    assert len(zha_group2.members) == 1
    assert zha_group2.members[0].device is device_light_1
    assert MIN_ALLOCATED_GROUP_ID <= zha_group2.group_id <= MAX_ALLOCATED_GROUP_ID

    # create group with no group id passed in
    zha_group3 = await zha_gateway.async_create_zigpy_group(
        "Test Group3",
        [GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1)],
    )

    assert len(zha_group3.members) == 1
    assert zha_group3.members[0].device is device_light_1
    assert MIN_ALLOCATED_GROUP_ID <= zha_group3.group_id <= MAX_ALLOCATED_GROUP_ID

    assert len({zha_group.group_id, zha_group2.group_id, zha_group3.group_id}) == 3


@pytest.mark.parametrize("group_id", [0x0000, 0xFFF8, 0xFFFF])
async def test_gateway_create_group_invalid_id(
    zha_gateway: Gateway, group_id: int
) -> None:
    """Test creating a group with an invalid group ID."""

    with pytest.raises(ZHAException, match="is not a valid Zigbee group ID"):
        await zha_gateway.async_create_zigpy_group(
            "Test Group", members=None, group_id=group_id
        )

    assert zha_gateway.get_group("Test Group") is None
    assert len(zha_gateway.application_controller.groups) == 1


@pytest.mark.parametrize("group_id", [0x0001, 0xFFF7])
async def test_gateway_create_group_valid_id(
    zha_gateway: Gateway, group_id: int
) -> None:
    """Test creating a group with a group ID at the edges of the valid range."""

    zha_group = await zha_gateway.async_create_zigpy_group(
        "Test Group", members=None, group_id=group_id
    )
    await zha_gateway.async_block_till_done()

    assert zha_group.group_id == group_id
    assert zha_gateway.get_group(group_id) is zha_group


NOT_GROUPABLE_MATCH = (
    "Cannot add members to group 'Test Group' that are not groupable device endpoints"
)


async def test_gateway_create_group_unknown_device(zha_gateway: Gateway) -> None:
    """Test creating a group with a member that is not a known device."""

    unknown_ieee = zigpy.types.EUI64.convert("11:22:33:44:55:66:77:88")
    member = GroupMemberReference(ieee=unknown_ieee, endpoint_id=1)

    # a member that is passed twice is only named once
    with pytest.raises(
        ZHAException, match=f"{NOT_GROUPABLE_MATCH}: {unknown_ieee} endpoint 1$"
    ):
        await zha_gateway.async_create_zigpy_group("Test Group", [member, member])

    # the group is not created at all, instead of being left without its members
    assert zha_gateway.get_group("Test Group") is None
    assert len(zha_gateway.application_controller.groups) == 1


@pytest.mark.parametrize("endpoint_id", [0, 1, 99])
async def test_gateway_create_group_not_groupable_endpoint(
    zha_gateway: Gateway, endpoint_id: int
) -> None:
    """Test creating a group with an endpoint that cannot join a group."""

    # endpoint 1 exists, but has no `Groups` cluster to join; 0 is the ZDO and 99
    # does not exist at all
    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.OnOff.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_LIGHT,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee="00:11:22:33:44:55:66:77",
    )
    device = await join_zigpy_device(zha_gateway, zigpy_device)
    device._zha_gateway = zha_gateway
    assert general.Groups.cluster_id not in device.device.endpoints[1].in_clusters

    with pytest.raises(ZHAException, match=NOT_GROUPABLE_MATCH):
        await zha_gateway.async_create_zigpy_group(
            "Test Group",
            [GroupMemberReference(ieee=device.ieee, endpoint_id=endpoint_id)],
        )

    # the group is not created at all, instead of being left without its members
    assert zha_gateway.get_group("Test Group") is None
    assert len(zha_gateway.application_controller.groups) == 1


async def test_gateway_create_group_unknown_zigpy_group(zha_gateway: Gateway) -> None:
    """Test a group ID zigpy knows about but ZHA does not is not silently reused."""

    zha_gateway.application_controller.groups.add_group(
        0x4321, "ghost", suppress_event=True
    )
    assert 0x4321 not in zha_gateway.groups

    with pytest.raises(ZHAException, match="already used by group 'ghost'"):
        await zha_gateway.async_create_zigpy_group(
            "Test Group", members=None, group_id=0x4321
        )

    # the group zigpy knows about is untouched, and no second one was created
    assert zha_gateway.application_controller.groups[0x4321].name == "ghost"
    assert len(zha_gateway.application_controller.groups) == 2


async def test_gateway_create_group_without_group_added_listener(
    zha_gateway: Gateway,
) -> None:
    """Test the group is returned without relying on the `group_added` listener."""

    zha_gateway.application_controller.groups.remove_listener(zha_gateway)

    zha_group = await zha_gateway.async_create_zigpy_group("Test Group", members=None)
    await zha_gateway.async_block_till_done()

    assert zha_gateway.groups[zha_group.group_id] is zha_group


@pytest.mark.parametrize("late_acknowledgement", [False, True])
async def test_gateway_create_group_removed_while_creating(
    zha_gateway: Gateway, late_acknowledgement: bool
) -> None:
    """Test a group that is removed while its members are still being added."""

    coordinator = await coordinator_mock(zha_gateway)
    zha_gateway.coordinator_zha_device = coordinator
    coordinator._zha_gateway = zha_gateway
    device_light_1 = await device_light_1_mock(zha_gateway)
    device_light_1._zha_gateway = zha_gateway

    async def _remove_group_while_adding(
        self: Device, endpoint_id: int, group_id: int
    ) -> None:
        await zha_gateway.async_remove_zigpy_group(group_id)
        if late_acknowledgement:
            # the device's `AddGroup` response arrives after the removal
            await self.device.endpoints[endpoint_id].add_to_group(
                group_id, name=f"0x{group_id:04X}"
            )

    with (
        patch.object(Device, "async_add_endpoint_to_group", _remove_group_while_adding),
        pytest.raises(
            ZHAException,
            match="Group 'Test Group' was removed while it was being created",
        ),
    ):
        await zha_gateway.async_create_zigpy_group(
            "Test Group",
            [GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1)],
            group_id=0x1234,
        )

    if late_acknowledgement:
        # a late response recreates the group, under the name that was sent with
        # the `AddGroup` command, and it is left alone: the group ID is no longer
        # ours to remove
        assert zha_gateway.application_controller.groups[0x1234].name == "0x1234"
        assert zha_gateway.groups[0x1234].name == "0x1234"
        assert len(zha_gateway.groups[0x1234].members) == 1
    else:
        # the group is gone on both sides, rather than only in zigpy
        assert 0x1234 not in zha_gateway.application_controller.groups
        assert 0x1234 not in zha_gateway.groups


async def test_gateway_create_group_duplicate(zha_gateway: Gateway) -> None:
    """Test creating a group with an already used group ID or name."""

    zha_group = await zha_gateway.async_create_zigpy_group(
        "Test Group", members=None, group_id=0x1234
    )
    await zha_gateway.async_block_till_done()

    with pytest.raises(
        ZHAException, match="Group ID 0x1234 is already used by group 'Test Group'"
    ):
        await zha_gateway.async_create_zigpy_group(
            "Test Group2", members=None, group_id=0x1234
        )

    with pytest.raises(ZHAException, match="A group named 'Test Group' already exists"):
        await zha_gateway.async_create_zigpy_group("Test Group", members=None)

    # the existing group is untouched and no second group was created
    assert zha_gateway.groups[0x1234] is zha_group
    assert zha_group.name == "Test Group"
    assert zha_gateway.get_group("Test Group2") is None
    # the fixture group and this one
    assert len(zha_gateway.application_controller.groups) == 2


async def test_gateway_create_group_allocates_unused_id(
    zha_gateway: Gateway,
) -> None:
    """Test that a group ID is allocated at random from the valid range."""

    existing_group_id = next(iter(zha_gateway.application_controller.groups))
    # both are inside the allocation range, so rejecting them is not vacuous
    assert MIN_ALLOCATED_GROUP_ID <= GP_GROUP_ID <= MAX_ALLOCATED_GROUP_ID
    assert MIN_ALLOCATED_GROUP_ID <= existing_group_id <= MAX_ALLOCATED_GROUP_ID

    # IDs in use or reserved are rejected
    with patch(
        "zha.application.gateway.random.randint",
        side_effect=[existing_group_id, GP_GROUP_ID, 0x1234],
    ) as randint:
        zha_group = await zha_gateway.async_create_zigpy_group("Test Group", None)
        await zha_gateway.async_block_till_done()

    assert (
        randint.call_args_list
        == [call(MIN_ALLOCATED_GROUP_ID, MAX_ALLOCATED_GROUP_ID)] * 3
    )
    assert MIN_ALLOCATED_GROUP_ID == 0x0100
    assert MAX_ALLOCATED_GROUP_ID == 0xFEFF
    assert zha_group.group_id == 0x1234

    # the group that was just created is rejected as well
    with patch(
        "zha.application.gateway.random.randint",
        side_effect=[zha_group.group_id, 0x1235],
    ):
        zha_group2 = await zha_gateway.async_create_zigpy_group("Test Group2", None)
        await zha_gateway.async_block_till_done()

    assert zha_group2.group_id == 0x1235


async def test_gateway_create_group_without_unused_id(zha_gateway: Gateway) -> None:
    """Test creating a group when no unused group ID is found."""

    with (
        patch(
            "zha.application.gateway.random.randint",
            return_value=next(iter(zha_gateway.application_controller.groups)),
        ) as randint,
        pytest.raises(ZHAException, match="No unused Zigbee group ID is available"),
    ):
        await zha_gateway.async_create_zigpy_group("Test Group", None)

    assert randint.call_count == GROUP_ID_ALLOCATION_ATTEMPTS


async def test_remove_device_cleans_up_group_membership(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test group membership cleanup when removing a device in a group."""

    coordinator = await coordinator_mock(zha_gateway)
    zha_gateway.coordinator_zha_device = coordinator
    coordinator._zha_gateway = zha_gateway
    device_light_1 = await device_light_1_mock(zha_gateway)
    device_light_2 = await device_light_2_mock(zha_gateway)
    device_light_1._zha_gateway = zha_gateway
    device_light_2._zha_gateway = zha_gateway

    member_ieee_addresses = [device_light_1.ieee, device_light_2.ieee]
    members = [
        GroupMemberReference(ieee=device_light_1.ieee, endpoint_id=1),
        GroupMemberReference(ieee=device_light_2.ieee, endpoint_id=1),
    ]

    # test creating a group with 2 members
    zha_group: Group = await zha_gateway.async_create_zigpy_group("Test Group", members)
    await zha_gateway.async_block_till_done()

    assert zha_group is not None
    assert len(zha_group.members) == 2
    for member in zha_group.members:
        assert member.device.ieee in member_ieee_addresses
        assert member.group == zha_group
        assert member.endpoint is not None

    await zha_gateway.async_remove_device(coordinator.ieee)
    await zha_gateway.async_block_till_done()
    assert len(zha_group.members) == 2
    assert (
        f"Removing the active coordinator ({str(coordinator.ieee)}) is not allowed"
        in caplog.text
    )

    non_existent_ieee = zigpy.types.EUI64.convert("01:2d:6f:70:7a:40:79:e8")
    await zha_gateway.async_remove_device(non_existent_ieee)
    await zha_gateway.async_block_till_done()
    assert len(zha_group.members) == 2
    assert f"Device: {str(non_existent_ieee)} could not be found" in caplog.text

    await zha_gateway.async_remove_device(device_light_1.ieee)
    await zha_gateway.async_block_till_done()

    assert len(zha_group.members) == 1
    assert zha_group.members[0].device.ieee == device_light_2.ieee
    assert device_light_1.ieee not in zha_gateway.devices


@pytest.mark.parametrize("radio_concurrency", [1, 2, 8])
async def test_startup_concurrency_limit(
    radio_concurrency: int,
    zigpy_app_controller: ControllerApplication,
    zha_data: ZHAData,
):
    """Test ZHA gateway limits concurrency on startup."""
    zha_gw = Gateway(zha_data)

    with patch(
        "bellows.zigbee.application.ControllerApplication.new",
        return_value=zigpy_app_controller,
    ):
        await zha_gw.async_initialize()

    for i in range(50):
        zigpy_dev = create_mock_zigpy_device(
            zha_gw,
            {
                1: {
                    SIG_EP_INPUT: [
                        general.OnOff.cluster_id,
                        general.LevelControl.cluster_id,
                        lighting.Color.cluster_id,
                        general.Groups.cluster_id,
                    ],
                    SIG_EP_OUTPUT: [],
                    SIG_EP_TYPE: zha.DeviceType.COLOR_DIMMABLE_LIGHT,
                    SIG_EP_PROFILE: zha.PROFILE_ID,
                }
            },
            ieee=f"11:22:33:44:{i:08x}",
            nwk=0x1234 + i,
        )
        zigpy_dev.node_desc.mac_capability_flags |= (
            zigpy.zdo.types.NodeDescriptor.MACCapabilityFlags.MainsPowered
        )

        zha_gw.get_or_create_device(zigpy_dev)

    # Keep track of request concurrency during initialization
    current_concurrency = 0
    concurrencies = []

    async def mock_send_packet(*args, **kwargs):  # pylint: disable=unused-argument
        """Mock send packet."""
        nonlocal current_concurrency

        current_concurrency += 1
        concurrencies.append(current_concurrency)

        await asyncio.sleep(0.001)

        current_concurrency -= 1
        concurrencies.append(current_concurrency)

    type(zha_gw).radio_concurrency = PropertyMock(return_value=radio_concurrency)
    assert zha_gw.radio_concurrency == radio_concurrency

    with patch(
        "zha.zigbee.device.Device.async_initialize",
        side_effect=mock_send_packet,
    ):
        await zha_gw.async_fetch_updated_state_mains()

    await zha_gw.shutdown()

    # Make sure concurrency was always limited
    assert current_concurrency == 0
    assert min(concurrencies) == 0

    if radio_concurrency > 1:
        assert 1 <= max(concurrencies) < zha_gw.radio_concurrency
    else:
        assert 1 == max(concurrencies) == zha_gw.radio_concurrency


@pytest.mark.parametrize(
    "tz",
    [
        None,
        zoneinfo.ZoneInfo("America/New_York"),
    ],
)
async def test_configured_timezone_passed_to_controller(
    tz: zoneinfo.ZoneInfo | None,
    zigpy_app_controller: ControllerApplication,
    zha_data: ZHAData,
) -> None:
    """Test that the configured timezone is forwarded to ControllerApplication.new."""
    zha_data.local_timezone = tz
    zha_gw = Gateway(zha_data)

    with patch(
        "bellows.zigbee.application.ControllerApplication.new",
        AsyncMock(return_value=zigpy_app_controller),
    ) as mock_new:
        await zha_gw.async_initialize()

    assert mock_new.call_args.kwargs["local_timezone"] == tz

    await zha_gw.shutdown()


async def test_update_local_timezone_syncs_controller(
    zha_gateway: Gateway,
) -> None:
    """Test that update_local_timezone keeps ZHAData and the controller in sync."""
    new_tz = zoneinfo.ZoneInfo("Europe/London")

    zha_gateway.update_local_timezone(new_tz)

    assert zha_gateway.config.local_timezone is new_tz
    assert zha_gateway.application_controller.local_timezone is new_tz

    # Also verify clearing to None propagates.
    zha_gateway.update_local_timezone(None)

    assert zha_gateway.config.local_timezone is None
    assert zha_gateway.application_controller.local_timezone is None


async def test_update_local_timezone_before_init(
    zha_data: ZHAData,
) -> None:
    """Test update_local_timezone before and after controller lifecycle."""
    tz = zoneinfo.ZoneInfo("America/Chicago")
    gw = Gateway(zha_data)

    # Before async_initialize: controller is None; must not raise.
    gw.update_local_timezone(tz)
    assert gw.config.local_timezone is tz
    assert gw.application_controller is None

    # After shutdown: controller is reset to None; must not raise.
    await gw.shutdown()
    gw.update_local_timezone(zoneinfo.ZoneInfo("Europe/Paris"))
    assert gw.config.local_timezone == zoneinfo.ZoneInfo("Europe/Paris")
    assert gw.application_controller is None


async def test_update_local_timezone_during_controller_creation(
    zigpy_app_controller: ControllerApplication,
    zha_data: ZHAData,
) -> None:
    """Test a timezone update while ControllerApplication.new() is suspended."""
    new_tz = zoneinfo.ZoneInfo("Europe/London")
    zha_data.local_timezone = None
    zha_gw = Gateway(zha_data)

    async def slow_new(*args: Any, **kwargs: Any) -> ControllerApplication:
        # Simulates the awaited database load: the update lands mid-creation.
        zha_gw.update_local_timezone(new_tz)
        zigpy_app_controller.local_timezone = kwargs["local_timezone"]
        return zigpy_app_controller

    with patch(
        "bellows.zigbee.application.ControllerApplication.new",
        AsyncMock(side_effect=slow_new),
    ):
        await zha_gw.async_initialize()

    assert zha_gw.application_controller.local_timezone is new_tz

    await zha_gw.shutdown()


async def test_gateway_device_removed(zha_gateway: Gateway) -> None:
    """Test ZHA device removal."""

    zigpy_dev_basic = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)
    zha_dev_basic = await join_zigpy_device(zha_gateway, zigpy_dev_basic)
    zha_gateway.device_removed(zigpy_dev_basic)
    await zha_gateway.async_block_till_done()
    assert zha_dev_basic.ieee not in zha_gateway.devices


def _two_quirks_registry() -> DeviceRegistry:
    """Return a registry with a different quirk for each of two models."""
    registry = DeviceRegistry()
    for model in ("Model_A", "Model_B"):
        (
            QuirkBuilder("Fake_Manufacturer", model)
            .friendly_name(model=f"Quirk {model}", manufacturer="Fake_Manufacturer")
            .add_to_registry(registry)
        )
    return registry


def _lifecycle_events(
    events: list[Any],
) -> list[DeviceFullInitEvent | DeviceRemovedEvent]:
    """Return the events which announce an initialized or a removed device."""
    return [
        e for e in events if isinstance(e, DeviceFullInitEvent | DeviceRemovedEvent)
    ]


def _full_init_events(events: list[Any]) -> list[tuple[DevicePairingStatus, bool]]:
    """Return the pairing status and `new_join` of the events for initialized devices."""
    return [
        (event.device_info.pairing_status, event.new_join)
        for event in events
        if isinstance(event, DeviceFullInitEvent)
    ]


@pytest.mark.parametrize("new_model", ["Model_A", "Model_B"])
@pytest.mark.parametrize("during_configuration", [False, True])
async def test_device_removed_during_reinterview(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
    new_model: str,
    during_configuration: bool,
) -> None:
    """A device removed while it is rebuilt after a re-interview stays removed.

    The rebuild is either still tearing down the old entities or already configuring
    the device, which is the same object or a new one (when another quirk matches).
    """
    registry = _two_quirks_registry()
    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_LIGHT,
        manufacturer="Fake_Manufacturer",
        model="Model_A",
        registry=registry,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    assert zha_device.platform_entities

    reinterviewed = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_LIGHT,
        manufacturer="Fake_Manufacturer",
        model=new_model,
        registry=registry,
    )
    configuring = asyncio.Event()
    configured = asyncio.Event()

    async def apply_custom_configuration() -> None:
        configuring.set()
        await asyncio.sleep(0.1)
        configured.set()

    reinterviewed.apply_custom_configuration = apply_custom_configuration

    events: list[Any] = []
    zha_gateway.on_all_events(events.append)
    caplog.clear()

    zha_gateway.device_reinterviewed(reinterviewed)
    if during_configuration:
        await configuring.wait()
    assert configuring.is_set() is during_configuration

    removed_device = zha_gateway.devices[zigpy_device.ieee]
    init_task = zha_gateway._device_init_tasks[zigpy_device.ieee]
    zha_gateway.device_removed(reinterviewed)
    assert init_task.cancelling()
    await zha_gateway.async_block_till_done()

    # The removed device isn't configured (any further)
    assert not configured.is_set()
    assert zigpy_device.ieee not in zha_gateway.devices
    assert zigpy_device.ieee not in zha_gateway._device_init_tasks
    assert [type(event) for event in _lifecycle_events(events)] == [DeviceRemovedEvent]

    # Nothing of the device is left running
    for device in (zha_device, removed_device):
        assert not device.platform_entities
        assert not device._pending_entities
        assert device._availability_check_stopped
    assert "Failed to remove" not in caplog.text


@pytest.mark.parametrize(
    ("rejoin", "method"),
    [
        (False, "async_configure"),
        (False, "async_initialize"),
        (True, "async_configure"),
    ],
)
@pytest.mark.parametrize("absorb_cancellation", [False, True])
async def test_device_removed_during_join(
    zha_gateway: Gateway,
    rejoin: bool,
    method: str,
    absorb_cancellation: bool,
) -> None:
    """A device removed while it is (re)joining isn't announced after its removal.

    Tearing down an entity absorbs a cancellation, so the initialization can carry on.
    """
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    if rejoin:
        zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    else:
        zha_device = zha_gateway.get_or_create_device(zigpy_device)
    original = getattr(zha_device, method)
    started = asyncio.Event()

    async def slow_operation() -> None:
        started.set()
        try:
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            if not absorb_cancellation:
                raise
        await original()

    events: list[Any] = []
    zha_gateway.on_all_events(events.append)

    with patch.object(zha_device, method, side_effect=slow_operation):
        zha_gateway.device_initialized(zigpy_device)
        await started.wait()
        zha_gateway.device_removed(zigpy_device)
        await zha_gateway.async_block_till_done()

    assert zigpy_device.ieee not in zha_gateway.devices
    assert zigpy_device.ieee not in zha_gateway._device_init_tasks
    assert [type(event) for event in _lifecycle_events(events)] == [DeviceRemovedEvent]
    assert not zha_device.platform_entities
    assert not zha_device._pending_entities


@pytest.mark.parametrize("during_configuration", [False, True])
@pytest.mark.parametrize("first_model", ["Model_A", "Model_B"])
@pytest.mark.parametrize("second_model", ["Model_A", "Model_B", None])
async def test_device_operation_replaces_running_rebuild(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
    during_configuration: bool,
    first_model: str,
    second_model: str | None,
) -> None:
    """Another re-interview or a rejoin during a rebuild leaves the device intact.

    Without a second model, the re-interviewed device rejoins.
    """
    registry = _two_quirks_registry()

    def new_zigpy_device(model: str) -> zigpy.device.ZigbeeDevice:
        return create_mock_zigpy_device(
            zha_gateway,
            ZIGPY_DEVICE_LIGHT,
            manufacturer="Fake_Manufacturer",
            model=model,
            registry=registry,
        )

    zigpy_device = new_zigpy_device("Model_A")
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity_keys = set(zha_device.platform_entities)
    assert entity_keys
    group = MagicMock(spec_set=Group)

    configuring = asyncio.Event()

    async def apply_custom_configuration() -> None:
        configuring.set()
        await asyncio.sleep(0.1)

    first = new_zigpy_device(first_model)
    first.apply_custom_configuration = apply_custom_configuration

    events: list[Any] = []
    zha_gateway.on_all_events(events.append)
    entity_events: list[Any] = []
    zha_device.on_all_events(entity_events.append)
    caplog.clear()

    zha_gateway.device_reinterviewed(first)
    if during_configuration:
        await configuring.wait()
    assert configuring.is_set() is during_configuration

    if second_model is None:
        newest = first
        zha_gateway.device_initialized(newest)
    else:
        newest = new_zigpy_device(second_model)
        zha_gateway.device_reinterviewed(newest)
    with patch.dict(zha_gateway.groups, {0x1234: group}):
        await zha_gateway.async_block_till_done()

    current_device = zha_gateway.devices[zigpy_device.ieee]
    assert current_device.device is newest
    assert set(current_device.platform_entities) == entity_keys
    assert not current_device._pending_entities
    assert not current_device._availability_check_stopped
    assert current_device.available
    if current_device is not zha_device:
        assert not zha_device.platform_entities
    # Groups are subscribed to the old entities until then
    assert group.update_entity_subscriptions.called

    # Only the operation that finished announces it
    assert _full_init_events(events) == (
        [(DevicePairingStatus.CONFIGURED, False)]
        if second_model is not None
        else [
            (DevicePairingStatus.CONFIGURED, False),
            (DevicePairingStatus.INITIALIZED, False),
        ]
    )

    # Consumers get the entities of a rebuilt device from its events, but look up the
    # entities of a replaced one
    added = [e for e in entity_events if isinstance(e, DeviceEntityAddedEvent)]
    assert len(added) == (len(entity_keys) if current_device is zha_device else 0)

    assert "Failed to" not in caplog.text
    assert "already taken" not in caplog.text
    assert zigpy_device.ieee not in zha_gateway._device_init_tasks


@pytest.mark.parametrize("during_initialization", [False, True])
async def test_rejoin_finishes_rebuild_that_never_started(
    zha_gateway: Gateway, during_initialization: bool
) -> None:
    """A rejoin takes over a rebuild that was still waiting for a previous one.

    The previous one is tearing down entities, or absorbs the cancellation later on.
    """
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity_keys = set(zha_device.platform_entities)

    first = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    second = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)

    original_initialize = zha_device.async_initialize
    initializing = asyncio.Event()

    async def slow_initialize() -> None:
        initializing.set()
        with suppress(asyncio.CancelledError):
            await asyncio.sleep(0.1)
        await original_initialize()

    with (
        patch.object(
            zha_device,
            "async_rebuild_from_zigpy_device",
            wraps=zha_device.async_rebuild_from_zigpy_device,
        ) as rebuild,
        patch.object(zha_device, "async_initialize", side_effect=slow_initialize),
    ):
        zha_gateway.device_reinterviewed(first)
        if during_initialization:
            await initializing.wait()
        assert initializing.is_set() is during_initialization
        zha_gateway.device_reinterviewed(second)
        zha_gateway.device_initialized(second)
        await zha_gateway.async_block_till_done()

    # The second re-interview was cancelled before it rebuilt the device
    assert rebuild.await_args_list == [call(first), call(second)]
    assert zha_gateway.devices[zigpy_device.ieee] is zha_device
    assert zha_device.device is second
    assert set(zha_device.platform_entities) == entity_keys

    # Later joins of the device are normal ones again
    with patch.object(zha_device, "async_rebuild_from_zigpy_device") as rebuild:
        zha_gateway.device_initialized(second)
        await zha_gateway.async_block_till_done()
    assert not rebuild.mock_calls


@pytest.mark.parametrize("absorb_cancellation", [False, True])
@pytest.mark.parametrize("reinterview", [False, True])
async def test_new_device_announced_by_next_operation(
    zha_gateway: Gateway, absorb_cancellation: bool, reinterview: bool
) -> None:
    """A new device is announced as such, also if its first join was cancelled.

    Consumers only look up all entities of a device when it is new.
    """
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    zha_device = zha_gateway.get_or_create_device(zigpy_device)
    original_initialize = zha_device.async_initialize
    started = asyncio.Event()

    async def slow_initialize() -> None:
        started.set()
        try:
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            if not absorb_cancellation:
                raise
        await original_initialize()

    events: list[Any] = []
    zha_gateway.on_all_events(events.append)

    with patch.object(zha_device, "async_initialize", side_effect=slow_initialize):
        zha_gateway.device_initialized(zigpy_device)
        await started.wait()

    if reinterview:
        zha_gateway.device_reinterviewed(
            create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
        )
    else:
        zha_gateway.device_initialized(zigpy_device)
    await zha_gateway.async_block_till_done()

    assert _full_init_events(events)[0] == (DevicePairingStatus.CONFIGURED, True)
    assert not any(new_join for _, new_join in _full_init_events(events)[1:])
    assert zha_device.platform_entities

    # Only once: later joins are not new ones
    events.clear()
    zha_gateway.device_initialized(zha_device.device)
    await zha_gateway.async_block_till_done()
    assert _full_init_events(events) == [
        (DevicePairingStatus.CONFIGURED, False),
        (DevicePairingStatus.INITIALIZED, False),
    ]


async def test_rejoin_after_failed_rebuild(zha_gateway: Gateway) -> None:
    """A rejoin repeats a rebuild that failed, so entities are added only once."""
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity_keys = set(zha_device.platform_entities)

    events: list[Any] = []
    zha_gateway.on_all_events(events.append)
    zha_device.on_all_events(events.append)

    reinterviewed = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    with patch.object(zha_device, "async_initialize", side_effect=RuntimeError):
        zha_gateway.device_reinterviewed(reinterviewed)
        await zha_gateway.async_block_till_done()
    assert not _full_init_events(events)

    zha_gateway.device_initialized(reinterviewed)
    await zha_gateway.async_block_till_done()

    assert _full_init_events(events) == [
        (DevicePairingStatus.CONFIGURED, False),
        (DevicePairingStatus.INITIALIZED, False),
    ]
    added = [
        (event.platform, event.unique_id)
        for event in events
        if isinstance(event, DeviceEntityAddedEvent)
    ]
    assert len(added) == len(entity_keys)
    assert set(added) == entity_keys == set(zha_device.platform_entities)


async def test_leave_and_rejoin_during_rebuild(zha_gateway: Gateway) -> None:
    """A device that left during its rebuild is only available after it is back."""
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)

    reinterviewed = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    zha_gateway.device_reinterviewed(reinterviewed)
    zha_gateway.device_left(reinterviewed)
    await zha_gateway.async_block_till_done()
    assert zha_device.device is reinterviewed
    assert not zha_device.on_network
    assert not zha_device.available

    zha_gateway.device_reinterviewed(reinterviewed)
    zha_gateway.device_left(reinterviewed)
    zha_gateway.device_initialized(reinterviewed)
    await zha_gateway.async_block_till_done()
    assert zha_device.on_network
    assert zha_device.available
    assert zha_device.platform_entities


@pytest.mark.parametrize("during_rebuild", [False, True])
async def test_rejoin_during_removal(
    zha_gateway: Gateway, during_rebuild: bool
) -> None:
    """A device that joins again while it is torn down is set up from scratch."""
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    old_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity_keys = set(old_device.platform_entities)

    events: list[Any] = []
    zha_gateway.on_all_events(events.append)

    if during_rebuild:
        zha_gateway.device_reinterviewed(
            create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
        )
    zha_gateway.device_removed(zigpy_device)
    assert old_device.platform_entities

    rejoined = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT, nwk=0x1234)
    zha_gateway.device_initialized(rejoined)
    await zha_gateway.async_block_till_done()

    new_device = zha_gateway.devices[zigpy_device.ieee]
    assert new_device is not old_device
    assert new_device.device is rejoined
    assert set(new_device.platform_entities) == entity_keys
    assert not new_device._availability_check_stopped

    assert not old_device.platform_entities
    assert not old_device._pending_entities
    assert old_device._availability_check_stopped

    assert [
        (type(event), event.device_info.nwk) for event in _lifecycle_events(events)
    ] == [
        (DeviceRemovedEvent, zigpy_device.nwk),
        (DeviceFullInitEvent, rejoined.nwk),
        (DeviceFullInitEvent, rejoined.nwk),
    ]
    assert _full_init_events(events) == [
        (DevicePairingStatus.CONFIGURED, True),
        (DevicePairingStatus.INITIALIZED, False),
    ]


@pytest.mark.parametrize("during_configuration", [False, True])
@pytest.mark.parametrize("remove", [False, True])
async def test_shutdown_during_rebuild(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
    during_configuration: bool,
    remove: bool,
) -> None:
    """The shutdown ends a rebuild, or a removal waiting for it, before the teardown."""
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)

    configuring = asyncio.Event()

    async def apply_custom_configuration() -> None:
        configuring.set()
        await asyncio.sleep(0.1)

    reinterviewed = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_LIGHT)
    reinterviewed.apply_custom_configuration = apply_custom_configuration

    events: list[Any] = []
    zha_gateway.on_all_events(events.append)
    caplog.clear()

    zha_gateway.device_reinterviewed(reinterviewed)
    if during_configuration:
        await configuring.wait()
    assert configuring.is_set() is during_configuration
    if remove:
        zha_gateway.device_removed(reinterviewed)

    original_shutdown = zha_gateway.application_controller.shutdown

    async def controller_shutdown() -> None:
        # The device is left alone from its teardown on, not only once the remaining
        # tasks are cancelled at the end of the shutdown
        assert all(task.done() for task in zha_gateway._device_init_tasks.values())
        assert not zha_device.platform_entities
        await original_shutdown()

    with (
        patch.object(
            zha_device, "on_remove", side_effect=zha_device.on_remove
        ) as on_remove,
        patch.object(
            zha_gateway.application_controller,
            "shutdown",
            side_effect=controller_shutdown,
        ) as shutdown,
    ):
        await zha_gateway.shutdown()

    assert on_remove.await_count == 1
    assert shutdown.await_count == 1
    assert [type(event) for event in _lifecycle_events(events)] == (
        [DeviceRemovedEvent] if remove else []
    )
    assert not zha_device.platform_entities
    assert not zha_device._pending_entities
    assert zha_device._availability_check_stopped
    assert not zha_gateway._unfinished_rebuilds
    assert "Failed to" not in caplog.text


async def test_gateway_device_initialized(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test ZHA device initialization."""

    zigpy_dev_basic = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)
    zha_gateway.async_device_initialized = AsyncMock(
        wraps=zha_gateway.async_device_initialized
    )
    zha_gateway.device_initialized(zigpy_dev_basic)
    await zha_gateway.async_block_till_done()

    assert (
        "Cancelling previous initialization task for device 00:0d:6f:00:0a:90:69:e7"
        not in caplog.text
    )

    assert zha_gateway.async_device_initialized.await_count == 1
    assert zha_gateway.async_device_initialized.await_args == call(zigpy_dev_basic)

    zha_gateway.async_device_initialized.reset_mock()

    # call 2x to make sure cancellation of the task happens
    zha_gateway.device_initialized(zigpy_dev_basic)
    assert (
        "Cancelling previous initialization task for device 00:0d:6f:00:0a:90:69:e7"
        not in caplog.text
    )
    zha_gateway.device_initialized(zigpy_dev_basic)
    await zha_gateway.async_block_till_done()

    assert (
        "Cancelling previous initialization task for device 00:0d:6f:00:0a:90:69:e7"
        in caplog.text
    )


async def test_gateway_device_initialized_no_keyerror_on_rapid_rejoin(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression test for #748.

    When a device sends a second join announcement before the first
    initialization task completes, the cancelled task's done-callback
    must not pop the dict entry that now belongs to the replacement
    task — otherwise the replacement's own done-callback raises KeyError.
    """
    zigpy_dev_basic = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)

    loop = asyncio.get_running_loop()
    captured_exceptions: list[BaseException] = []
    original_handler = loop.get_exception_handler()

    def capture_exception(loop_, context):
        if (exc := context.get("exception")) is not None:
            captured_exceptions.append(exc)
        if original_handler is not None:
            original_handler(loop_, context)

    loop.set_exception_handler(capture_exception)
    try:
        zha_gateway.device_initialized(zigpy_dev_basic)
        zha_gateway.device_initialized(zigpy_dev_basic)
        await zha_gateway.async_block_till_done()
    finally:
        loop.set_exception_handler(original_handler)

    assert (
        f"Cancelling previous initialization task for device {zigpy_dev_basic.ieee}"
        in caplog.text
    )
    keyerrors = [e for e in captured_exceptions if isinstance(e, KeyError)]
    assert not keyerrors, f"done-callback raised KeyError(s): {keyerrors}"
    assert zigpy_dev_basic.ieee not in zha_gateway._device_init_tasks


async def test_gateway_device_reinterviewed_no_bookkeeping_loss_on_rapid_event(
    zha_gateway: Gateway,
) -> None:
    """Regression test for the `_device_init_tasks` bookkeeping race.

    Cancelled task's done-callback must not clear the replacement task's
    entry.  Same race as #748/#749 but in `device_reinterviewed`.  The
    previous `pop(..., None)` pattern silently dropped the replacement
    task's entry, which meant a third event would fail to cancel the
    in-flight task.
    """
    zigpy_dev = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # Keep the replacement task in-flight by stalling configure on an event
    # we control. Without this, the reinterview task completes synchronously
    # under eager_start and exits the dict before we get to assert.
    proceed = asyncio.Event()
    original_configure = zha_device.async_configure

    async def stalled_configure() -> None:
        await proceed.wait()
        await original_configure()

    with patch.object(zha_device, "async_configure", side_effect=stalled_configure):
        zha_gateway.device_reinterviewed(zigpy_dev)
        task_1 = zha_gateway._device_init_tasks[zigpy_dev.ieee]

        zha_gateway.device_reinterviewed(zigpy_dev)
        task_2 = zha_gateway._device_init_tasks[zigpy_dev.ieee]
        assert task_2 is not task_1

        # Let task_1's cancellation propagate and its done-callback run.
        with suppress(asyncio.CancelledError):
            await task_1
        await asyncio.sleep(0)

        # The cancelled task's done-callback must not have cleared the dict;
        # the replacement task is still in flight.
        assert zha_gateway._device_init_tasks.get(zigpy_dev.ieee) is task_2

        proceed.set()

    await zha_gateway.async_block_till_done()
    assert zigpy_dev.ieee not in zha_gateway._device_init_tasks


async def test_reinterview_replaces_device_when_quirk_changes(
    zha_gateway: Gateway,
) -> None:
    """A re-interview resolving a different quirk replaces the device object."""
    registry = DeviceRegistry()
    (
        QuirkBuilder("Fake_Manufacturer", "Model_A")
        .friendly_name(model="Quirk A", manufacturer="Fake_Manufacturer")
        .add_to_registry(registry)
    )
    (
        QuirkBuilder("Fake_Manufacturer", "Model_B")
        .friendly_name(model="Quirk B", manufacturer="Fake_Manufacturer")
        .add_to_registry(registry)
    )

    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_BASIC,
        manufacturer="Fake_Manufacturer",
        model="Model_A",
        registry=registry,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    assert zha_device.quirk_applied
    assert zha_device.model == "Quirk A"

    reinterviewed = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_BASIC,
        manufacturer="Fake_Manufacturer",
        model="Model_B",
        registry=registry,
    )
    zha_gateway.device_reinterviewed(reinterviewed)
    await zha_gateway.async_block_till_done()

    new_zha_device = zha_gateway.get_device(zigpy_device.ieee)
    assert new_zha_device is not zha_device
    assert new_zha_device.quirk_applied
    assert new_zha_device.model == "Quirk B"


async def test_reinterview_swap_emits_full_init_configured(
    zha_gateway: Gateway,
) -> None:
    """A re-interview that replaces the device emits a CONFIGURED full-init event.

    HA repoints its (IEEE-keyed) device proxy off this event, so the swap must
    still surface it with `CONFIGURED` status and `new_join=False`.
    """
    registry = DeviceRegistry()
    (
        QuirkBuilder("Fake_Manufacturer", "Model_A")
        .friendly_name(model="Quirk A", manufacturer="Fake_Manufacturer")
        .add_to_registry(registry)
    )
    (
        QuirkBuilder("Fake_Manufacturer", "Model_B")
        .friendly_name(model="Quirk B", manufacturer="Fake_Manufacturer")
        .add_to_registry(registry)
    )

    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_BASIC,
        manufacturer="Fake_Manufacturer",
        model="Model_A",
        registry=registry,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)

    events = []
    zha_gateway.on_all_events(events.append)

    reinterviewed = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_BASIC,
        manufacturer="Fake_Manufacturer",
        model="Model_B",
        registry=registry,
    )
    zha_gateway.device_reinterviewed(reinterviewed)
    await zha_gateway.async_block_till_done()

    assert zha_gateway.get_device(zigpy_device.ieee) is not zha_device

    full_inits = [e for e in events if isinstance(e, DeviceFullInitEvent)]
    assert len(full_inits) == 1
    assert full_inits[0].device_info.pairing_status is DevicePairingStatus.CONFIGURED
    assert full_inits[0].new_join is False


async def test_reinterview_rebuilds_in_place_when_quirk_unchanged(
    zha_gateway: Gateway,
) -> None:
    """A re-interview resolving the same quirk rebuilds in place, preserving identity."""
    registry = DeviceRegistry()
    (
        QuirkBuilder("Fake_Manufacturer", "Model_A")
        .friendly_name(model="Quirk A", manufacturer="Fake_Manufacturer")
        .add_to_registry(registry)
    )

    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_BASIC,
        manufacturer="Fake_Manufacturer",
        model="Model_A",
        registry=registry,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)

    reinterviewed = create_mock_zigpy_device(
        zha_gateway,
        ZIGPY_DEVICE_BASIC,
        manufacturer="Fake_Manufacturer",
        model="Model_A",
        registry=registry,
    )
    zha_gateway.device_reinterviewed(reinterviewed)
    await zha_gateway.async_block_till_done()

    assert zha_gateway.get_device(zigpy_device.ieee) is zha_device


async def test_reinterview_in_place_events(zha_gateway: Gateway) -> None:
    """An in-place reinterview that changes the entity set emits add/remove events."""

    # For simplicity, assume the device changes its model during a reinterview
    registry = DeviceRegistry()
    registry.register(
        QuirkRegistryEntry(
            device_match=DeviceMatch(
                applies_to=(ModelInfo("Fake_Manufacturer", "Model_A"),)
            )
        )
    )
    registry.register(
        QuirkRegistryEntry(
            device_match=DeviceMatch(
                applies_to=(ModelInfo("Fake_Manufacturer", "Model_B"),)
            )
        )
    )

    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [
                    general.Basic.cluster_id,
                    general.OnOff.cluster_id,
                    measurement.TemperatureMeasurement.cluster_id,
                ],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="Fake_Manufacturer",
        model="Model_A",
        registry=registry,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    assert zha_device._initialized is True

    ieee = zigpy_device.ieee

    before = {e.unique_id for e in zha_device.platform_entities.values()}
    assert "00:0d:6f:00:0a:90:69:e7-1-1026" in before
    assert "00:0d:6f:00:0a:90:69:e7-1-1029" not in before

    events = []
    zha_device.on_all_events(events.append)

    # Re-interview into a device that drops the temperature sensor and adds a humidity
    # sensor (the OnOff switch is unchanged).
    reinterviewed = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [
                    general.Basic.cluster_id,
                    general.OnOff.cluster_id,
                    measurement.RelativeHumidity.cluster_id,
                ],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="Fake_Manufacturer",
        model="Model_B",
        registry=registry,
    )
    zha_gateway.device_reinterviewed(reinterviewed)
    await zha_gateway.async_block_till_done()

    # Rebuilt in place: same object, still initialized, new zigpy device bound.
    assert zha_gateway.get_device(ieee) is zha_device
    assert zha_device.device is reinterviewed
    assert zha_device._initialized is True

    after = {e.unique_id for e in zha_device.platform_entities.values()}
    assert "00:0d:6f:00:0a:90:69:e7-1-1029" in after
    assert "00:0d:6f:00:0a:90:69:e7-1-1026" not in after

    entity_events = [
        e
        for e in events
        if isinstance(e, (DeviceEntityAddedEvent, DeviceEntityRemovedEvent))
    ]
    assert entity_events == [
        # Old ones were removed
        DeviceEntityRemovedEvent(
            platform=Platform.SENSOR, unique_id="00:0d:6f:00:0a:90:69:e7-1-0-rssi"
        ),
        DeviceEntityRemovedEvent(
            platform=Platform.SENSOR, unique_id="00:0d:6f:00:0a:90:69:e7-1-0-lqi"
        ),
        DeviceEntityRemovedEvent(
            platform=Platform.SENSOR, unique_id="00:0d:6f:00:0a:90:69:e7-1-1026"
        ),
        DeviceEntityRemovedEvent(
            platform=Platform.SWITCH, unique_id="00:0d:6f:00:0a:90:69:e7-1-6"
        ),
        # And new ones added
        DeviceEntityAddedEvent(
            platform=Platform.SENSOR, unique_id="00:0d:6f:00:0a:90:69:e7-1-0-rssi"
        ),
        DeviceEntityAddedEvent(
            platform=Platform.SENSOR, unique_id="00:0d:6f:00:0a:90:69:e7-1-0-lqi"
        ),
        DeviceEntityAddedEvent(
            platform=Platform.SENSOR, unique_id="00:0d:6f:00:0a:90:69:e7-1-1029"
        ),
        DeviceEntityAddedEvent(
            platform=Platform.SWITCH, unique_id="00:0d:6f:00:0a:90:69:e7-1-6"
        ),
    ]


def test_gateway_raw_device_initialized(
    zha_gateway: Gateway,
) -> None:
    """Test Zigpy raw device initialized."""

    zigpy_dev_basic = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)
    zha_gateway.emit = MagicMock(wraps=zha_gateway.emit)
    zha_gateway.raw_device_initialized(zigpy_dev_basic)

    assert zha_gateway.emit.call_count == 1
    assert zha_gateway.emit.call_args == call(
        "raw_device_initialized",
        RawDeviceInitializedEvent(
            device_info=RawDeviceInitializedDeviceInfo(
                ieee=zigpy.types.EUI64.convert("00:0d:6f:00:0a:90:69:e7"),
                nwk=0xB79C,
                pairing_status=DevicePairingStatus.INTERVIEW_COMPLETE,
                model="FakeModel",
                manufacturer="FakeManufacturer",
                signature={
                    "manufacturer": "FakeManufacturer",
                    "model": "FakeModel",
                    "node_desc": {
                        "logical_type": LogicalType.EndDevice,
                        "complex_descriptor_available": 0,
                        "user_descriptor_available": 0,
                        "reserved": 0,
                        "aps_flags": 0,
                        "frequency_band": NodeDescriptor.FrequencyBand.Freq2400MHz,
                        "mac_capability_flags": NodeDescriptor.MACCapabilityFlags.AllocateAddress,
                        "manufacturer_code": 4151,
                        "maximum_buffer_size": 127,
                        "maximum_incoming_transfer_size": 100,
                        "server_mask": 10752,
                        "maximum_outgoing_transfer_size": 100,
                        "descriptor_capability_field": NodeDescriptor.DescriptorCapability.NONE,
                    },
                    "endpoints": {
                        1: {
                            "profile_id": 260,
                            "device_type": zha.DeviceType.ON_OFF_SWITCH,
                            "input_clusters": [0],
                            "output_clusters": [],
                        }
                    },
                },
            ),
            event_type="zha_gateway_message",
            event="raw_device_initialized",
        ),
    )


def test_gateway_device_joined(
    zha_gateway: Gateway,
) -> None:
    """Test Zigpy raw device initialized."""

    zigpy_dev_basic = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)
    zha_gateway.emit = MagicMock(wraps=zha_gateway.emit)
    zha_gateway.device_joined(zigpy_dev_basic)

    assert zha_gateway.emit.call_count == 1
    assert zha_gateway.emit.call_args == call(
        "device_joined",
        DeviceJoinedEvent(
            device_info=DeviceJoinedDeviceInfo(
                ieee=zigpy.types.EUI64.convert("00:0d:6f:00:0a:90:69:e7"),
                nwk=0xB79C,
                pairing_status=DevicePairingStatus.PAIRED,
            )
        ),
    )


def test_gateway_connection_lost(zha_gateway: Gateway) -> None:
    """Test Zigpy raw device initialized."""

    exception = Exception("Test exception")
    zha_gateway.emit = MagicMock(wraps=zha_gateway.emit)
    zha_gateway.connection_lost(exception)

    assert zha_gateway.emit.call_count == 1
    assert zha_gateway.emit.call_args == call(
        ZHA_GW_MSG_CONNECTION_LOST,
        ConnectionLostEvent(
            exception=exception,
            event=ZHA_GW_MSG_CONNECTION_LOST,
            event_type=ZHA_GW_MSG,
        ),
    )


async def test_pollers_skip(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test pollers skip when they should."""

    assert "Global updater interval skipped" not in caplog.text

    assert zha_gateway.config.allow_polling is True
    zha_gateway.config.allow_polling = False
    assert zha_gateway.config.allow_polling is False

    sleep_time = zha_gateway.global_updater.__polling_interval + 2

    await asyncio.sleep(sleep_time)
    await zha_gateway.async_block_till_done(wait_background_tasks=True)

    assert "Global updater interval skipped" in caplog.text


async def test_global_updater_guards(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test global updater guards."""

    already_registered = (
        "listener already registered with global updater - nothing to register"
    )
    not_registered = "listener not registered with global updater - nothing to remove"

    assert already_registered not in caplog.text
    assert not_registered not in caplog.text

    def listener():
        pass

    zha_gateway.global_updater.register_update_listener(listener)

    assert already_registered not in caplog.text

    zha_gateway.global_updater.register_update_listener(listener)

    assert already_registered in caplog.text

    zha_gateway.global_updater.remove_update_listener(listener)

    assert not_registered not in caplog.text

    zha_gateway.global_updater.remove_update_listener(listener)

    assert not_registered in caplog.text


async def test_gateway_handle_message(
    zha_gateway: Gateway,
) -> None:
    """Test handle message."""

    zigpy_dev_basic = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE_BASIC)
    zha_dev_basic = await join_zigpy_device(zha_gateway, zigpy_dev_basic)
    assert zha_dev_basic.available is True
    assert zha_dev_basic.on_network is True

    zha_dev_basic.on_network = False

    assert zha_dev_basic.available is False
    assert zha_dev_basic.on_network is False

    zha_gateway.handle_message(
        zha_dev_basic.device,
        zha.PROFILE_ID,
        general.Basic.cluster_id,
        1,
        1,
        b"",
    )

    assert zha_dev_basic.available is True
    assert zha_dev_basic.on_network is True


def test_radio_type():
    """Test radio type."""

    assert RadioType.list() == [
        "EZSP = Silicon Labs EmberZNet protocol: Elelabs, HUSBZB-1, Telegesis",
        "ZNP = Texas Instruments Z-Stack ZNP protocol: CC253x, CC26x2, CC13x2",
        "deCONZ = dresden elektronik deCONZ protocol: ConBee I/II, RaspBee I/II",
        "Ziggurat = Open source host-side Zigbee stack in Rust",
        "ZiGate = ZiGate Zigbee radios: PiZiGate, ZiGate USB-TTL, ZiGate WiFi",
        "XBee = Digi XBee Zigbee radios: Digi XBee Series 2, 2C, 3",
    ]

    assert (
        RadioType.get_by_description(
            "EZSP = Silicon Labs EmberZNet protocol: Elelabs, HUSBZB-1, Telegesis"
        )
        == RadioType.ezsp
    )

    assert RadioType.ezsp.description == (
        "EZSP = Silicon Labs EmberZNet protocol: Elelabs, HUSBZB-1, Telegesis"
    )

    with pytest.raises(ValueError):
        RadioType.get_by_description("Invalid description")


@pytest.mark.parametrize(
    ("country_code", "yaml_config", "expected_country_code"),
    [
        (None, {}, None),
        ("US", {}, "US"),
        ("GB", {}, "GB"),
        ("US", {CONF_NWK: {}}, "US"),
        ("US", {CONF_NWK: {CONF_NWK_COUNTRY_CODE: "GB"}}, "GB"),
    ],
)
async def test_country_code_passthrough(
    zha_data: ZHAData,
    country_code: str | None,
    yaml_config: dict,
    expected_country_code: str | None,
) -> None:
    """Test country code passthrough from Home Assistant to zigpy."""
    zha_data.country_code = country_code
    zha_data.zigpy_config = yaml_config

    gateway = Gateway(zha_data)
    _, app_config = gateway.get_application_controller_data()

    assert (
        app_config.get(CONF_NWK, {}).get(CONF_NWK_COUNTRY_CODE) == expected_country_code
    )


async def test_gateway_network_scan(zha_gateway: Gateway) -> None:
    """Test gateway network_scan method."""
    channels = zigpy.types.Channels.from_channel_list([11, 15, 20, 25])
    duration_exp = 3

    # Create mock network beacons
    mock_beacon1 = zigpy.types.NetworkBeacon(
        src=0x1234,
        channel=11,
        pan_id=0xABCD,
        extended_pan_id=zigpy.types.ExtendedPanId.convert("00:11:22:33:44:55:66:77"),
        permit_joining=True,
        router_capacity=True,
        device_capacity=False,
        lqi=150,
        rssi=-45,
        nwk_update_id=0,
        stack_profile=2,
        protocol_version=2,
    )

    mock_beacon2 = zigpy.types.NetworkBeacon(
        src=None,
        channel=15,
        pan_id=0xEF01,
        extended_pan_id=zigpy.types.ExtendedPanId.convert("aa:bb:cc:dd:ee:ff:00:11"),
        permit_joining=False,
        router_capacity=False,
        device_capacity=True,
        lqi=100,
        rssi=-60,
        nwk_update_id=1,
        stack_profile=2,
        protocol_version=2,
    )

    # Mock the application_controller's network_scan method
    async def mock_network_scan(channels, duration_exp):
        yield mock_beacon1
        yield mock_beacon2

    with patch.object(
        zha_gateway.application_controller,
        "network_scan",
        side_effect=mock_network_scan,
    ) as mock_scan:
        beacons = []
        async for beacon in zha_gateway.network_scan(channels, duration_exp):
            beacons.append(beacon)

        assert beacons == [mock_beacon1, mock_beacon2]
        assert mock_scan.mock_calls == [
            call(channels=channels, duration_exp=duration_exp)
        ]


async def test_gateway_energy_scan(zha_gateway: Gateway) -> None:
    """Test gateway energy_scan method."""
    channels = zigpy.types.Channels.from_channel_list([11, 15, 20, 25])
    expected_results = {
        11: 45.5,
        15: 78.2,
        20: 32.1,
        25: 91.7,
    }

    with patch.object(
        zha_gateway.application_controller, "energy_scan", return_value=expected_results
    ) as mock_scan:
        results = await zha_gateway.energy_scan(channels, 4, 1)

        assert results == expected_results
        assert mock_scan.mock_calls == [
            call(channels=channels, duration_exp=4, count=1)
        ]


async def test_gateway_shutdown_device_on_remove_failure(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that gateway shutdown continues when device.on_remove fails."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/centralite-3320-l.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    with patch.object(
        zha_device, "on_remove", side_effect=Exception("Device removal failed")
    ):
        await zha_gateway.shutdown()
        await zha_gateway.async_block_till_done()

    assert "Failed to remove device" in caplog.text
    assert "Device removal failed" in caplog.text


@pytest.mark.parametrize("shutdown_fails", [False, True])
async def test_gateway_shutdown_detaches_controller_listeners(
    zha_gateway: Gateway,
    shutdown_fails: bool,
) -> None:
    """Retained controllers and groups must not notify a retired gateway."""
    controller = zha_gateway.application_controller
    original_shutdown = controller.shutdown
    zigpy_dev = await zigpy_device_from_json(
        controller, "tests/data/devices/centralite-3320-l.json"
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    original_remove = zha_device.on_remove

    async def remove() -> None:
        controller.listener_event("connection_lost", None)
        controller.groups.listener_event("group_added", MagicMock())
        connection_lost.assert_not_called()
        group_added.assert_not_called()
        await original_remove()

    async def shutdown() -> None:
        await original_shutdown()
        if shutdown_fails:
            raise RuntimeError("transport shutdown failed")

    with (
        patch.object(zha_gateway, "connection_lost") as connection_lost,
        patch.object(zha_gateway, "group_added") as group_added,
        patch.object(controller, "shutdown", side_effect=shutdown),
        patch.object(zha_device, "on_remove", side_effect=remove) as device_remove,
    ):
        controller.listener_event("connection_lost", None)
        controller.groups.listener_event("group_added", MagicMock())
        connection_lost.assert_called_once()
        group_added.assert_called_once()
        connection_lost.reset_mock()
        group_added.reset_mock()

        if shutdown_fails:
            with pytest.raises(RuntimeError, match="transport shutdown failed"):
                await zha_gateway.shutdown()
        else:
            await zha_gateway.shutdown()

        device_remove.assert_awaited_once()
        controller.listener_event("connection_lost", None)
        controller.groups.listener_event("group_added", MagicMock())
        connection_lost.assert_not_called()
        group_added.assert_not_called()


async def test_gateway_shutdown_group_on_remove_failure(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that gateway shutdown continues when group.on_remove fails."""
    zigpy_dev_1 = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device_1 = await join_zigpy_device(zha_gateway, zigpy_dev_1)

    zha_group = await zha_gateway.async_create_zigpy_group(
        "Test Group",
        [GroupMemberReference(ieee=zha_device_1.ieee, endpoint_id=1)],
    )
    await zha_gateway.async_block_till_done()

    with patch.object(
        zha_group, "on_remove", side_effect=Exception("Group removal failed")
    ):
        await zha_gateway.shutdown()
        await zha_gateway.async_block_till_done()

    assert "Failed to remove group" in caplog.text
    assert "Group removal failed" in caplog.text


async def test_group_on_remove_entity_failure(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that group.on_remove continues when group entity removal fails."""
    zigpy_dev_1 = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zigpy_dev_2 = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-e26-opal-1000lm-0x23094631.json",
    )
    zha_device_1 = await join_zigpy_device(zha_gateway, zigpy_dev_1)
    zha_device_2 = await join_zigpy_device(zha_gateway, zigpy_dev_2)

    members = [
        GroupMemberReference(ieee=zha_device_1.ieee, endpoint_id=1),
        GroupMemberReference(ieee=zha_device_2.ieee, endpoint_id=1),
    ]

    zha_group = await zha_gateway.async_create_zigpy_group("Test Group", members)
    await zha_gateway.async_block_till_done()

    group_entity = get_group_entity(zha_group, platform=Platform.LIGHT)

    with patch.object(
        group_entity, "on_remove", side_effect=Exception("Group entity removal failed")
    ):
        await zha_group.on_remove()

    assert "Failed to remove group entity" in caplog.text
    assert "Group entity removal failed" in caplog.text
