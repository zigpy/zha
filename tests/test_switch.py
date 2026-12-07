"""Test zha switch."""

import asyncio
import json
import logging
import pathlib
from unittest.mock import call, patch

import pytest
from zhaquirks.builder import QuirkBuilder
from zhaquirks.clusters import CustomCluster
from zhaquirks.const import (
    DEVICE_TYPE,
    ENDPOINTS,
    INPUT_CLUSTERS,
    OUTPUT_CLUSTERS,
    PROFILE_ID,
)
from zhaquirks.legacy import CustomDevice
from zigpy.exceptions import ZigbeeException
from zigpy.profiles import zha
import zigpy.types as t
from zigpy.typing import UNDEFINED
from zigpy.zcl.clusters import closures, general
from zigpy.zcl.clusters.general import BinaryOutput
from zigpy.zcl.clusters.manufacturer_specific import ManufacturerSpecificCluster
import zigpy.zcl.foundation as zcl_f

from tests.common import (
    SIG_EP_INPUT,
    SIG_EP_OUTPUT,
    SIG_EP_PROFILE,
    SIG_EP_TYPE,
    create_mock_zigpy_device,
    get_entity,
    get_group_entity,
    group_entity_availability_test,
    join_zigpy_device,
    send_attributes_report,
    update_attribute_cache,
    zigpy_device_from_device_data,
    zigpy_device_from_json,
)
from zha.application import Platform
from zha.application.gateway import Gateway
from zha.application.platforms import GroupEntity, PlatformEntity
from zha.application.platforms.switch import BinaryOutputSwitch, Switch
from zha.exceptions import ZHAException
from zha.quirks import QUIRK_REGISTRY_ENTRY_ATTR, DeviceRegistry
from zha.zigbee.device import Device
from zha.zigbee.group import Group, GroupMemberReference

ON = 1
OFF = 0
IEEE_GROUPABLE_DEVICE = "01:2d:6f:00:0a:90:69:e8"
IEEE_GROUPABLE_DEVICE2 = "02:2d:6f:00:0a:90:69:e8"
_LOGGER = logging.getLogger(__name__)


ZIGPY_DEVICE = {
    1: {
        SIG_EP_INPUT: [general.Basic.cluster_id, general.OnOff.cluster_id],
        SIG_EP_OUTPUT: [],
        SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
        SIG_EP_PROFILE: zha.PROFILE_ID,
    }
}


ZIGPY_COVER_DEVICE = {
    1: {
        SIG_EP_PROFILE: zha.PROFILE_ID,
        SIG_EP_TYPE: zha.DeviceType.WINDOW_COVERING_DEVICE,
        SIG_EP_INPUT: [
            general.Basic.cluster_id,
            closures.WindowCovering.cluster_id,
        ],
        SIG_EP_OUTPUT: [],
    }
}


async def device_switch_1_mock(zha_gateway: Gateway) -> Device:
    """Test zha switch platform."""

    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Groups.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee=IEEE_GROUPABLE_DEVICE,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    return zha_device


async def device_switch_2_mock(zha_gateway: Gateway) -> Device:
    """Test zha switch platform."""

    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Groups.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee=IEEE_GROUPABLE_DEVICE2,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    return zha_device


