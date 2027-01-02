"""Test zhaws binary sensor."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, call

import pytest
from zhaquirks.builder import QuirkBuilder
from zhaquirks.clusters import CustomCluster
from zhaquirks.device import CustomZigpyDevice
from zhaquirks.tuya import TuyaCommand
from zhaquirks.tuya.tuya_valve import ParksideTuyaValveManufCluster
import zigpy.exceptions
from zigpy.profiles import zha
import zigpy.profiles.zha
from zigpy.typing import UNDEFINED
from zigpy.zcl import ClusterType
from zigpy.zcl.clusters import general, measurement, security
from zigpy.zcl.clusters.general import OnOff
from zigpy.zcl.foundation import BaseAttributeDefs, ZCLCommandDef

from tests.common import (
    SIG_EP_INPUT,
    SIG_EP_OUTPUT,
    SIG_EP_PROFILE,
    SIG_EP_TYPE,
    create_mock_zigpy_device,
    find_entity,
    get_entity,
    join_zigpy_device,
    make_zcl_header,
    send_attributes_report,
    update_attribute_cache,
    zigpy_device_from_json,
)
from zha.application import Platform
from zha.application.gateway import Gateway
from zha.application.platforms import PlatformEntity
from zha.application.platforms.binary_sensor import (
    Accelerometer,
    BinarySensor,
    FrostLock,
    IASZone,
    Occupancy,
)
from zha.application.platforms.binary_sensor.const import BinarySensorDeviceClass
from zha.application.platforms.const import SMARTTHINGS_ACCELERATION_CLUSTER
from zha.quirks import DeviceRegistry
from zha.zigbee.device import Device

DEVICE_IAS = {
    1: {
        SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
        SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.IAS_ZONE,
        SIG_EP_INPUT: [security.IasZone.cluster_id],
        SIG_EP_OUTPUT: [],
    }
}


DEVICE_OCCUPANCY = {
    1: {
        SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
        SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.OCCUPANCY_SENSOR,
        SIG_EP_INPUT: [measurement.OccupancySensing.cluster_id],
        SIG_EP_OUTPUT: [],
    }
}

DEVICE_GENERAL = {
    1: {
        SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
        SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SENSOR,
        SIG_EP_INPUT: [general.BinaryInput.cluster_id],
        SIG_EP_OUTPUT: [],
    }
}

DEVICE_SMARTTHINGS_MULTI = {
    1: {
        SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
        SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.IAS_ZONE,
        SIG_EP_INPUT: [
            general.Basic.cluster_id,
            general.PowerConfiguration.cluster_id,
            general.Identify.cluster_id,
            general.PollControl.cluster_id,
            measurement.TemperatureMeasurement.cluster_id,
            security.IasZone.cluster_id,
            SMARTTHINGS_ACCELERATION_CLUSTER,
        ],
        SIG_EP_OUTPUT: [general.Identify.cluster_id, general.Ota.cluster_id],
    }
}


async def async_test_binary_sensor_occupancy(
    zha_gateway: Gateway,
    cluster: general.OnOff,
    entity: Occupancy,
    plugs: dict[str, int],
) -> None:
    """Test getting on and off messages for binary sensors."""
    # binary sensor on
    await send_attributes_report(
        zha_gateway, cluster, {measurement.OccupancySensing.AttributeDefs.occupancy: 1}
    )
    assert entity.is_on

    # binary sensor off
    await send_attributes_report(
        zha_gateway, cluster, {measurement.OccupancySensing.AttributeDefs.occupancy: 0}
    )
    assert entity.is_on is False

    # test refresh
    cluster.read_attributes.reset_mock()
    assert entity.is_on is False
    cluster.PLUGGED_ATTR_READS = plugs
    update_attribute_cache(cluster)
    await entity.async_update()
    await zha_gateway.async_block_till_done()
    assert cluster.read_attributes.await_count == 1
    assert cluster.read_attributes.await_args == call(
        ["occupancy"], allow_cache=False, only_cache=False, manufacturer=UNDEFINED
    )
    assert entity.is_on


async def async_test_iaszone_on_off(
    zha_gateway: Gateway,
    cluster: security.IasZone,
    entity: IASZone,
    plugs: dict[str, int],
) -> None:
    """Test getting on and off messages for iaszone binary sensors."""
    # binary sensor on
    cluster.listener_event("cluster_command", 1, 0, [1])
    await zha_gateway.async_block_till_done()
    assert entity.is_on

    # binary sensor off
    cluster.listener_event("cluster_command", 1, 0, [0])
    await zha_gateway.async_block_till_done()
    assert entity.is_on is False

    # check that binary sensor remains off when non-alarm bits change
    cluster.listener_event("cluster_command", 1, 0, [0b1111111100])
    await zha_gateway.async_block_till_done()
    assert entity.is_on is False

    # test refresh
    cluster.read_attributes.reset_mock()
    assert entity.is_on is False
    cluster.PLUGGED_ATTR_READS = plugs
    update_attribute_cache(cluster)
    await entity.async_update()
    await zha_gateway.async_block_till_done()
    assert cluster.read_attributes.await_count == 1
    assert cluster.read_attributes.await_args == call(
        ["zone_status"], allow_cache=False, only_cache=False, manufacturer=UNDEFINED
    )
    assert entity.is_on


@pytest.mark.parametrize(
    "device, on_off_test, cluster_name, entity_type, plugs",
    [
        (
            DEVICE_IAS,
            async_test_iaszone_on_off,
            "ias_zone",
            IASZone,
            {"zone_status": 1},
        ),
        (
            DEVICE_OCCUPANCY,
            async_test_binary_sensor_occupancy,
            "occupancy",
            Occupancy,
            {"occupancy": 1},
        ),
    ],
)
async def test_binary_sensor(
    zha_gateway: Gateway,
    device: dict,
    on_off_test: Callable[..., Awaitable[None]],
    cluster_name: str,
    entity_type: type,
    plugs: dict[str, int],
) -> None:
    """Test ZHA binary_sensor platform."""
    zigpy_device = create_mock_zigpy_device(zha_gateway, device)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)

    entity: PlatformEntity = find_entity(zha_device, Platform.BINARY_SENSOR)
    assert entity is not None
    assert isinstance(entity, entity_type)
    assert entity.PLATFORM == Platform.BINARY_SENSOR

    assert entity.fallback_name is None
    assert entity.is_on is False

    # test getting messages that trigger and reset the sensors
    cluster = getattr(zigpy_device.endpoints[1], cluster_name)
    await on_off_test(zha_gateway, cluster, entity, plugs)


async def test_binary_sensor_general(
    zha_gateway: Gateway,
) -> None:
    """Test binary sensor general - description."""
    zigpy_device = create_mock_zigpy_device(
        zha_gateway, DEVICE_GENERAL, manufacturer="DevManuf", model="DevModel"
    )

    cluster = getattr(zigpy_device.endpoints[1], "binary_input")
    cluster.PLUGGED_ATTR_READS = {"description": "Binary Input", "present_value": 1}
    update_attribute_cache(cluster)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity: PlatformEntity = find_entity(zha_device, Platform.BINARY_SENSOR)

    await entity.async_update()
    await zha_gateway.async_block_till_done()
    assert entity.fallback_name == "Binary Input"
    assert entity.translation_key is None


async def test_smarttthings_multi(
    zha_gateway: Gateway,
) -> None:
    """Test smartthings multi."""
    zigpy_device = create_mock_zigpy_device(
        zha_gateway, DEVICE_SMARTTHINGS_MULTI, manufacturer="Samjin", model="multi"
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)

    entity: PlatformEntity = get_entity(
        zha_device, Platform.BINARY_SENSOR, entity_type=Accelerometer
    )
    assert entity is not None
    assert isinstance(entity, Accelerometer)
    assert entity.PLATFORM == Platform.BINARY_SENSOR
    assert entity.is_on is False

    # SmartThingsAccelerationEvent (virtual entity) re-emits attribute updates on
    # the SmartThings acceleration cluster as zha_events on the device.
    accel_cluster = zigpy_device.endpoints[1].in_clusters[
        SMARTTHINGS_ACCELERATION_CLUSTER
    ]
    events: list[Any] = []
    zha_device.on_event("zha_event", events.append)

    await send_attributes_report(zha_gateway, accel_cluster, {"x_axis": 120})

    zha_events = [
        e
        for e in events
        if e.data.get("command") == "attribute_updated"
        and e.data.get("cluster_id") == SMARTTHINGS_ACCELERATION_CLUSTER
    ]
    assert len(zha_events) == 1
    assert zha_events[0].data["args"] == {
        "attribute_id": 18,
        "attribute_name": "x_axis",
        "attribute_value": 120,
    }


async def test_quirks_binary_sensor_attr_converter(zha_gateway: Gateway) -> None:
    """Test ZHA quirks v2 binary_sensor with attribute_converter."""

    registry = DeviceRegistry()
    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.Basic.cluster_id, general.OnOff.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.SIMPLE_SENSOR,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="manufacturer",
        model="model",
    )

    (
        QuirkBuilder(zigpy_dev.manufacturer, zigpy_dev.model)
        .binary_sensor(
            OnOff.AttributeDefs.on_off.name,
            OnOff.cluster_id,
            translation_key="on_off",
            fallback_name="On/off",
            attribute_converter=lambda x: not bool(x),  # invert value with lambda
        )
        .add_to_registry(registry)
    )

    zigpy_device_ = registry.resolve(zigpy_dev)

    assert isinstance(zigpy_device_, CustomZigpyDevice)
    cluster = zigpy_device_.endpoints[1].on_off

    zha_device = await join_zigpy_device(zha_gateway, zigpy_device_)
    entity = get_entity(zha_device, platform=Platform.BINARY_SENSOR)
    assert isinstance(entity, BinarySensor)

    # send updated value, check if the value is inverted
    await send_attributes_report(zha_gateway, cluster, {"on_off": 1})
    assert entity.is_on is False

    await send_attributes_report(zha_gateway, cluster, {"on_off": 0})
    assert entity.is_on is True


async def test_onoff_client_binary_sensor_on_with_timed_off(
    zha_gateway: Gateway,
) -> None:
    """Test binary sensor with client OnOff cluster handles on_with_timed_off.

    This tests motion sensors that use output/client OnOff clusters and send
    on_with_timed_off commands when motion is detected.
    """
    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-motion-sensor.json",
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity = find_entity(zha_device, Platform.BINARY_SENSOR)
    assert entity is not None
    assert isinstance(entity, BinarySensor)

    # Initial state should be off
    assert entity.is_on is False

    # Get the client/output cluster
    cluster = zigpy_device.endpoints[1].out_clusters[OnOff.cluster_id]

    # Simulate motion sensor sending on_with_timed_off command
    # on_off_control=0 means always accept, on_time=1800 (180 seconds in 10ths)
    hdr = make_zcl_header(
        OnOff.ServerCommandDefs.on_with_timed_off.id, global_command=False
    )
    cluster.handle_message(hdr, [0, 1800, 0])
    await zha_gateway.async_block_till_done()

    # Binary sensor should now be on
    assert entity.is_on is True

    # Send another on_with_timed_off while timer is active (covers timer cancel logic)
    hdr = make_zcl_header(
        OnOff.ServerCommandDefs.on_with_timed_off.id, global_command=False
    )
    cluster.handle_message(hdr, [0, 500, 0])  # 50 seconds
    await zha_gateway.async_block_till_done()
    assert entity.is_on is True

    # Advance time past the new timeout (50 seconds)
    await asyncio.sleep(60)
    await zha_gateway.async_block_till_done()

    # Binary sensor should now be off
    assert entity.is_on is False

    # Test toggle command
    hdr = make_zcl_header(OnOff.ServerCommandDefs.toggle.id, global_command=False)
    cluster.handle_message(hdr, [])
    await zha_gateway.async_block_till_done()
    assert entity.is_on is True

    hdr = make_zcl_header(OnOff.ServerCommandDefs.toggle.id, global_command=False)
    cluster.handle_message(hdr, [])
    await zha_gateway.async_block_till_done()
    assert entity.is_on is False

    # Test on/off command
    hdr = make_zcl_header(OnOff.ServerCommandDefs.on.id, global_command=False)
    cluster.handle_message(hdr, [])
    await zha_gateway.async_block_till_done()
    assert entity.is_on is True

    hdr = make_zcl_header(OnOff.ServerCommandDefs.off.id, global_command=False)
    cluster.handle_message(hdr, [])
    await zha_gateway.async_block_till_done()
    assert entity.is_on is False


async def _restart_device(zha_gateway: Gateway, zha_device: Device) -> BinarySensor:
    """Recreate a device from the zigpy cache like a restart, return its sensor."""
    await zha_device.on_remove()
    zha_device = Device.new(zha_device.device, zha_gateway)
    zha_gateway.devices[zha_device.ieee] = zha_device
    await zha_device.async_initialize(from_cache=True)
    await zha_gateway.async_block_till_done()
    return get_entity(zha_device, Platform.BINARY_SENSOR, entity_type=BinarySensor)


@pytest.mark.parametrize(
    ("elapsed", "remaining"),
    [
        (100, 80),
        # The on time has passed while ZHA was not running
        (600, 0),
        # The clock was set back
        (-600, 180),
    ],
)
async def test_onoff_client_binary_sensor_timed_off_after_restart(
    zha_gateway: Gateway, elapsed: int, remaining: int
) -> None:
    """Test that a pending timed off is resumed after a restart."""
    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-motion-sensor.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    zha_events: list[Any] = []
    zha_device.on_event("zha_event", zha_events.append)

    cluster = zigpy_device.endpoints[1].out_clusters[OnOff.cluster_id]
    hdr = make_zcl_header(
        OnOff.ServerCommandDefs.on_with_timed_off.id, global_command=False
    )
    cluster.handle_message(hdr, [0, 1800, 0])
    await zha_gateway.async_block_till_done()

    # The cached on time isn't relayed
    assert [event.data["command"] for event in zha_events] == [
        "attribute_updated",
        "on_with_timed_off",
    ]

    cluster._attr_cache.set_value(
        OnOff.AttributeDefs.on_time,
        1800,
        last_updated=datetime.now(UTC) - timedelta(seconds=elapsed),
    )

    entity = await _restart_device(zha_gateway, zha_device)

    # The first state is already right, a consumer reads it right away
    assert entity.is_on is (remaining > 0)

    if remaining:
        await asyncio.sleep(remaining - 5)
        assert entity.is_on is True

    await asyncio.sleep(10)
    assert entity.is_on is False


@pytest.mark.parametrize(
    "commands",
    [
        (OnOff.ServerCommandDefs.off, OnOff.ServerCommandDefs.on),
        (OnOff.ServerCommandDefs.toggle, OnOff.ServerCommandDefs.toggle),
    ],
)
async def test_onoff_client_binary_sensor_off_cancels_timed_off(
    zha_gateway: Gateway, commands: tuple[ZCLCommandDef, ...]
) -> None:
    """Test that turning off ends a timed off, also for a later restart."""
    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-motion-sensor.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity = get_entity(zha_device, Platform.BINARY_SENSOR, entity_type=BinarySensor)
    cluster = zigpy_device.endpoints[1].out_clusters[OnOff.cluster_id]

    for command, args in (
        (OnOff.ServerCommandDefs.on_with_timed_off, [0, 1800, 0]),
        *((command, []) for command in commands),
    ):
        hdr = make_zcl_header(command.id, global_command=False)
        cluster.handle_message(hdr, args)
        await zha_gateway.async_block_till_done()

    await asyncio.sleep(200)
    assert entity.is_on is True

    entity = await _restart_device(zha_gateway, zha_device)
    await asyncio.sleep(200)
    assert entity.is_on is True


async def test_onoff_client_binary_sensor_stale_on_time_after_restart(
    zha_gateway: Gateway,
) -> None:
    """Test that a leftover on time doesn't turn off a sensor that is on later."""
    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-motion-sensor.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    cluster = zigpy_device.endpoints[1].out_clusters[OnOff.cluster_id]
    cluster.update_attribute(OnOff.AttributeDefs.on_off.id, False)
    cluster.update_attribute(OnOff.AttributeDefs.on_time.id, 1800)

    await _restart_device(zha_gateway, zha_device)
    assert cluster.get(OnOff.AttributeDefs.on_time.name) == 0

    hdr = make_zcl_header(OnOff.ServerCommandDefs.on.id, global_command=False)
    cluster.handle_message(hdr, [])

    zha_device = zha_gateway.devices[zigpy_device.ieee]
    entity = await _restart_device(zha_gateway, zha_device)
    await asyncio.sleep(200)
    assert entity.is_on is True