async def test_switch(zha_gateway: Gateway) -> None:
    """Test zha switch platform."""
    zigpy_device = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE)
    zigpy_device.node_desc.mac_capability_flags |= (
        0b_0000_0100  # this one is mains powered
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    cluster = zigpy_device.endpoints.get(1).on_off
    entity: PlatformEntity = get_entity(zha_device, Platform.SWITCH)

    assert bool(bool(entity.state.is_on)) is False

    # turn on at switch
    await send_attributes_report(
        zha_gateway, cluster, {general.OnOff.AttributeDefs.on_off: 1}
    )
    assert bool(entity.state.is_on) is True

    # turn off at switch
    await send_attributes_report(
        zha_gateway, cluster, {general.OnOff.AttributeDefs.on_off: 0}
    )
    assert bool(entity.state.is_on) is False

    # turn on from client
    with patch(
        "zigpy.zcl.Cluster.request",
        return_value=[0x00, zcl_f.Status.SUCCESS],
    ):
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert bool(entity.state.is_on) is True
        assert len(cluster.request.mock_calls) == 1
        assert cluster.request.call_args == call(
            False,
            ON,
            cluster.commands_by_name["on"].schema,
            expect_reply=True,
            manufacturer=None,
        )

    # Fail turn off from client
    with (
        patch(
            "zigpy.zcl.Cluster.request",
            return_value=[0x01, zcl_f.Status.FAILURE],
        ),
        pytest.raises(ZHAException, match="Failed to turn off"),
    ):
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert bool(entity.state.is_on) is True
        assert len(cluster.request.mock_calls) == 1
        assert cluster.request.call_args == call(
            False,
            OFF,
            cluster.commands_by_name["off"].schema,
            expect_reply=True,
            manufacturer=None,
        )

    # turn off from client
    with patch(
        "zigpy.zcl.Cluster.request",
        return_value=[0x01, zcl_f.Status.SUCCESS],
    ):
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert bool(entity.state.is_on) is False
        assert len(cluster.request.mock_calls) == 1
        assert cluster.request.call_args == call(
            False,
            OFF,
            cluster.commands_by_name["off"].schema,
            expect_reply=True,
            manufacturer=None,
        )

    # Fail turn on from client
    with (
        patch(
            "zigpy.zcl.Cluster.request",
            return_value=[0x01, zcl_f.Status.FAILURE],
        ),
        pytest.raises(ZHAException, match="Failed to turn on"),
    ):
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert bool(entity.state.is_on) is False
        assert len(cluster.request.mock_calls) == 1
        assert cluster.request.call_args == call(
            False,
            ON,
            cluster.commands_by_name["on"].schema,
            expect_reply=True,
            manufacturer=None,
        )

    # test updating entity state from client
    cluster.read_attributes.reset_mock()
    assert bool(entity.state.is_on) is False
    cluster.PLUGGED_ATTR_READS = {"on_off": True}
    await entity.async_update()
    await zha_gateway.async_block_till_done()
    assert cluster.read_attributes.await_count == 1
    assert cluster.read_attributes.await_args == call(
        ["on_off"], allow_cache=False, only_cache=False, manufacturer=UNDEFINED
    )
    assert bool(entity.state.is_on) is True


async def test_zha_group_switch_entity(zha_gateway: Gateway) -> None:
    """Test the switch entity for a ZHA group."""
    device_switch_1 = await device_switch_1_mock(zha_gateway)
    device_switch_2 = await device_switch_2_mock(zha_gateway)
    member_ieee_addresses = [device_switch_1.ieee, device_switch_2.ieee]
    members = [
        GroupMemberReference(ieee=device_switch_1.ieee, endpoint_id=1),
        GroupMemberReference(ieee=device_switch_2.ieee, endpoint_id=1),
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

    entity: GroupEntity = get_group_entity(zha_group, platform=Platform.SWITCH)
    assert entity.group_id == zha_group.group_id
    assert entity.state.fallback_name == zha_group.name

    group_cluster_on_off = zha_group.zigpy_group.endpoint[general.OnOff.cluster_id]
    dev1_cluster_on_off = device_switch_1.device.endpoints[1].on_off
    dev2_cluster_on_off = device_switch_2.device.endpoints[1].on_off

    # test that the lights were created and are off
    assert bool(entity.state.is_on) is False

    # turn on from HA
    with patch(
        "zigpy.zcl.Cluster.request",
        return_value=[0x00, zcl_f.Status.SUCCESS],
    ):
        # turn on via UI
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert len(group_cluster_on_off.request.mock_calls) == 1
        assert group_cluster_on_off.request.call_args == call(
            False,
            ON,
            group_cluster_on_off.commands_by_name["on"].schema,
            expect_reply=True,
            manufacturer=None,
        )
    assert bool(entity.state.is_on) is True

    # turn off from HA
    with patch(
        "zigpy.zcl.Cluster.request",
        return_value=[0x01, zcl_f.Status.SUCCESS],
    ):
        # turn off via UI
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert len(group_cluster_on_off.request.mock_calls) == 1
        assert group_cluster_on_off.request.call_args == call(
            False,
            OFF,
            group_cluster_on_off.commands_by_name["off"].schema,
            expect_reply=True,
            manufacturer=None,
        )
    assert bool(entity.state.is_on) is False

    # test some of the group logic to make sure we key off states correctly
    await send_attributes_report(
        zha_gateway, dev1_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 1}
    )
    await send_attributes_report(
        zha_gateway, dev2_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 1}
    )
    await zha_gateway.async_block_till_done()

    # group member updates are debounced
    assert bool(entity.state.is_on) is False
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()

    # test that group light is on
    assert bool(entity.state.is_on) is True

    await send_attributes_report(
        zha_gateway, dev1_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 0}
    )
    await zha_gateway.async_block_till_done()

    # test that group light is still on
    assert bool(entity.state.is_on) is True

    await send_attributes_report(
        zha_gateway, dev2_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 0}
    )
    await zha_gateway.async_block_till_done()

    # group member updates are debounced
    assert bool(entity.state.is_on) is True
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()

    # test that group light is now off
    assert bool(entity.state.is_on) is False

    await send_attributes_report(
        zha_gateway, dev1_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 1}
    )
    await zha_gateway.async_block_till_done()

    # group member updates are debounced
    assert bool(entity.state.is_on) is False
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()

    # test that group light is now back on
    assert bool(entity.state.is_on) is True

    await group_entity_availability_test(
        zha_gateway, device_switch_1, device_switch_2, entity
    )


class WindowDetectionFunctionQuirk(CustomDevice):
    """Quirk with window detection function attribute."""

    class TuyaManufCluster(CustomCluster, ManufacturerSpecificCluster):
        """Tuya manufacturer specific cluster."""

        cluster_id = 0xEF00
        ep_attribute = "tuya_manufacturer"

        attributes = {
            0xEF01: ("window_detection_function", t.Bool),
            0xEF02: ("window_detection_function_inverter", t.Bool),
        }

        def __init__(self, *args, **kwargs):
            """Initialize with task."""
            super().__init__(*args, **kwargs)
            self._attr_cache.update(
                {0xEF01: False}
            )  # entity won't be created without this

    replacement = {
        ENDPOINTS: {
            1: {
                PROFILE_ID: zha.PROFILE_ID,
                DEVICE_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                INPUT_CLUSTERS: [general.Basic.cluster_id, TuyaManufCluster],
                OUTPUT_CLUSTERS: [],
            },
        }
    }


async def test_switch_configurable(
    zha_gateway: Gateway,
) -> None:
    """Test ZHA configurable switch platform."""

    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="_TZE200_b6wax7g0",
        quirk=WindowDetectionFunctionQuirk,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    cluster = zigpy_dev.endpoints[1].tuya_manufacturer
    entity = get_entity(zha_device, platform=Platform.SWITCH)

    # test that the state has changed from unavailable to off
    assert bool(entity.state.is_on) is False

    # turn on at switch
    await send_attributes_report(
        zha_gateway, cluster, {"window_detection_function": True}
    )
    assert bool(entity.state.is_on) is True

    # turn off at switch
    await send_attributes_report(
        zha_gateway, cluster, {"window_detection_function": False}
    )
    assert bool(entity.state.is_on) is False

    # turn on from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.Status.SUCCESS, zcl_f.Status.SUCCESS],
    ):
        # turn on via UI
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": True}, manufacturer=UNDEFINED)
        ]

    cluster.write_attributes.reset_mock()

    # turn off from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.Status.SUCCESS, zcl_f.Status.SUCCESS],
    ):
        # turn off via UI
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": False}, manufacturer=UNDEFINED)
        ]

    cluster.read_attributes.reset_mock()
    await entity.async_update()
    await zha_gateway.async_block_till_done()
    # the mocking doesn't update the attr cache so this flips back to initial value
    assert cluster.read_attributes.call_count == 1
    assert [
        call(
            [
                "window_detection_function",
                "window_detection_function_inverter",
            ],
            allow_cache=False,
            only_cache=False,
            manufacturer=UNDEFINED,
        )
    ] == cluster.read_attributes.call_args_list

    cluster.write_attributes.reset_mock()
    cluster.write_attributes.side_effect = ZigbeeException

    with pytest.raises(ZigbeeException):
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()

    assert cluster.write_attributes.mock_calls == [
        call({"window_detection_function": False}, manufacturer=UNDEFINED),
    ]

    cluster.write_attributes.side_effect = None

    # test inverter
    cluster.write_attributes.reset_mock()
    cluster._attr_cache.update({0xEF02: True})

    await entity.async_turn_off()
    await zha_gateway.async_block_till_done()
    assert cluster.write_attributes.mock_calls == [
        call({"window_detection_function": True}, manufacturer=UNDEFINED)
    ]

    cluster.write_attributes.reset_mock()
    await entity.async_turn_on()
    await zha_gateway.async_block_till_done()
    assert cluster.write_attributes.mock_calls == [
        call({"window_detection_function": False}, manufacturer=UNDEFINED)
    ]