async def test_onoff_client_timed_off_without_on_time_attribute(
    zha_gateway: Gateway,
) -> None:
    """Test a timed off if a quirk's cluster doesn't define the on time attribute."""

    class OnOffClient(CustomCluster, OnOff):
        """OnOff cluster with its own attribute definitions."""

        class AttributeDefs(BaseAttributeDefs):
            """Attribute definitions."""

            on_off = OnOff.AttributeDefs.on_off

    registry = DeviceRegistry()
    (
        QuirkBuilder("Fake", "Motion")
        .replaces(OnOffClient, cluster_type=ClusterType.Client)
        .add_to_registry(registry)
    )
    zigpy_device = registry.resolve(
        create_mock_zigpy_device(
            zha_gateway,
            {
                1: {
                    SIG_EP_PROFILE: zha.PROFILE_ID,
                    SIG_EP_TYPE: zha.DeviceType.ON_OFF_SENSOR,
                    SIG_EP_INPUT: [],
                    SIG_EP_OUTPUT: [OnOff.cluster_id],
                }
            },
            manufacturer="Fake",
            model="Motion",
        )
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity = get_entity(zha_device, Platform.BINARY_SENSOR, entity_type=BinarySensor)
    cluster = zigpy_device.endpoints[1].out_clusters[OnOff.cluster_id]
    assert isinstance(cluster, OnOffClient)

    hdr = make_zcl_header(
        OnOff.ServerCommandDefs.on_with_timed_off.id, global_command=False
    )
    cluster.handle_message(hdr, [0, 1800, 0])
    await asyncio.sleep(175)
    assert entity.is_on is True

    await asyncio.sleep(10)
    assert entity.is_on is False


async def test_parkside_frost_lock_binary_sensor(zha_gateway: Gateway) -> None:
    """Test the Parkside water valve frost lock binary sensor follows the device.

    Datapoint 108 is True while the frost guard is active, i.e. irrigation is
    locked. The sensor uses the LOCK device class, where on means unlocked.
    """
    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_INPUT: [
                    general.Basic.cluster_id,
                    general.OnOff.cluster_id,
                    ParksideTuyaValveManufCluster.cluster_id,
                ],
                SIG_EP_OUTPUT: [general.Time.cluster_id, general.Ota.cluster_id],
            }
        },
        manufacturer="_TZE200_htnnfasr",
        model="TS0601",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    cluster = zigpy_device.endpoints[1].tuya_manufacturer
    assert isinstance(cluster, ParksideTuyaValveManufCluster)

    entity = get_entity(
        zha_device, platform=Platform.BINARY_SENSOR, exact_entity_type=FrostLock
    )
    assert entity.device_class == BinarySensorDeviceClass.LOCK

    def send_dp108(active: bool) -> None:
        # status, tsn, then datapoint 108: type bool (0x01), length 1, value
        payload = b"\x00\x01" + bytes([108, 0x01, 0x00, 0x01, int(active)])
        command, _ = TuyaCommand.deserialize(payload)
        cluster.handle_get_data(command)

    # Frost guard active: irrigation is locked, so the LOCK sensor must be off
    send_dp108(True)
    await zha_gateway.async_block_till_done()
    assert cluster.get("frost_lock") == 1  # the report reached the attribute
    assert entity.is_on is False

    # Frost guard cleared: unlocked, so on
    send_dp108(False)
    await zha_gateway.async_block_till_done()
    assert entity.is_on is True


@pytest.mark.parametrize(
    "write_error",
    [
        TimeoutError(),
        zigpy.exceptions.DeliveryError("Failed to deliver packet"),
    ],
)
async def test_ias_zone_enroll_response_sent_when_cie_addr_write_fails(
    zha_gateway: Gateway,
    write_error: Exception,
) -> None:
    """Test the pro-active enroll response is sent even if writing cie_addr fails."""
    zigpy_device = create_mock_zigpy_device(zha_gateway, DEVICE_IAS)
    cluster = zigpy_device.endpoints[1].ias_zone
    cluster.write_attributes = AsyncMock(side_effect=write_error)
    cluster.enroll_response = AsyncMock()

    await join_zigpy_device(zha_gateway, zigpy_device)
    await zha_gateway.async_block_till_done(wait_background_tasks=True)

    cluster.write_attributes.assert_awaited_once_with(
        {"cie_addr": zha_gateway.application_controller.state.node_info.ieee},
        manufacturer=UNDEFINED,
    )
    assert cluster.enroll_response.mock_calls == [
        call(enroll_response_code=security.IasZone.EnrollResponse.Success, zone_id=0)
    ]