async def test_switch_configurable_custom_on_off_values(zha_gateway: Gateway) -> None:
    """Test ZHA configurable switch platform."""

    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="manufacturer",
        model="model",
    )

    registry = DeviceRegistry()
    (
        QuirkBuilder(zigpy_dev.manufacturer, zigpy_dev.model)
        .adds(WindowDetectionFunctionQuirk.TuyaManufCluster)
        .switch(
            "window_detection_function",
            WindowDetectionFunctionQuirk.TuyaManufCluster.cluster_id,
            on_value=3,
            off_value=5,
            translation_key="window_detection_function",
            fallback_name="Window detection function",
        )
        .add_to_registry(registry)
    )

    zigpy_device_ = registry.resolve(zigpy_dev)

    assert getattr(zigpy_device_, QUIRK_REGISTRY_ENTRY_ATTR, None) is not None
    cluster = zigpy_device_.endpoints[1].tuya_manufacturer
    cluster.PLUGGED_ATTR_READS = {"window_detection_function": 5}
    update_attribute_cache(cluster)

    zha_device = await join_zigpy_device(zha_gateway, zigpy_device_)

    entity = get_entity(zha_device, platform=Platform.SWITCH)

    assert bool(entity.state.is_on) is False

    # turn on at switch
    await send_attributes_report(zha_gateway, cluster, {"window_detection_function": 3})
    assert bool(entity.state.is_on) is True

    # turn off at switch
    await send_attributes_report(zha_gateway, cluster, {"window_detection_function": 5})
    assert bool(entity.state.is_on) is False

    # turn on from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.WriteAttributesResponse.deserialize(b"\x00")[0]],
    ):
        # turn on via UI
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": 3}, manufacturer=UNDEFINED)
        ]
        cluster.write_attributes.reset_mock()

    # turn off from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.WriteAttributesResponse.deserialize(b"\x00")[0]],
    ):
        # turn off via UI
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": 5}, manufacturer=UNDEFINED)
        ]


async def test_switch_configurable_custom_on_off_values_force_inverted(
    zha_gateway: Gateway,
) -> None:
    """Test ZHA configurable switch platform."""

    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="manufacturer2",
        model="model2",
    )

    registry = DeviceRegistry()
    (
        QuirkBuilder(zigpy_dev.manufacturer, zigpy_dev.model)
        .adds(WindowDetectionFunctionQuirk.TuyaManufCluster)
        .switch(
            "window_detection_function",
            WindowDetectionFunctionQuirk.TuyaManufCluster.cluster_id,
            on_value=3,
            off_value=5,
            force_inverted=True,
            translation_key="window_detection_function",
            fallback_name="Window detection function",
        )
        .add_to_registry(registry)
    )

    zigpy_device_ = registry.resolve(zigpy_dev)

    assert getattr(zigpy_device_, QUIRK_REGISTRY_ENTRY_ATTR, None) is not None
    cluster = zigpy_device_.endpoints[1].tuya_manufacturer
    cluster.PLUGGED_ATTR_READS = {"window_detection_function": 5}
    update_attribute_cache(cluster)

    zha_device = await join_zigpy_device(zha_gateway, zigpy_device_)

    entity = get_entity(zha_device, platform=Platform.SWITCH)

    assert bool(entity.state.is_on) is True

    # turn on at switch
    await send_attributes_report(zha_gateway, cluster, {"window_detection_function": 3})
    assert bool(entity.state.is_on) is False

    # turn off at switch
    await send_attributes_report(zha_gateway, cluster, {"window_detection_function": 5})
    assert bool(entity.state.is_on) is True

    # turn on from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.WriteAttributesResponse.deserialize(b"\x00")[0]],
    ):
        # turn on via UI
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": 5}, manufacturer=UNDEFINED)
        ]
        cluster.write_attributes.reset_mock()

    # turn off from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.WriteAttributesResponse.deserialize(b"\x00")[0]],
    ):
        # turn off via UI
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": 3}, manufacturer=UNDEFINED)
        ]


async def test_switch_configurable_custom_on_off_values_inverter_attribute(
    zha_gateway: Gateway,
) -> None:
    """Test ZHA configurable switch platform."""

    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="manufacturer3",
        model="model3",
    )

    registry = DeviceRegistry()
    (
        QuirkBuilder(zigpy_dev.manufacturer, zigpy_dev.model)
        .adds(WindowDetectionFunctionQuirk.TuyaManufCluster)
        .switch(
            "window_detection_function",
            WindowDetectionFunctionQuirk.TuyaManufCluster.cluster_id,
            on_value=3,
            off_value=5,
            invert_attribute_name="window_detection_function_inverter",
            translation_key="window_detection_function",
            fallback_name="Window detection function",
        )
        .add_to_registry(registry)
    )

    zigpy_device_ = registry.resolve(zigpy_dev)

    assert getattr(zigpy_device_, QUIRK_REGISTRY_ENTRY_ATTR, None) is not None
    cluster = zigpy_device_.endpoints[1].tuya_manufacturer
    cluster.PLUGGED_ATTR_READS = {
        "window_detection_function": 5,
        "window_detection_function_inverter": t.Bool(True),
    }
    update_attribute_cache(cluster)

    zha_device = await join_zigpy_device(zha_gateway, zigpy_device_)

    entity = get_entity(zha_device, platform=Platform.SWITCH)

    assert bool(entity.state.is_on) is True

    # turn on at switch
    await send_attributes_report(zha_gateway, cluster, {"window_detection_function": 3})
    assert bool(entity.state.is_on) is False

    # turn off at switch
    await send_attributes_report(zha_gateway, cluster, {"window_detection_function": 5})
    assert bool(entity.state.is_on) is True

    # turn on from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.WriteAttributesResponse.deserialize(b"\x00")[0]],
    ):
        # turn on via UI
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": 5}, manufacturer=UNDEFINED)
        ]
        cluster.write_attributes.reset_mock()

    # turn off from HA
    with patch(
        "zigpy.zcl.Cluster.write_attributes",
        return_value=[zcl_f.WriteAttributesResponse.deserialize(b"\x00")[0]],
    ):
        # turn off via UI
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.mock_calls == [
            call({"window_detection_function": 3}, manufacturer=UNDEFINED)
        ]


WCAttrs = closures.WindowCovering.AttributeDefs
WCT = closures.WindowCovering.WindowCoveringType
WCCS = closures.WindowCovering.ConfigStatus
WCM = closures.WindowCovering.WindowCoveringMode


async def test_cover_inversion_switch(zha_gateway: Gateway) -> None:
    """Test ZHA cover platform."""

    # load up cover domain
    zigpy_cover_device = create_mock_zigpy_device(zha_gateway, ZIGPY_COVER_DEVICE)
    cluster = zigpy_cover_device.endpoints[1].window_covering
    cluster.PLUGGED_ATTR_READS = {
        WCAttrs.current_position_lift_percentage.name: 65,
        WCAttrs.current_position_tilt_percentage.name: 42,
        WCAttrs.window_covering_type.name: WCT.Tilt_blind_tilt_and_lift,
        WCAttrs.config_status.name: WCCS(~WCCS.Open_up_commands_reversed),
        WCAttrs.window_covering_mode.name: WCM(WCM.LEDs_display_feedback),
    }
    update_attribute_cache(cluster)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_cover_device)
    entity = get_entity(zha_device, platform=Platform.SWITCH)
    assert not entity.is_on
    assert cluster.read_attributes.call_count == 2
    assert (
        WCAttrs.current_position_lift_percentage.name
        in cluster.read_attributes.call_args[0][0]
    )
    assert (
        WCAttrs.current_position_tilt_percentage.name
        in cluster.read_attributes.call_args[0][0]
    )

    # test update
    prev_call_count = cluster.read_attributes.call_count
    await entity.async_update()
    await zha_gateway.async_block_till_done()
    assert cluster.read_attributes.call_count == prev_call_count + 1
    assert bool(entity.state.is_on) is False

    # test to see the state remains after tilting to 0%
    await send_attributes_report(
        zha_gateway, cluster, {WCAttrs.current_position_tilt_percentage: 0}
    )
    assert bool(entity.state.is_on) is False

    with patch(
        "zigpy.zcl.Cluster.write_attributes", return_value=[0x1, zcl_f.Status.SUCCESS]
    ):
        cluster.PLUGGED_ATTR_READS = {
            WCAttrs.config_status.name: WCCS.Operational
            | WCCS.Open_up_commands_reversed,
        }
        # turn on from UI
        await entity.async_turn_on()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.call_count == 1
        assert cluster.write_attributes.call_args_list[0] == call(
            {
                WCAttrs.window_covering_mode.name: WCM.Motor_direction_reversed
                | WCM.LEDs_display_feedback
            },
            manufacturer=UNDEFINED,
        )

        assert bool(entity.state.is_on) is True

        cluster.write_attributes.reset_mock()

        # turn off from UI
        cluster.PLUGGED_ATTR_READS = {
            WCAttrs.config_status.name: WCCS.Operational,
        }
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.call_count == 1
        assert cluster.write_attributes.call_args_list[0] == call(
            {WCAttrs.window_covering_mode.name: WCM.LEDs_display_feedback},
            manufacturer=UNDEFINED,
        )

        assert bool(entity.state.is_on) is False

        cluster.write_attributes.reset_mock()

        # test that sending the command again does not result in a write
        await entity.async_turn_off()
        await zha_gateway.async_block_till_done()
        assert cluster.write_attributes.call_count == 0

        assert bool(entity.state.is_on) is False


async def test_cover_inversion_switch_not_created(zha_gateway: Gateway) -> None:
    """Test ZHA cover platform."""

    # load up cover domain
    zigpy_cover_device = create_mock_zigpy_device(zha_gateway, ZIGPY_COVER_DEVICE)
    cluster = zigpy_cover_device.endpoints[1].window_covering
    cluster.PLUGGED_ATTR_READS = {
        WCAttrs.current_position_lift_percentage.name: 65,
        WCAttrs.current_position_tilt_percentage.name: 42,
        WCAttrs.config_status.name: WCCS(~WCCS.Open_up_commands_reversed),
    }
    update_attribute_cache(cluster)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_cover_device)

    assert cluster.read_attributes.call_count == 2
    assert (
        WCAttrs.current_position_lift_percentage.name
        in cluster.read_attributes.call_args[0][0]
    )
    assert (
        WCAttrs.current_position_tilt_percentage.name
        in cluster.read_attributes.call_args[0][0]
    )

    # entity should not be created when mode or config status aren't present
    with pytest.raises(KeyError):
        get_entity(zha_device, platform=Platform.SWITCH)


async def test_binary_output_cluster(zha_gateway: Gateway) -> None:
    """Test ZHA switch platform with binary output cluster."""

    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/espressif-zigbeebinaryanalogdevice.json",
    )
    cluster = zigpy_device.endpoints[1].binary_output
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    switch_entity = get_entity(zha_device, platform=Platform.SWITCH)

    # Clear out the attribute first, to test handling of the missing state
    cluster.update_attribute(BinaryOutput.AttributeDefs.present_value.id, None)

    assert switch_entity.state.fallback_name == "Entity Description"
    assert switch_entity.state.is_on is False

    # Turn it on
    cluster.write_attributes.reset_mock()
    await switch_entity.async_turn_on()
    assert cluster.write_attributes.mock_calls == [
        call({"present_value": True}, manufacturer=UNDEFINED)
    ]
    assert switch_entity.state.is_on is True

    # Turn it off
    cluster.write_attributes.reset_mock()
    await switch_entity.async_turn_off()
    assert cluster.write_attributes.mock_calls == [
        call({"present_value": False}, manufacturer=UNDEFINED)
    ]
    assert switch_entity.state.is_on is False

    # Report an attribute change
    await send_attributes_report(
        zha_gateway,
        cluster,
        {BinaryOutput.AttributeDefs.present_value: t.Bool(False)},
    )
    assert switch_entity.state.is_on is False

    # Force an update
    cluster.read_attributes.reset_mock()
    cluster.PLUGGED_ATTR_READS = {BinaryOutput.AttributeDefs.present_value.name: True}

    await switch_entity.async_update()
    assert switch_entity.state.is_on is True

    assert cluster.read_attributes.mock_calls == [
        call(
            [BinaryOutput.AttributeDefs.present_value.name],
            allow_cache=False,
            only_cache=False,
            manufacturer=UNDEFINED,
        )
    ]


@pytest.mark.parametrize("via_on_network", [False, True])
async def test_group_state_ignores_unavailable_members(
    zha_gateway: Gateway, via_on_network: bool
) -> None:
    """Test that an unavailable member does not keep the group on."""
    device_switch_1 = await device_switch_1_mock(zha_gateway)
    device_switch_2 = await device_switch_2_mock(zha_gateway)
    members = [
        GroupMemberReference(ieee=device_switch_1.ieee, endpoint_id=1),
        GroupMemberReference(ieee=device_switch_2.ieee, endpoint_id=1),
    ]
    zha_group: Group = await zha_gateway.async_create_zigpy_group("Test Group", members)
    await zha_gateway.async_block_till_done()

    entity: GroupEntity = get_group_entity(zha_group, platform=Platform.SWITCH)
    device_2_entity = get_entity(device_switch_2, platform=Platform.SWITCH)

    dev1_cluster_on_off = device_switch_1.device.endpoints[1].on_off
    dev2_cluster_on_off = device_switch_2.device.endpoints[1].on_off

    # both members on, so the group is on
    await send_attributes_report(
        zha_gateway, dev1_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 1}
    )
    await send_attributes_report(
        zha_gateway, dev2_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 1}
    )
    # group member updates are debounced
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert bool(entity.state.is_on) is True

    # the second member drops off the network while it is still on
    if via_on_network:
        device_switch_2.on_network = False
    else:
        device_switch_2.update_available(False)
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert device_2_entity.state.available is False
    assert bool(device_2_entity.state.is_on) is True

    # turning the reachable member off turns the group off
    await send_attributes_report(
        zha_gateway, dev1_cluster_on_off, {general.OnOff.AttributeDefs.on_off: 0}
    )
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert bool(entity.state.is_on) is False

    # once it is reachable again its state counts, and the group is on
    if via_on_network:
        device_switch_2.on_network = True
    else:
        device_switch_2.update_available(True)
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert bool(entity.state.is_on) is True


async def test_group_ignores_config_switches(zha_gateway: Gateway) -> None:
    """Test that config switches of group members are not part of the group."""
    device_data_text = await asyncio.get_running_loop().run_in_executor(
        None,
        pathlib.Path("tests/data/devices/sonoff-s60zbtpf-0x00002103.json").read_text,
    )

    devices: list[Device] = []
    for ieee in (IEEE_GROUPABLE_DEVICE, IEEE_GROUPABLE_DEVICE2):
        device_data = json.loads(device_data_text)
        device_data["ieee"] = ieee
        zigpy_device = zigpy_device_from_device_data(
            app=zha_gateway.application_controller, device_data=device_data
        )
        devices.append(await join_zigpy_device(zha_gateway, zigpy_device))

    zha_group: Group = await zha_gateway.async_create_zigpy_group(
        "Test Group",
        [GroupMemberReference(ieee=device.ieee, endpoint_id=1) for device in devices],
    )
    await zha_gateway.async_block_till_done()

    entity: GroupEntity = get_group_entity(zha_group, platform=Platform.SWITCH)

    relay_entities = [
        get_entity(device, platform=Platform.SWITCH, exact_entity_type=Switch)
        for device in devices
    ]
    led_entities = [
        get_entity(device, platform=Platform.SWITCH, qualifier="network_led")
        for device in devices
    ]

    # only the relays are group members, not the "Network LED" config switches
    assert zha_group.get_platform_entities(Platform.SWITCH) == relay_entities
    for member in zha_group.members:
        assert member.associated_entities
        assert all(e.group_member for e in member.associated_entities)
    for led_entity in led_entities:
        assert led_entity.unique_id not in zha_group.all_member_entity_unique_ids

    # relays off, but the network LEDs on: the group is off
    for device in devices:
        await send_attributes_report(
            zha_gateway,
            device.device.endpoints[1].on_off,
            {general.OnOff.AttributeDefs.on_off: 0},
        )
        await send_attributes_report(
            zha_gateway, device.device.endpoints[1].ewelink, {"network_led": 1}
        )
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()

    assert all(led_entity.state.is_on for led_entity in led_entities)
    assert all(not relay_entity.state.is_on for relay_entity in relay_entities)
    assert bool(entity.state.is_on) is False

    # turning a relay on turns the group on
    await send_attributes_report(
        zha_gateway,
        devices[0].device.endpoints[1].on_off,
        {general.OnOff.AttributeDefs.on_off: 1},
    )
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert bool(entity.state.is_on) is True


@pytest.mark.parametrize("description", ["", "  "])
async def test_binary_output_blank_description(
    zha_gateway: Gateway, description: str
) -> None:
    """Test a blank description doesn't name a binary output switch."""
    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/espressif-zigbeebinaryanalogdevice.json",
    )
    zigpy_device.endpoints[1].binary_output.update_attribute(
        BinaryOutput.AttributeDefs.description.id, description
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    switch_entity = get_entity(zha_device, platform=Platform.SWITCH)

    assert type(switch_entity) is BinaryOutputSwitch
    assert switch_entity.state.fallback_name is None
    assert switch_entity.state.translation_key == "switch"


@pytest.mark.parametrize(
    ("description", "fallback_name"), [("", None), ("Relay", "Relay")]
)
async def test_binary_output_quirk_translation_key(
    zha_gateway: Gateway, description: str, fallback_name: str | None
) -> None:
    """Test a translation key set by a quirk is kept, with or without description."""
    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/espressif-zigbeebinaryanalogdevice.json",
    )

    registry = DeviceRegistry()
    (
        QuirkBuilder(zigpy_device.manufacturer, zigpy_device.model)
        .change_entity_metadata(
            endpoint_id=1,
            cluster_id=BinaryOutput.cluster_id,
            new_translation_key="custom_binary_output",
        )
        .add_to_registry(registry)
    )
    zigpy_device = registry.resolve(zigpy_device)

    zigpy_device.endpoints[1].binary_output.update_attribute(
        BinaryOutput.AttributeDefs.description.id, description
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    switch_entity = get_entity(zha_device, platform=Platform.SWITCH)

    assert type(switch_entity) is BinaryOutputSwitch
    assert switch_entity.state.fallback_name == fallback_name
    assert switch_entity.state.translation_key == "custom_binary_output"


async def test_group_ignores_binary_output_switches(zha_gateway: Gateway) -> None:
    """Test that binary output switches don't get a switch group entity."""
    devices: list[Device] = []
    for ieee in (IEEE_GROUPABLE_DEVICE, IEEE_GROUPABLE_DEVICE2):
        zigpy_device = create_mock_zigpy_device(
            zha_gateway,
            {
                1: {
                    SIG_EP_INPUT: [BinaryOutput.cluster_id, general.Groups.cluster_id],
                    SIG_EP_OUTPUT: [],
                    SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                    SIG_EP_PROFILE: zha.PROFILE_ID,
                }
            },
            ieee=ieee,
        )
        zigpy_device.endpoints[1].binary_output.update_attribute(
            BinaryOutput.AttributeDefs.description.id, "Relay"
        )
        devices.append(await join_zigpy_device(zha_gateway, zigpy_device))

    zha_group: Group = await zha_gateway.async_create_zigpy_group(
        "Test Group",
        [GroupMemberReference(ieee=device.ieee, endpoint_id=1) for device in devices],
    )
    await zha_gateway.async_block_till_done()

    # group `OnOff` commands don't reach the `BinaryOutput` cluster
    for device in devices:
        entity = get_entity(device, platform=Platform.SWITCH)
        assert type(entity) is BinaryOutputSwitch
        assert entity.group_member is False
    assert zha_group.group_entities == {}


async def test_group_state_follows_membership_changes(zha_gateway: Gateway) -> None:
    """Test that the group state is recomputed when members are removed or added."""
    devices: list[Device] = [
        await device_switch_1_mock(zha_gateway),
        await device_switch_2_mock(zha_gateway),
    ]
    zigpy_dev_3 = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Groups.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee="03:2d:6f:00:0a:90:69:e8",
    )
    devices.append(await join_zigpy_device(zha_gateway, zigpy_dev_3))
    member_3 = GroupMemberReference(ieee=devices[2].ieee, endpoint_id=1)

    zha_group: Group = await zha_gateway.async_create_zigpy_group(
        "Test Group",
        [GroupMemberReference(ieee=device.ieee, endpoint_id=1) for device in devices],
    )
    await zha_gateway.async_block_till_done()
    entity: GroupEntity = get_group_entity(zha_group, platform=Platform.SWITCH)

    # only the third member is on, so the group is on
    await send_attributes_report(
        zha_gateway, devices[2].device.endpoints[1].on_off, {0: 1}
    )
    # group member updates are debounced
    await asyncio.sleep(1)
    await zha_gateway.async_block_till_done()
    assert bool(entity.state.is_on) is True

    # removing it leaves two members that are both off, so the group turns off
    await zha_group.async_remove_members([member_3])
    # recomputed synchronously, before the group event, not by a debounced update
    await zha_gateway.async_block_till_done()
    assert len(zha_group.members) == 2
    assert get_group_entity(zha_group, platform=Platform.SWITCH) is entity
    assert bool(entity.state.is_on) is False

    # adding it back while it is still on turns the group on again
    await zha_group.async_add_members([member_3])
    # recomputed synchronously, before the group event, not by a debounced update
    await zha_gateway.async_block_till_done()
    assert len(zha_group.members) == 3
    assert get_group_entity(zha_group, platform=Platform.SWITCH) is entity
    assert bool(entity.state.is_on) is True
