"""Test ZHA device switch."""

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import dataclasses
import logging
import time
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock, call, patch

import pytest
from zhaquirks.builder import QuirkBuilder
from zhaquirks.builder.metadata import (
    DeviceAlertLevel,
    DeviceAlertMetadata,
    ExposesFeatureMetadata,
)
from zigpy.exceptions import ZigbeeException
import zigpy.profiles.zha
import zigpy.types
from zigpy.typing import UNDEFINED
from zigpy.zcl import ClusterType
from zigpy.zcl.clusters import general, lightlink, security
from zigpy.zcl.clusters.general import Ota, PowerConfiguration
from zigpy.zcl.clusters.lighting import Color
from zigpy.zcl.clusters.measurement import CarbonDioxideConcentration
from zigpy.zcl.foundation import (
    GENERAL_COMMANDS,
    Attribute,
    DataTypeId,
    GeneralCommand,
    Status,
    TypeValue,
    WriteAttributesResponse,
)
from zigpy.zcl.helpers import ReportingConfig
import zigpy.zdo.types as zdo_t

from tests.common import (
    SIG_EP_INPUT,
    SIG_EP_OUTPUT,
    SIG_EP_PROFILE,
    SIG_EP_TYPE,
    create_mock_zigpy_device,
    get_entity,
    join_zigpy_device,
    zigpy_device_from_json,
)
from zha.application import EntityType, Platform
from zha.application.const import (
    CLUSTER_COMMAND_SERVER,
    CLUSTER_COMMANDS_CLIENT,
    CLUSTER_COMMANDS_SERVER,
    CLUSTER_TYPE_IN,
    CLUSTER_TYPE_OUT,
    UNKNOWN,
)
from zha.application.gateway import Gateway
from zha.application.platforms import EntityCategory, PlatformEntity
from zha.application.platforms.binary_sensor import IASZone
from zha.application.platforms.light import HueLight, Light
from zha.application.platforms.number import (
    OnLevelConfigurationEntity,
    StartUpCurrentLevelConfigurationEntity,
)
from zha.application.platforms.sensor import Battery, LQISensor, RSSISensor
from zha.application.platforms.sensor.device_class import (
    SensorDeviceClass,
    SensorStateClass,
)
from zha.application.platforms.switch import Switch
from zha.const import STATE_CHANGED
from zha.exceptions import ZHAException
from zha.quirks import DeviceMatch, DeviceRegistry, ModelInfo
from zha.zigbee.cluster_config import initialize_cluster_configs
from zha.zigbee.device import (
    ClusterBinding,
    Device,
    DeviceEntityAddedEvent,
    DeviceEntityRemovedEvent,
    DeviceFirmwareInfoUpdatedEvent,
    DeviceStatus,
    ZHAEvent,
    get_device_automation_triggers,
)
from zha.zigbee.group import Group


def zigpy_device(zha_gateway: Gateway, with_basic_cluster: bool = True, **kwargs):
    """Return a ZigbeeDevice with a switch cluster."""
    in_clusters = [general.OnOff.cluster_id]
    if with_basic_cluster:
        in_clusters.append(general.Basic.cluster_id)

    endpoints = {
        3: {
            SIG_EP_INPUT: in_clusters,
            SIG_EP_OUTPUT: [],
            SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
            SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
        }
    }
    return create_mock_zigpy_device(zha_gateway, endpoints, **kwargs)


def zigpy_device_mains(zha_gateway: Gateway, with_basic_cluster: bool = True):
    """Return a ZigbeeDevice with a switch cluster."""
    in_clusters = [general.OnOff.cluster_id]
    if with_basic_cluster:
        in_clusters.append(general.Basic.cluster_id)

    endpoints = {
        3: {
            SIG_EP_INPUT: in_clusters,
            SIG_EP_OUTPUT: [],
            SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
            SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
        }
    }
    return create_mock_zigpy_device(
        zha_gateway,
        endpoints,
        node_descriptor=zdo_t.NodeDescriptor(
            logical_type=zdo_t.LogicalType.EndDevice,
            complex_descriptor_available=0,
            user_descriptor_available=0,
            reserved=0,
            aps_flags=0,
            frequency_band=zdo_t.NodeDescriptor.FrequencyBand.Freq2400MHz,
            mac_capability_flags=(
                zdo_t.NodeDescriptor.MACCapabilityFlags.MainsPowered
                | zdo_t.NodeDescriptor.MACCapabilityFlags.AllocateAddress
            ),
            manufacturer_code=4447,
            maximum_buffer_size=127,
            maximum_incoming_transfer_size=100,
            server_mask=11264,
            maximum_outgoing_transfer_size=100,
            descriptor_capability_field=zdo_t.NodeDescriptor.DescriptorCapability.NONE,
        ),
    )


async def _send_time_changed(zha_gateway: Gateway, seconds: int):
    """Send a time changed event."""
    await asyncio.sleep(seconds)
    await zha_gateway.async_block_till_done(wait_background_tasks=True)


@pytest.fixture(autouse=True)
def fixed_checkin_interval() -> Iterator[None]:
    """Make the time between two availability checks exactly 30 seconds."""
    with patch("zha.zigbee.device._CHECKIN_INTERVAL", (30, 30)):
        yield


# Just past the next availability check
_CHECKIN_WAIT = 31


async def test_check_available_success(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Check device availability success on 2nd try."""
    device_with_basic_cluster = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, device_with_basic_cluster)
    basic_cluster = device_with_basic_cluster.endpoints[3].basic

    assert not zha_device.is_coordinator
    assert not zha_device.is_active_coordinator

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()

    basic_cluster.read_attributes.reset_mock()
    device_with_basic_cluster.last_seen = None
    assert zha_device.available is True
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert zha_device.available is False
    assert basic_cluster.read_attributes.await_count == 0

    pings = 0

    def _answer_second_ping(*args, **kwargs):  # pylint: disable=unused-argument
        nonlocal pings
        pings += 1
        if pings == 2:
            # The answer is a message from the device
            device_with_basic_cluster.last_seen = time.time()
            zha_gateway.handle_message(
                device_with_basic_cluster, 0x0104, general.Basic.cluster_id, 3, 1, b""
            )

    basic_cluster.read_attributes.side_effect = _answer_second_ping

    for entity in zha_device.platform_entities.values():
        entity.emit = mock.MagicMock(wraps=entity.emit)

    # An old message: the device is pinged, without an answer
    device_with_basic_cluster.last_seen = (
        time.time() - zha_device.consider_unavailable_time - 100
    )
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 1
    assert basic_cluster.read_attributes.await_args[0][0] == ["manufacturer"]
    assert zha_device.available is False

    for entity in zha_device.platform_entities.values():
        entity.emit.assert_not_called()
        assert not entity.available
        entity.emit.reset_mock()

    # The second ping is answered, which makes the device available
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert basic_cluster.read_attributes.await_args[0][0] == ["manufacturer"]
    assert zha_device.available is True
    assert zha_device.on_network is True

    for entity in zha_device.platform_entities.values():
        entity.emit.assert_called()
        assert entity.available
        entity.emit.reset_mock()

    # Its message is recent, so it isn't pinged again
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is True

    assert "Device is not on the network, marking unavailable" not in caplog.text
    zha_device.on_network = False

    assert zha_device.available is False
    assert zha_device.on_network is False

    assert "Device is not on the network, marking unavailable" in caplog.text

    for entity in zha_device.platform_entities.values():
        entity.emit.assert_called()
        assert not entity.available
        entity.emit.reset_mock()


@pytest.mark.parametrize("seen_while_off_network", [False, True])
async def test_on_network_emits_entity_availability(
    zha_gateway: Gateway, seen_while_off_network: bool
) -> None:
    """Test entities emit their availability when the device leaves and returns."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()

    entities = list(zha_device.platform_entities.values())
    assert entities
    diffs: dict[str, list[dict]] = {entity.unique_id: [] for entity in entities}
    for entity in entities:
        entity.on_event(
            STATE_CHANGED,
            lambda event, uid=entity.unique_id: diffs[uid].append(event.state_diff),
        )

    zha_device.on_network = False
    await zha_gateway.async_block_till_done()
    assert zha_device.available is False
    for entity in entities:
        assert any(diff.get("available") is False for diff in diffs[entity.unique_id])
        diffs[entity.unique_id].clear()

    if seen_while_off_network:
        # the availability checker saw recent traffic, but the device is still
        # not on the network, so it stays unavailable
        zha_device.update_available(True)
        await zha_gateway.async_block_till_done()
        assert zha_device.available is False
        for entity in entities:
            assert all("available" not in diff for diff in diffs[entity.unique_id])

    zha_device.on_network = True
    await zha_gateway.async_block_till_done()
    assert zha_device.available is True
    for entity in entities:
        assert entity.state.available is True
        assert any(diff.get("available") is True for diff in diffs[entity.unique_id])


async def test_check_available_does_not_reinitialize_device_off_network(
    zha_gateway: Gateway,
) -> None:
    """Test a device that left the network isn't re-initialized by every check."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    on_off_cluster = zigpy_dev.endpoints[3].on_off

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()

    # The device leaves the network right after it was last seen
    zigpy_dev.last_seen = time.time()
    zha_gateway.device_left(zigpy_dev)
    await zha_gateway.async_block_till_done()
    assert zha_device.available is False

    on_off_cluster.read_attributes.reset_mock()

    with patch.object(
        zha_device, "async_initialize", wraps=zha_device.async_initialize
    ) as async_initialize:
        # Its last message is still recent for the next availability checks
        for _ in range(3):
            await zha_device._check_available()
            await zha_gateway.async_block_till_done()

        # It stays unavailable, and is not re-initialized while it is gone
        assert zha_device.available is False
        assert on_off_cluster.read_attributes.await_count == 0
        assert async_initialize.await_count == 0

        # Once it is back on the network, it is re-initialized once
        zha_gateway.handle_message(zigpy_dev, 0x0104, 0x0006, 3, 1, b"")
        await zha_gateway.async_block_till_done()

        assert zha_device.available is True
        assert async_initialize.await_count == 1


async def test_check_available_unsuccessful(
    zha_gateway: Gateway,
) -> None:
    """Check device availability all tries fail."""

    device_with_basic_cluster = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, device_with_basic_cluster)
    basic_cluster = device_with_basic_cluster.endpoints[3].basic

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()

    assert zha_device.available is True
    assert basic_cluster.read_attributes.await_count == 0

    for entity in zha_device.platform_entities.values():
        entity.emit = mock.MagicMock(wraps=entity.emit)

    # the last message ages out: ping the device, but it is still available
    device_with_basic_cluster.last_seen = (
        time.time() - zha_device.consider_unavailable_time - 2
    )
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)

    assert basic_cluster.read_attributes.await_count == 1
    assert basic_cluster.read_attributes.await_args[0][0] == ["manufacturer"]
    assert zha_device.available is True

    for entity in zha_device.platform_entities.values():
        entity.emit.assert_not_called()
        assert entity.available
        entity.emit.reset_mock()

    # still no traffic, but zha_device is still available
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)

    assert basic_cluster.read_attributes.await_count == 2
    assert basic_cluster.read_attributes.await_args[0][0] == ["manufacturer"]
    assert zha_device.available is True

    for entity in zha_device.platform_entities.values():
        entity.emit.assert_not_called()
        assert entity.available
        entity.emit.reset_mock()

    # not even trying to update, device is unavailable
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)

    assert basic_cluster.read_attributes.await_count == 2
    assert basic_cluster.read_attributes.await_args[0][0] == ["manufacturer"]
    assert zha_device.available is False

    for entity in zha_device.platform_entities.values():
        entity.emit.assert_called()
        assert not entity.available
        entity.emit.reset_mock()

    # and it's not pinged again until it sends something
    await _send_time_changed(zha_gateway, 10 * _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2

    device_with_basic_cluster.last_seen = time.time()
    zha_gateway.handle_message(
        device_with_basic_cluster, 0x0104, general.OnOff.cluster_id, 3, 1, b""
    )
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert zha_device.available is True


async def test_check_available_no_basic_cluster(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Check device availability for a device without basic cluster."""
    device_without_basic = zigpy_device(zha_gateway, with_basic_cluster=False)
    caplog.set_level(logging.DEBUG, logger="homeassistant.components.zha")

    zha_device = await join_zigpy_device(zha_gateway, device_without_basic)

    assert zha_device.available is True

    assert "does not have a mandatory basic cluster" not in caplog.text
    device_without_basic.last_seen = (
        time.time() - zha_device.consider_unavailable_time - 2
    )
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)

    assert zha_device.available is False
    assert "does not have a mandatory basic cluster" in caplog.text


async def test_check_available_skips_stale_coordinator(
    zha_gateway: Gateway,
) -> None:
    """Check that a former coordinator is not marked unavailable."""
    old_coord_dev = zigpy_device(
        zha_gateway,
        with_basic_cluster=False,
        ieee="aa:bb:cc:dd:ee:ff:00:12",
        nwk=0x0000,
    )
    old_coord_dev.node_desc = old_coord_dev.node_desc.replace(
        logical_type=zdo_t.LogicalType.Coordinator
    )
    zha_device = await join_zigpy_device(zha_gateway, old_coord_dev)

    assert not zha_device.is_active_coordinator
    assert zha_device.available is True

    old_coord_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)

    assert zha_device.available is True


async def test_check_available_timer_follows_messages(
    zha_gateway: Gateway,
) -> None:
    """Test every message pushes the availability check out."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    basic_cluster = zigpy_dev.endpoints[3].basic

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()
    basic_cluster.read_attributes.reset_mock()

    # The test's event loop time runs ahead of the wall clock
    loop = asyncio.get_running_loop()
    offset = time.time() - loop.time()

    def now() -> float:
        return loop.time() + offset

    with patch("zha.zigbee.device.time.time", now):
        # The last message ages out in 100 seconds
        zigpy_dev.last_seen = now() - zha_device.consider_unavailable_time + 100
        await _send_time_changed(zha_gateway, 50)
        assert basic_cluster.read_attributes.await_count == 0

        # A new message 50 seconds before that pushes the check out
        zigpy_dev.last_seen = now()
        await _send_time_changed(zha_gateway, 100)
        assert basic_cluster.read_attributes.await_count == 0
        assert zha_device.available is True

        # Until that message ages out: 10 seconds after that, the first ping is sent
        await _send_time_changed(
            zha_gateway, zha_device.consider_unavailable_time - 100 - 10
        )
        assert basic_cluster.read_attributes.await_count == 0
        await _send_time_changed(zha_gateway, 20)
        assert basic_cluster.read_attributes.await_count == 1
        assert zha_device.available is True


async def test_check_available_last_seen_ahead_of_clock(
    zha_gateway: Gateway,
) -> None:
    """Test a last_seen ahead of the wall clock delays the check by one window at most."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    basic_cluster = zigpy_dev.endpoints[3].basic
    window = zha_device.consider_unavailable_time

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()
    basic_cluster.read_attributes.reset_mock()

    # The test's event loop time runs ahead of the wall clock
    loop = asyncio.get_running_loop()
    offset = time.time() - loop.time()
    skew = -86400.0

    def now() -> float:
        return loop.time() + offset + skew

    with patch("zha.zigbee.device.time.time", now):
        # The host's clock is a day behind, so the last message is a day in the future
        zigpy_dev.last_seen = now() - skew

        # That message sets the deadline one window out, not a day and a window:
        # when it comes, the device isn't due yet, so it waits another window
        await _send_time_changed(zha_gateway, window + 1)
        assert basic_cluster.read_attributes.await_count == 0

        # The clock syncs and the device stays silent: the check that comes next
        # finds it due and pings it
        skew = 0.0
        await _send_time_changed(zha_gateway, window - 10)
        assert basic_cluster.read_attributes.await_count == 0
        await _send_time_changed(zha_gateway, 20)
        assert basic_cluster.read_attributes.await_count == 1
        assert zha_device.available is True


async def test_check_available_last_seen_ahead_of_clock_no_window(
    zha_gateway: Gateway,
) -> None:
    """Test a zero window with a last_seen ahead of the clock doesn't spin."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    zha_gateway.global_updater.stop()
    zha_device.consider_unavailable_time = 0

    check_available = zha_device._check_available
    calls = 0

    async def counting_check_available() -> None:
        nonlocal calls
        calls += 1
        if calls > 100:
            # Spinning: stop it so the test fails instead of hanging
            zha_device.stop_availability_check()
            return
        await check_available()

    with patch.object(zha_device, "_check_available", counting_check_available):
        # The last message is a day ahead of the clock
        zigpy_dev.last_seen = time.time() + 86400
        await _send_time_changed(zha_gateway, 100)

    # One check per check-in interval, not one per event loop iteration
    assert 0 < calls <= 5


async def test_check_available_waits_for_startup_polling(
    zha_gateway: Gateway,
) -> None:
    """Test devices are only pinged or marked unavailable once polling is allowed."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    basic_cluster = zigpy_dev.endpoints[3].basic

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()
    basic_cluster.read_attributes.reset_mock()

    zha_gateway.config.allow_polling = False
    zigpy_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await _send_time_changed(zha_gateway, 10 * _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 0
    assert zha_device.available is True

    zha_gateway.config.allow_polling = True
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 1
    await _send_time_changed(zha_gateway, 2 * _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is False


async def test_check_available_stops_on_removal(
    zha_gateway: Gateway,
) -> None:
    """Test a removed device is no longer checked."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    basic_cluster = zigpy_dev.endpoints[3].basic

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()
    basic_cluster.read_attributes.reset_mock()

    # The check is due in 100 seconds
    zigpy_dev.last_seen = time.time() - zha_device.consider_unavailable_time + 100

    zha_gateway.device_removed(zigpy_dev)
    await zha_gateway.async_block_till_done()

    # Neither the scheduled check nor a later message runs a check
    await _send_time_changed(zha_gateway, 200)
    zigpy_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await _send_time_changed(zha_gateway, 10 * _CHECKIN_WAIT)

    assert basic_cluster.read_attributes.await_count == 0
    assert zha_device.available is True


async def test_check_available_recent_last_seen_makes_available(
    zha_gateway: Gateway,
) -> None:
    """Test a recent `last_seen` without a message makes the device available."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()

    zigpy_dev.last_seen = None
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert zha_device.available is False

    # e.g. a rejoin that keeps the network address: zigpy only updates `last_seen`
    with patch.object(
        zha_device, "async_initialize", wraps=zha_device.async_initialize
    ) as async_initialize:
        zigpy_dev.last_seen = time.time()
        await zha_gateway.async_block_till_done()

        assert zha_device.available is True
        assert async_initialize.await_count == 1

    # Also a device whose initialization never finished
    zigpy_dev.last_seen = None
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert zha_device.available is False
    zha_device.status = DeviceStatus.CREATED
    zigpy_dev.last_seen = time.time()
    await zha_gateway.async_block_till_done()
    assert zha_device.available is True

    # A device that left the network stays unavailable
    zha_gateway.device_left(zigpy_dev)
    await zha_gateway.async_block_till_done()
    zigpy_dev.last_seen = time.time()
    await zha_gateway.async_block_till_done()
    assert zha_device.available is False


async def test_check_available_rechecks_device_available_again(
    zha_gateway: Gateway,
) -> None:
    """Test a device marked available without a new `last_seen` is checked again."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    basic_cluster = zigpy_dev.endpoints[3].basic

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()
    basic_cluster.read_attributes.reset_mock()

    zigpy_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await _send_time_changed(zha_gateway, 3 * _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is False

    # Marked available without `last_seen` changing (zigpy only updates it for an
    # initialized zigpy device)
    zha_device.update_available(True)
    await zha_gateway.async_block_till_done()
    assert zha_device.available is True

    # The pings are exhausted: the next check marks it unavailable again
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is False


async def test_check_available_waits_for_pending_ping(
    zha_gateway: Gateway,
) -> None:
    """Test a check that comes due while a ping is pending sends no other ping."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    basic_cluster = zigpy_dev.endpoints[3].basic

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()
    basic_cluster.read_attributes.reset_mock()

    ping_returns = asyncio.Event()

    async def _slow_ping(*args, **kwargs):  # pylint: disable=unused-argument
        await ping_returns.wait()
        return {}, {}

    basic_cluster.read_attributes.side_effect = _slow_ping

    # The first ping is sent and doesn't return. `_send_time_changed` would wait
    # for it, so let the time pass without waiting for the tasks
    zigpy_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await asyncio.sleep(_CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 1

    # The checks that come due meanwhile send no other ping
    await asyncio.sleep(3 * _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 1
    assert zha_device.available is True

    # Once it returns without an answer, the next check sends the second ping
    ping_returns.set()
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is True

    # and the one after it marks the device unavailable
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is False


async def test_check_available_waits_for_a_ping_slot(
    zha_gateway: Gateway,
) -> None:
    """Test a check waiting for a free ping slot re-checks the device first."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    basic_cluster = zigpy_dev.endpoints[3].basic

    # we want to test the device availability handling alone
    zha_gateway.global_updater.stop()
    basic_cluster.read_attributes.reset_mock()

    # All ping slots are taken when the check comes due, and the device sends a
    # message while the check waits for one
    slots = asyncio.Semaphore(0)
    zha_gateway.availability_check_semaphore = slots
    zigpy_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await asyncio.sleep(_CHECKIN_WAIT)
    zigpy_dev.last_seen = time.time()
    slots.release()
    await _send_time_changed(zha_gateway, 1)

    # So the check sends no ping and counts no missed check-in
    assert basic_cluster.read_attributes.await_count == 0
    assert zha_device._checkins_missed_count == 0
    assert zha_device.available is True

    # A check that waits 45 seconds for a slot sends its ping once it has one
    slots = asyncio.Semaphore(0)
    zha_gateway.availability_check_semaphore = slots
    zigpy_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await asyncio.sleep(_CHECKIN_WAIT + 45)
    assert basic_cluster.read_attributes.await_count == 0
    slots.release()
    await _send_time_changed(zha_gateway, 1)
    assert basic_cluster.read_attributes.await_count == 1

    # and the next check comes the interval after that ping, not earlier
    await _send_time_changed(zha_gateway, 20)
    assert basic_cluster.read_attributes.await_count == 1
    await _send_time_changed(zha_gateway, _CHECKIN_WAIT - 20)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is True


async def test_check_available_armed_without_initialization(
    zha_gateway: Gateway,
) -> None:
    """Test a device is checked when its initialization never runs."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    consider_unavailable_time = (
        zha_gateway.config.config.device_options.consider_unavailable_mains
    )
    zigpy_dev.last_seen = time.time() - consider_unavailable_time - 2
    zha_gateway.application_controller.devices[zigpy_dev.ieee] = zigpy_dev

    # e.g. a join whose configuration failed: the device is never initialized
    zha_device = zha_gateway.get_or_create_device(zigpy_dev)
    zha_device.available = True

    await _send_time_changed(zha_gateway, 3 * _CHECKIN_WAIT)
    assert zigpy_dev.endpoints[3].basic.read_attributes.await_count == 2
    assert zha_device.available is False


async def test_check_available_device_created_outside_event_loop(
    zha_gateway: Gateway,
) -> None:
    """Test a device created without a running event loop is checked once initialized."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    consider_unavailable_time = (
        zha_gateway.config.config.device_options.consider_unavailable_mains
    )
    zigpy_dev.last_seen = time.time() - consider_unavailable_time - 2
    basic_cluster = zigpy_dev.endpoints[3].basic

    # A worker thread has no running event loop to schedule the check on
    with ThreadPoolExecutor(max_workers=1) as executor:
        zha_device = executor.submit(Device.new, zigpy_dev, zha_gateway).result()

    zha_device.available = True
    await _send_time_changed(zha_gateway, 3 * _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 0
    assert zha_device.available is True

    # The initialization schedules it: two pings, then the device is unavailable
    await zha_device.async_initialize(from_cache=True)
    basic_cluster.read_attributes.reset_mock()
    await _send_time_changed(zha_gateway, 3 * _CHECKIN_WAIT)
    assert basic_cluster.read_attributes.await_count == 2
    assert zha_device.available is False


async def test_check_available_not_rearmed_after_shutdown(
    zha_gateway: Gateway,
) -> None:
    """Test a device initialized after the gateway shut down is not checked."""
    zigpy_dev = zigpy_device_mains(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    await zha_gateway.shutdown()
    await zha_device.async_initialize(from_cache=True)
    assert zha_device._availability_timeout._timer is None

    # Not even a timeout that is already due, or a rebuilt device
    zha_device._availability_check_due()
    assert zha_device._availability_check_task is None
    await zha_device.async_rebuild_from_zigpy_device(zigpy_dev)
    assert zha_device._availability_timeout._timer is None


async def test_check_available_skips_active_coordinator(
    zha_gateway: Gateway,
) -> None:
    """Check that the active coordinator is never marked unavailable."""
    coord_dev = zigpy_device(
        zha_gateway,
        with_basic_cluster=False,
        ieee="aa:bb:cc:dd:ee:ff:00:11",
        nwk=0x0000,
    )
    coord_dev.node_desc = coord_dev.node_desc.replace(
        logical_type=zdo_t.LogicalType.Coordinator
    )
    zha_device = await join_zigpy_device(zha_gateway, coord_dev)
    zha_gateway.application_controller.state.node_info.ieee = coord_dev.ieee

    assert zha_device.is_active_coordinator
    assert zha_device.available is True

    coord_dev.last_seen = time.time() - zha_device.consider_unavailable_time - 2
    await zha_device._check_available()

    # `available` is always True for the active coordinator, so check the raw flag
    assert zha_device._available is True
    assert zha_device.available is True


async def test_discover_entities_skips_zdo_endpoint(
    zha_gateway: Gateway,
) -> None:
    """Check that endpoint 0 is never passed to endpoint entity discovery."""
    zha_device = await join_zigpy_device(
        zha_gateway, zigpy_device(zha_gateway, with_basic_cluster=True)
    )
    # `Device.endpoints` only holds non-ZDO endpoints, so ep 0 is injected
    zha_device._endpoints[0] = mock.MagicMock()

    with patch(
        "zha.zigbee.device.discovery.discover_entities_for_endpoint",
        return_value=iter(()),
    ) as discover:
        list(zha_device.discover_entities())

    discovered = {c.args[0] for c in discover.mock_calls}
    assert zha_device._endpoints[0] not in discovered
    assert discovered == {ep for i, ep in zha_device._endpoints.items() if i != 0}


async def test_device_is_active_coordinator(
    zha_gateway: Gateway,
) -> None:
    """Test that the current coordinator is uniquely detected."""

    current_coord_dev = zigpy_device(
        zha_gateway, ieee="aa:bb:cc:dd:ee:ff:00:11", nwk=0x0000
    )
    current_coord_dev.node_desc = current_coord_dev.node_desc.replace(
        logical_type=zdo_t.LogicalType.Coordinator
    )

    old_coord_dev = zigpy_device(
        zha_gateway, ieee="aa:bb:cc:dd:ee:ff:00:12", nwk=0x0000
    )
    old_coord_dev.node_desc = old_coord_dev.node_desc.replace(
        logical_type=zdo_t.LogicalType.Coordinator
    )

    # The two coordinators have different IEEE addresses
    assert current_coord_dev.ieee != old_coord_dev.ieee

    current_coordinator = await join_zigpy_device(zha_gateway, current_coord_dev)
    stale_coordinator = await join_zigpy_device(zha_gateway, old_coord_dev)

    # Ensure the current ApplicationController's IEEE matches our coordinator's
    current_coordinator.gateway.application_controller.state.node_info.ieee = (
        current_coord_dev.ieee
    )

    assert current_coordinator.is_active_coordinator
    assert not stale_coordinator.is_active_coordinator


@pytest.mark.parametrize(
    # node_info is populated with manf and model strings
    ("manf", "model", "expected_manf", "expected_model", "expected_name"),
    [
        ("RealManf", "RealModel", "RealManf", "RealModel", "RealManf RealModel"),
        (
            "RealManf",
            None,
            "RealManf",
            "Generic Zigbee Coordinator (EZSP)",
            "RealManf Generic Zigbee Coordinator (EZSP)",
        ),
        (None, "RealModel", "", "RealModel", " RealModel"),
        (
            None,
            None,
            "",
            "Generic Zigbee Coordinator (EZSP)",
            " Generic Zigbee Coordinator (EZSP)",
        ),
        (
            "Nabu Casa",
            "Home Assistant Connect ZBT-2",
            "Nabu Casa",
            "Home Assistant Connect ZBT-2",
            "Home Assistant Connect ZBT-2",
        ),
    ],
)
async def test_coordinator_info_names(
    zha_gateway: Gateway,
    manf,
    model,
    expected_manf,
    expected_model,
    expected_name,
) -> None:
    """Test that the current coordinator device is named correctly."""

    current_coord_dev = zigpy_device(
        zha_gateway, ieee="aa:bb:cc:dd:ee:ff:00:11", nwk=0x0000
    )
    current_coord_dev.node_desc = current_coord_dev.node_desc.replace(
        logical_type=zdo_t.LogicalType.Coordinator
    )

    app = current_coord_dev.application
    app.state.node_info.ieee = current_coord_dev.ieee
    app.state.node_info.manufacturer = manf
    app.state.node_info.model = model

    current_coordinator = await join_zigpy_device(zha_gateway, current_coord_dev)
    assert current_coordinator.is_active_coordinator

    assert current_coordinator.manufacturer == expected_manf
    assert current_coordinator.model == expected_model
    assert current_coordinator.name == expected_name


async def test_async_get_clusters(
    zha_gateway: Gateway,
) -> None:
    """Test async_get_clusters method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.async_get_clusters() == {
        3: {
            CLUSTER_TYPE_IN: {
                general.Basic.cluster_id: zigpy_dev.endpoints[3].in_clusters[
                    general.Basic.cluster_id
                ],
                general.OnOff.cluster_id: zigpy_dev.endpoints[3].in_clusters[
                    general.OnOff.cluster_id
                ],
            },
            CLUSTER_TYPE_OUT: {},
        }
    }


async def test_async_get_groupable_endpoints(
    zha_gateway: Gateway,
) -> None:
    """Test async_get_groupable_endpoints method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev.endpoints[3].add_input_cluster(general.Groups.cluster_id)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.async_get_groupable_endpoints() == [3]


async def test_async_get_std_clusters(
    zha_gateway: Gateway,
) -> None:
    """Test async_get_std_clusters method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev.endpoints[3].profile_id = zigpy.profiles.zha.PROFILE_ID
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.async_get_std_clusters() == {
        3: {
            CLUSTER_TYPE_IN: {
                general.Basic.cluster_id: zigpy_dev.endpoints[3].in_clusters[
                    general.Basic.cluster_id
                ],
                general.OnOff.cluster_id: zigpy_dev.endpoints[3].in_clusters[
                    general.OnOff.cluster_id
                ],
            },
            CLUSTER_TYPE_OUT: {},
        }
    }


async def test_async_get_cluster(
    zha_gateway: Gateway,
) -> None:
    """Test async_get_cluster method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.async_get_cluster(3, general.OnOff.cluster_id) == (
        zigpy_dev.endpoints[3].on_off
    )


async def test_async_get_cluster_attributes(
    zha_gateway: Gateway,
) -> None:
    """Test async_get_cluster_attributes method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert (
        zha_device.async_get_cluster_attributes(3, general.OnOff.cluster_id)
        == zigpy_dev.endpoints[3].on_off.attributes
    )

    with pytest.raises(KeyError):
        assert (
            zha_device.async_get_cluster_attributes(3, general.BinaryValue.cluster_id)
            is None
        )


async def test_async_get_cluster_commands(
    zha_gateway: Gateway,
) -> None:
    """Test async_get_cluster_commands method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.async_get_cluster_commands(3, general.OnOff.cluster_id) == {
        CLUSTER_COMMANDS_CLIENT: zigpy_dev.endpoints[3].on_off.client_commands,
        CLUSTER_COMMANDS_SERVER: zigpy_dev.endpoints[3].on_off.server_commands,
    }


async def test_write_zigbee_attribute(
    zha_gateway: Gateway,
) -> None:
    """Test write_zigbee_attribute method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    with pytest.raises(
        ValueError,
        match="Cluster 8 not found on endpoint 3 while writing attribute 0 with value 20",
    ):
        await zha_device.write_zigbee_attribute(
            3,
            general.LevelControl.cluster_id,
            general.LevelControl.AttributeDefs.current_level.id,
            20,
        )

    cluster = zigpy_dev.endpoints[3].on_off
    cluster.write_attributes.reset_mock()

    response: WriteAttributesResponse = await zha_device.write_zigbee_attribute(
        3,
        general.OnOff.cluster_id,
        general.OnOff.AttributeDefs.start_up_on_off.id,
        general.OnOff.StartUpOnOff.PreviousValue,
    )

    assert response is not None
    assert len(response) == 1
    status_record = response[0][0]
    assert status_record.status == Status.SUCCESS

    assert cluster.write_attributes.await_count == 1
    assert cluster.write_attributes.await_args == call(
        {
            general.OnOff.AttributeDefs.start_up_on_off.id: general.OnOff.StartUpOnOff.PreviousValue
        },
        manufacturer=UNDEFINED,
    )

    cluster.write_attributes.reset_mock()
    cluster.write_attributes.side_effect = ZigbeeException
    m1 = "Failed to set attribute: value: <StartUpOnOff.PreviousValue: 255> "
    m2 = "attribute: 16387 cluster_id: 6 endpoint_id: 3"
    with pytest.raises(
        ZHAException,
        match=f"{m1}{m2}",
    ):
        await zha_device.write_zigbee_attribute(
            3,
            general.OnOff.cluster_id,
            general.OnOff.AttributeDefs.start_up_on_off.id,
            general.OnOff.StartUpOnOff.PreviousValue,
        )

    cluster = zigpy_dev.endpoints[3].on_off
    cluster.write_attributes.reset_mock()


@pytest.mark.parametrize(
    ("manufacturer", "zcl_type"),
    [
        # `sensitivity`
        (0x100B, DataTypeId.uint8),
        # `physical_contact_o_to_u_delay`
        (None, DataTypeId.uint16),
    ],
)
async def test_write_zigbee_attribute_shared_id(
    zha_gateway: Gateway,
    manufacturer: int | None,
    zcl_type: DataTypeId,
) -> None:
    """Test writing to an attribute ID with a standard and a manufacturer definition."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-sml001-0x42006bb7.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    cluster = zigpy_dev.endpoints[2].occupancy
    cluster._write_attributes.reset_mock()

    await zha_device.write_zigbee_attribute(
        2, cluster.cluster_id, 0x0030, 2, manufacturer=manufacturer
    )

    assert cluster._write_attributes.mock_calls == [
        call(
            [Attribute(0x0030, TypeValue(type=zcl_type, value=2))],
            manufacturer=manufacturer,
        )
    ]

    # Without a manufacturer code, the ID alone is ambiguous
    cluster._write_attributes.reset_mock()
    with pytest.raises(KeyError, match="Multiple definitions exist"):
        await zha_device.write_zigbee_attribute(2, cluster.cluster_id, 0x0030, 2)

    assert cluster._write_attributes.mock_calls == []


async def test_write_zigbee_attribute_quirk_ignores_manufacturer(
    zha_gateway: Gateway,
) -> None:
    """Test writing with a code the attribute doesn't have, if the quirk ignores it."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/tze200-7tdtqgwv-ts0601-0x00000053.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    cluster = zigpy_dev.endpoints[1].tuya_manufacturer
    attr_def = cluster.AttributeDefs.backlight_mode

    await zha_device.write_zigbee_attribute(
        1, cluster.cluster_id, attr_def.id, 2, manufacturer=0x1002
    )

    assert cluster.write_attributes.mock_calls == [
        call({attr_def.id: attr_def.type(2)}, manufacturer=0x1002)
    ]
    assert cluster.get(attr_def) == attr_def.type(2)


async def test_issue_cluster_command(
    zha_gateway: Gateway,
) -> None:
    """Test issue_cluster_command method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    with pytest.raises(
        ValueError,
        match="Cluster 8 not found on endpoint 3 while issuing command 0 with args \\[20\\]",
    ):
        await zha_device.issue_cluster_command(
            3,
            general.LevelControl.cluster_id,
            general.LevelControl.ServerCommandDefs.move_to_level.id,
            CLUSTER_COMMAND_SERVER,
            [20],
            None,
        )

    cluster = zigpy_dev.endpoints[3].on_off

    default_response = GENERAL_COMMANDS[GeneralCommand.Default_Response].schema

    with patch(
        "zigpy.zcl.Cluster.request",
        return_value=default_response(
            command_id=general.OnOff.ServerCommandDefs.on.id,
            status=Status.SUCCESS,
        ),
    ):
        await zha_device.issue_cluster_command(
            3,
            general.OnOff.cluster_id,
            general.OnOff.ServerCommandDefs.on.id,
            CLUSTER_COMMAND_SERVER,
            None,
            {},
        )

        assert cluster.request.await_count == 1

    # A failing Default Response is still reported
    with (
        patch(
            "zigpy.zcl.Cluster.request",
            return_value=default_response(
                command_id=general.OnOff.ServerCommandDefs.on.id,
                status=Status.UNSUP_CLUSTER_COMMAND,
            ),
        ),
        pytest.raises(
            ZHAException,
            match="Failed to issue cluster command with status: "
            r"<Status.UNSUP_CLUSTER_COMMAND: 129>",
        ),
    ):
        await zha_device.issue_cluster_command(
            3,
            general.OnOff.cluster_id,
            general.OnOff.ServerCommandDefs.on.id,
            CLUSTER_COMMAND_SERVER,
            None,
            {},
        )


async def test_issue_cluster_command_specific_response(
    zha_gateway: Gateway,
) -> None:
    """Test issue_cluster_command with a cluster-specific command response."""
    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            3: {
                SIG_EP_INPUT: [general.Basic.cluster_id, general.Groups.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    cluster = zigpy_dev.endpoints[3].groups

    add_response = general.Groups.ClientCommandDefs.add_response.schema
    get_membership_response = (
        general.Groups.ClientCommandDefs.get_membership_response.schema
    )

    # A cluster-specific response is not a Default Response: its second field is a
    # command-specific value (here `group_id`), not a status. Reading it as a status
    # made successful commands look like failures (zigpy/zha#869): `group_id` 0x0085
    # was reported as `Status.INVALID_FIELD` (133).
    cluster.add = AsyncMock(
        return_value=add_response(status=Status.SUCCESS, group_id=0x0085)
    )
    await zha_device.issue_cluster_command(
        3,
        general.Groups.cluster_id,
        general.Groups.ServerCommandDefs.add.id,
        CLUSTER_COMMAND_SERVER,
        None,
        {"group_id": 0x0085, "group_name": "test"},
    )
    assert cluster.add.await_count == 1

    # A genuine failure status in a cluster-specific response is still reported
    cluster.add = AsyncMock(
        return_value=add_response(status=Status.INSUFFICIENT_SPACE, group_id=0x0085)
    )
    with pytest.raises(
        ZHAException,
        match="Failed to issue cluster command with status: "
        r"<Status.INSUFFICIENT_SPACE: 137>",
    ):
        await zha_device.issue_cluster_command(
            3,
            general.Groups.cluster_id,
            general.Groups.ServerCommandDefs.add.id,
            CLUSTER_COMMAND_SERVER,
            None,
            {"group_id": 0x0085, "group_name": "test"},
        )

    # A response without a `status` field at all is not checked
    cluster.get_membership = AsyncMock(
        return_value=get_membership_response(capacity=3, groups=[])
    )
    await zha_device.issue_cluster_command(
        3,
        general.Groups.cluster_id,
        general.Groups.ServerCommandDefs.get_membership.id,
        CLUSTER_COMMAND_SERVER,
        None,
        {"groups": []},
    )
    assert cluster.get_membership.await_count == 1


async def test_issue_cluster_command_lightlink_status(
    zha_gateway: Gateway,
) -> None:
    """Test issue_cluster_command with a response using a non-ZCL status enum."""
    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            3: {
                SIG_EP_INPUT: [
                    general.Basic.cluster_id,
                    lightlink.LightLink.cluster_id,
                ],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    cluster = zigpy_dev.endpoints[3].lightlink

    network_start_rsp = lightlink.LightLink.ClientCommandDefs.network_start_rsp.schema

    def _response(status: lightlink.Status) -> network_start_rsp:
        return network_start_rsp(
            inter_pan_transaction_id=0x12345678,
            status=status,
            epid=zigpy.types.EUI64.convert("11:22:33:44:55:66:77:88"),
            nwk_update_id=0,
            logical_channel=15,
            pan_id=0x1234,
        )

    # LightLink defines its own `Status` enum, so the response status is not a
    # `foundation.Status`. The comparison is numeric, so both outcomes are still
    # reported correctly.
    cluster.network_start = AsyncMock(return_value=_response(lightlink.Status.Success))
    await zha_device.issue_cluster_command(
        3,
        lightlink.LightLink.cluster_id,
        lightlink.LightLink.ServerCommandDefs.network_start.id,
        CLUSTER_COMMAND_SERVER,
        None,
        {},
    )
    assert cluster.network_start.await_count == 1

    cluster.network_start = AsyncMock(return_value=_response(lightlink.Status.Failure))
    with pytest.raises(
        ZHAException,
        match="Failed to issue cluster command with status: <Status.Failure: 1>",
    ):
        await zha_device.issue_cluster_command(
            3,
            lightlink.LightLink.cluster_id,
            lightlink.LightLink.ServerCommandDefs.network_start.id,
            CLUSTER_COMMAND_SERVER,
            None,
            {},
        )


async def test_async_add_to_group_remove_from_group(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test async_add_to_group and async_remove_from_group methods."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev.endpoints[3].add_input_cluster(general.Groups.cluster_id)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    group: Group = zha_device.gateway.groups[0x1001]

    assert (zha_device.ieee, 3) not in group.zigpy_group.members

    await zha_device.async_add_to_group(group.group_id)

    assert (zha_device.ieee, 3) in group.zigpy_group.members

    await zha_device.async_remove_from_group(group.group_id)

    assert (zha_device.ieee, 3) not in group.zigpy_group.members

    await zha_device.async_add_endpoint_to_group(3, group.group_id)

    assert (zha_device.ieee, 3) in group.zigpy_group.members

    await zha_device.async_remove_endpoint_from_group(3, group.group_id)

    assert (zha_device.ieee, 3) not in group.zigpy_group.members

    with patch("zigpy.device.ZigbeeDevice.add_to_group", side_effect=ZigbeeException):
        await zha_device.async_add_to_group(group.group_id)
        assert (zha_device.ieee, 3) not in group.zigpy_group.members
        assert (
            "Failed to add device '00:0d:6f:00:0a:90:69:e7' to group: 0x1001"
            in caplog.text
        )

    with patch("zigpy.endpoint.Endpoint.add_to_group", side_effect=ZigbeeException):
        await zha_device.async_add_endpoint_to_group(3, group.group_id)
        assert (zha_device.ieee, 3) not in group.zigpy_group.members
        assert (
            "Failed to add endpoint: 3 for device: '00:0d:6f:00:0a:90:69:e7' to group: 0x1001"
            in caplog.text
        )

    # add it
    assert (zha_device.ieee, 3) not in group.zigpy_group.members
    await zha_device.async_add_to_group(group.group_id)
    assert (zha_device.ieee, 3) in group.zigpy_group.members

    with patch(
        "zigpy.device.ZigbeeDevice.remove_from_group", side_effect=ZigbeeException
    ):
        await zha_device.async_remove_from_group(group.group_id)
        assert (zha_device.ieee, 3) in group.zigpy_group.members
        assert (
            "Failed to remove device '00:0d:6f:00:0a:90:69:e7' from group: 0x1001"
            in caplog.text
        )

    with patch(
        "zigpy.endpoint.Endpoint.remove_from_group", side_effect=ZigbeeException
    ):
        await zha_device.async_remove_endpoint_from_group(3, group.group_id)
        assert (zha_device.ieee, 3) in group.zigpy_group.members
        assert (
            "Failed to remove endpoint: 3 for device '00:0d:6f:00:0a:90:69:e7' from group: 0x1001"
            in caplog.text
        )


async def test_remove_group_with_stale_endpoint_member(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test removing a group whose member endpoint no longer exists on the device."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev.endpoints[3].add_input_cluster(general.Groups.cluster_id)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    group: Group = zha_device.gateway.groups[0x1001]
    await zha_device.async_add_endpoint_to_group(3, group.group_id)
    assert (zha_device.ieee, 3) in group.zigpy_group.members
    assert len(group.members) == 1

    # The endpoint disappears (e.g. a different radio or a quirk change)
    del zigpy_dev.endpoints[3]

    await zha_gateway.async_remove_zigpy_group(group.group_id)

    assert group.group_id not in zha_gateway.application_controller.groups
    assert "Failed to remove endpoint: 3" not in caplog.text


async def test_remove_stale_endpoint_from_group(zha_gateway: Gateway) -> None:
    """Test removing a stale endpoint member drops the membership without a request."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev.endpoints[3].add_input_cluster(general.Groups.cluster_id)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    group: Group = zha_device.gateway.groups[0x1001]
    await zha_device.async_add_endpoint_to_group(3, group.group_id)
    assert (zha_device.ieee, 3) in group.zigpy_group.members

    del zigpy_dev.endpoints[3]

    with patch("zigpy.zcl.Cluster.request", side_effect=AssertionError):
        await zha_device.async_remove_endpoint_from_group(3, group.group_id)

    assert (zha_device.ieee, 3) not in group.zigpy_group.members


async def test_async_bind_to_group(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test async_bind_to_group method."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev.endpoints[3].add_input_cluster(general.Groups.cluster_id)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    zigpy_dev_remote = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev_remote._ieee = zigpy.types.EUI64.convert("00:0d:7f:00:0a:90:69:e8")
    zigpy_dev_remote.endpoints[3].add_output_cluster(general.OnOff.cluster_id)
    zha_device_remote = await join_zigpy_device(zha_gateway, zigpy_dev_remote)
    assert zha_device_remote is not None

    group: Group = zha_device.gateway.groups[0x1001]

    # add a device to the group for binding
    assert (zha_device.ieee, 3) not in group.zigpy_group.members
    await zha_device.async_add_to_group(group.group_id)
    assert (zha_device.ieee, 3) in group.zigpy_group.members

    await zha_device_remote.async_bind_to_group(
        group.group_id,
        [ClusterBinding(name="on_off", type=CLUSTER_TYPE_OUT, id=6, endpoint_id=3)],
    )
    assert (
        "0xb79c: Bind_req 00:0d:7f:00:0a:90:69:e8, ep: 3, cluster: 6 to group: 0x1001 completed: [<Status.SUCCESS: 0>]"
        in caplog.text
    )

    await zha_device_remote.async_unbind_from_group(
        group.group_id,
        [ClusterBinding(name="on_off", type=CLUSTER_TYPE_OUT, id=6, endpoint_id=3)],
    )

    m1 = "0xb79c: Unbind_req 00:0d:7f:00:0a:90:69:e8, ep: 3, cluster: 6"
    assert f"{m1} to group: 0x1001 completed: [<Status.SUCCESS: 0>]" in caplog.text


async def test_bind_to_group_continues_after_failure(zha_gateway: Gateway) -> None:
    """Test that the other clusters are bound to a group if one can't be bound."""
    zigpy_dev = zigpy_device(zha_gateway)
    zigpy_dev.endpoints[3].add_output_cluster(general.OnOff.cluster_id)
    zigpy_dev.endpoints[3].add_output_cluster(general.LevelControl.cluster_id)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    clusters = [general.OnOff.cluster_id, general.LevelControl.cluster_id]
    bindings = [
        ClusterBinding(name="", type=CLUSTER_TYPE_OUT, id=cluster_id, endpoint_id=3)
        for cluster_id in clusters
    ]
    # Bindings of the ZDO endpoint are ignored
    zdo_binding = ClusterBinding(name="", type=CLUSTER_TYPE_OUT, id=6, endpoint_id=0)

    requested = []
    bound = []

    async def request(command, ieee, endpoint_id, cluster_id, destination):
        assert command == zdo_t.ZDOCmd.Bind_req
        requested.append((endpoint_id, cluster_id))
        if cluster_id == clusters[0]:
            raise TimeoutError
        # The answer arrives after the other request failed
        await asyncio.sleep(1)
        bound.append((endpoint_id, cluster_id))
        return [0]

    with patch.object(zigpy_dev.zdo, "request", request):
        await zha_device.async_bind_to_group(0x1001, [zdo_binding, *bindings])

    assert requested == [(3, cluster_id) for cluster_id in clusters]
    assert bound == [(3, clusters[1])]


async def test_device_offline_and_back(zha_gateway: Gateway) -> None:
    """Test that a device tells once that it is offline, and is read once it is back."""
    zigpy_dev = zigpy_device(zha_gateway)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    entity = get_entity(zha_device, Platform.SWITCH)
    on_off = zigpy_dev.endpoints[3].on_off

    zha_events: list[ZHAEvent] = []
    availability: list[bool] = []
    zha_device.on_event("zha_event", zha_events.append)
    entity.on_event(
        STATE_CHANGED, lambda event: availability.append(event.state_diff["available"])
    )

    zha_device.update_available(False)
    zha_device.update_available(False)
    await zha_gateway.async_block_till_done()

    assert [event.data for event in zha_events] == [
        {"device_event_type": "device_offline"}
    ]
    assert availability == [False]

    # Reports were missed in the meantime, so the cached state isn't used
    on_off.read_attributes.reset_mock()
    zha_device.update_available(True)
    zha_device.update_available(True)
    await zha_gateway.async_block_till_done()

    assert [
        (c.kwargs["allow_cache"], c.kwargs["only_cache"])
        for c in on_off.read_attributes.await_args_list
        if "on_off" in c.args[0]
    ] == [(False, False)]
    assert availability == [False, True]
    assert len(zha_events) == 1


async def test_custom_configuration_of_quirk(zha_gateway: Gateway) -> None:
    """Test that a quirk's own configuration is applied before ZHA's."""
    zigpy_dev = zigpy_device(zha_gateway)
    zha_device = zha_gateway.get_or_create_device(zigpy_dev)

    steps = mock.Mock()

    async def apply_custom_configuration() -> None:
        await asyncio.sleep(1)
        steps.custom()

    zigpy_dev.apply_custom_configuration = apply_custom_configuration
    steps.attach_mock(zigpy_dev.endpoints[3].on_off.bind, "bind")
    zha_device.on_event("zha_device_configured", steps.configured)

    await zha_device.async_configure()
    assert [name for name, _, _ in steps.mock_calls] == ["custom", "bind", "configured"]

    # A quirk can also skip the configuration by ZHA
    steps.reset_mock()
    zha_device.__dict__.pop("skip_configuration", None)
    with patch.object(Device, "_quirk_skip_configuration", return_value=True):
        await zha_device.async_configure()
    assert [name for name, _, _ in steps.mock_calls] == ["custom", "configured"]


async def test_get_entity(zha_gateway: Gateway) -> None:
    """Test looking up an entity by its platform, endpoint and cluster."""
    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            endpoint_id: {
                SIG_EP_INPUT: [general.Basic.cluster_id, general.OnOff.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
            for endpoint_id in (1, 2)
        },
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    first = zha_device.get_entity(Platform.SWITCH, endpoint_id=1)
    second = zha_device.get_entity(Platform.SWITCH, endpoint_id=2, cluster_id=6)
    assert (first.endpoint.id, second.endpoint.id) == (1, 2)
    assert zha_device.get_entity(Platform.SWITCH, pick_first=True) is first

    # The signal sensors belong to no endpoint
    for kwargs in (
        {},
        {"cluster_id": general.OnOff.cluster_id},
        {"endpoint_id": 3},
        {"endpoint_id": 1, "cluster_id": general.Basic.cluster_id},
        {"endpoint_id": 3, "pick_first": True},
    ):
        with pytest.raises(LookupError):
            zha_device.get_entity(Platform.SWITCH, **kwargs)
    with pytest.raises(LookupError):
        zha_device.get_entity(Platform.SENSOR, endpoint_id=1)


async def test_extended_device_info(zha_gateway: Gateway) -> None:
    """Test the network topology and endpoint names in the device information."""
    zigpy_dev = zigpy_device(zha_gateway)
    zigpy_dev.add_endpoint(4).profile_id = 0xC001
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    ieee = zigpy.types.EUI64.convert("01:2d:6f:00:0a:90:69:e8")
    extended_pan_id = zigpy.types.ExtendedPanId.convert("02:2d:6f:00:0a:90:69:e8")

    topology = zha_gateway.application_controller.topology
    topology.neighbors[zigpy_dev.ieee] = [
        zdo_t.Neighbor(
            extended_pan_id=extended_pan_id,
            ieee=ieee,
            nwk=0x1234,
            device_type=zdo_t.Neighbor.DeviceType.Router,
            rx_on_when_idle=zdo_t.Neighbor.RxOnWhenIdle.On,
            relationship=zdo_t.Neighbor.Relationship.Child,
            reserved1=0,
            permit_joining=zdo_t.Neighbor.PermitJoins.Accepting,
            reserved2=0,
            depth=2,
            lqi=200,
        )
    ]
    topology.routes[zigpy_dev.ieee] = [
        zdo_t.Route(
            DstNWK=0x1234,
            RouteStatus=zdo_t.RouteStatus.Active,
            MemoryConstrained=0,
            ManyToOne=1,
            RouteRecordRequired=1,
            Reserved=0,
            NextHop=0x5678,
        ),
        zdo_t.Route(
            DstNWK=0x2345,
            RouteStatus=zdo_t.RouteStatus.Inactive,
            MemoryConstrained=1,
            ManyToOne=0,
            RouteRecordRequired=1,
            Reserved=0,
            NextHop=0x6789,
        ),
    ]

    info = zha_device.extended_device_info
    assert [dataclasses.asdict(neighbor) for neighbor in info.neighbors] == [
        {
            "device_type": "Router",
            "rx_on_when_idle": "On",
            "relationship": "Child",
            "extended_pan_id": extended_pan_id,
            "ieee": ieee,
            "nwk": 0x1234,
            "permit_joining": "Accepting",
            "depth": 2,
            "lqi": 200,
        }
    ]
    assert [dataclasses.asdict(route) for route in info.routes] == [
        {
            "dest_nwk": 0x1234,
            "route_status": "Active",
            "memory_constrained": 0,
            "many_to_one": 1,
            "route_record_required": 1,
            "next_hop": 0x5678,
        },
        {
            "dest_nwk": 0x2345,
            "route_status": "Inactive",
            "memory_constrained": 1,
            "many_to_one": 0,
            "route_record_required": 1,
            "next_hop": 0x6789,
        },
    ]
    assert [endpoint.name for endpoint in info.endpoint_names] == [
        "ON_OFF_SWITCH",
        "unknown None device_type of 0xc001 profile id",
    ]
    assert info.signature == zha_device.zigbee_signature


async def test_device_automation_triggers(
    zha_gateway: Gateway,
) -> None:
    """Test device automation triggers."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert get_device_automation_triggers(zha_device) == {
        ("device_offline", "device_offline"): {"device_event_type": "device_offline"}
    }

    assert zha_device.device_automation_commands == {}
    assert zha_device.device_automation_triggers == {
        ("device_offline", "device_offline"): {"device_event_type": "device_offline"}
    }


async def test_device_properties(
    zha_gateway: Gateway,
) -> None:
    """Test device properties."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.is_mains_powered is False
    assert zha_device.is_end_device is True
    assert zha_device.is_router is False
    assert zha_device.is_coordinator is False
    assert zha_device.is_active_coordinator is False
    assert zha_device.device_type == "EndDevice"
    assert zha_device.power_source == "Battery or Unknown"
    assert zha_device.available is True
    assert zha_device.on_network is True
    assert zha_device.last_seen is not None
    assert zha_device.last_seen < time.time()

    assert zha_device.ieee == zigpy_dev.ieee
    assert zha_device.nwk == zigpy_dev.nwk
    assert zha_device.manufacturer_code == 0x1037
    assert zha_device.name == "FakeManufacturer FakeModel"
    assert zha_device.manufacturer == "FakeManufacturer"
    assert zha_device.model == "FakeModel"
    assert zha_device.is_groupable is False

    assert zha_device.basic_cluster is not None
    assert zha_device.firmware_version is None

    assert len(zha_device.platform_entities) == 3

    lqi_entity = zha_device.platform_entities[
        Platform.SENSOR, "00:0d:6f:00:0a:90:69:e7-3-0-lqi"
    ]
    assert type(lqi_entity) is LQISensor

    rssi_entity = zha_device.platform_entities[
        Platform.SENSOR, "00:0d:6f:00:0a:90:69:e7-3-0-rssi"
    ]
    assert type(rssi_entity) is RSSISensor

    switch_entity = zha_device.platform_entities[
        Platform.SWITCH, "00:0d:6f:00:0a:90:69:e7-3-6"
    ]
    assert isinstance(switch_entity, Switch)

    with pytest.raises(KeyError, match="Entity foo not found"):
        zha_device.get_platform_entity("bar", "foo")

    # test things are none when they aren't returned by Zigpy
    zigpy_dev.node_desc = None
    delattr(zha_device, "manufacturer_code")
    delattr(zha_device, "is_mains_powered")
    delattr(zha_device, "device_type")
    delattr(zha_device, "is_router")
    delattr(zha_device, "is_end_device")
    delattr(zha_device, "is_coordinator")

    assert zha_device.manufacturer_code is None
    assert zha_device.is_mains_powered is None
    assert zha_device.device_type is UNKNOWN
    assert zha_device.is_router is None
    assert zha_device.is_end_device is None
    assert zha_device.is_coordinator is None


async def test_device_firmware_version_syncing(zha_gateway: Gateway) -> None:
    """Test device firmware version syncing."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-sml001-0x42006bb7.json",
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # Register a callback to listen for device updates
    update_callback = mock.Mock()
    zha_device.on_event(DeviceFirmwareInfoUpdatedEvent.event_type, update_callback)

    # The firmware version is restored on device initialization
    assert zha_device.firmware_version == "0x42006bb7"

    # If we update the entity, the device updates as well
    update_entity = get_entity(zha_device, platform=Platform.UPDATE)
    update_entity._cluster.update_attribute(
        Ota.AttributeDefs.current_file_version.id,
        zigpy.types.uint32_t(0xABCD1234),
    )

    assert zha_device.firmware_version == "0xabcd1234"

    # Duplicate updates are ignored
    update_entity._cluster.update_attribute(
        Ota.AttributeDefs.current_file_version.id,
        zigpy.types.uint32_t(0xABCD1234),
    )

    assert zha_device.firmware_version == "0xabcd1234"
    assert update_callback.mock_calls == [
        call(
            DeviceFirmwareInfoUpdatedEvent(
                old_firmware_version="0x42006bb7",
                new_firmware_version="0xabcd1234",
            )
        )
    ]


async def test_device_firmware_version_listener_not_duplicated(
    zha_gateway: Gateway,
) -> None:
    """Test re-initializing a device keeps a single firmware version listener."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-sml001-0x42006bb7.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    update_entity = get_entity(zha_device, platform=Platform.UPDATE)
    num_listeners = len(update_entity._listeners[STATE_CHANGED])

    # The device becomes unavailable and available again a few times, and is
    # re-initialized each time
    for _ in range(3):
        zha_device.update_available(False)
        zha_device.update_available(True)
        await zha_gateway.async_block_till_done()

    assert len(update_entity._listeners[STATE_CHANGED]) == num_listeners

    with patch.object(
        zha_device,
        "async_update_firmware_version",
        wraps=zha_device.async_update_firmware_version,
    ) as async_update_firmware_version:
        update_entity._cluster.update_attribute(
            Ota.AttributeDefs.current_file_version.id,
            zigpy.types.uint32_t(0xABCD1234),
        )

    assert zha_device.firmware_version == "0xabcd1234"
    assert async_update_firmware_version.mock_calls == [call("0xabcd1234")]


async def test_quirks_v2_device_renaming(zha_gateway: Gateway) -> None:
    """Test quirks v2 device renaming."""
    registry = DeviceRegistry()

    (
        QuirkBuilder("CentraLite", "3405-L")
        .friendly_name(manufacturer="Lowe's", model="IRIS Keypad V2")
        .add_to_registry(registry)
    )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    assert zha_device.model == "IRIS Keypad V2"
    assert zha_device.manufacturer == "Lowe's"


async def test_quirks_v2_device_alerts(zha_gateway: Gateway) -> None:
    """Test quirks v2 device alerts."""

    # Normal device, no alerts
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-e26-opal-1000lm-0x23094631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    assert not zha_device.device_alerts

    # Explicit alerts
    registry = DeviceRegistry()

    (
        QuirkBuilder("CentraLite", "3405-L")
        .device_alert(level=DeviceAlertLevel.WARNING, message="Test warning")
        .add_to_registry(registry)
    )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    assert zha_device.device_alerts == (
        DeviceAlertMetadata(level=DeviceAlertLevel.WARNING, message="Test warning"),
    )


@pytest.mark.parametrize(
    ("json_path", "primary_platform", "primary_entity_type"),
    [
        # Light bulb
        (
            "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
            Platform.LIGHT,
            Light,
        ),
        # Night light with a bulb and a motion sensor
        (
            "tests/data/devices/third-reality-inc-3rsnl02043z-0x0000003c.json",
            Platform.LIGHT,
            Light,
        ),
        # Door sensor
        (
            "tests/data/devices/centralite-3320-l.json",
            Platform.BINARY_SENSOR,
            IASZone,
        ),
        # Smart plug with energy monitoring
        (
            "tests/data/devices/innr-sp-234-0x31016610.json",
            Platform.SWITCH,
            Switch,
        ),
        # Atmosphere sensor with humidity, temperature, and pressure
        (
            "tests/data/devices/lumi-lumi-weather.json",
            None,
            None,
        ),
    ],
)
async def test_primary_entity_computation(
    json_path: str,
    primary_platform: Platform | None,
    primary_entity_type: PlatformEntity | None,
    zha_gateway: Gateway,
) -> None:
    """Test primary entity computation."""

    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        json_path,
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # There is a single light entity
    primary = [e for e in zha_device.platform_entities.values() if e.primary]

    if primary_platform is None:
        assert not primary
    else:
        assert primary == [
            get_entity(zha_device, primary_platform, entity_type=primary_entity_type)
        ]


async def test_primary_entity_weight_0_not_elected(zha_gateway: Gateway) -> None:
    """Test a weight-0 entity is not elected primary, even as the sole candidate."""

    # Without the `Basic` cluster, no LQI/RSSI entities are created, so the
    # battery entity is the only entity of this device
    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [general.PowerConfiguration.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.SIMPLE_SENSOR,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    battery = get_entity(zha_device, Platform.SENSOR, entity_type=Battery)
    assert list(zha_device.platform_entities.values()) == [battery]

    # The weight-0 battery entity is not elected as the primary entity
    assert not battery.primary


async def test_primary_entity_reelection(zha_gateway: Gateway) -> None:
    """Test election losers are not permanently excluded from later elections."""

    # A smart plug with an IAS zone
    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [
                    general.OnOff.cluster_id,
                    security.IasZone.cluster_id,
                ],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.SMART_PLUG,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    switch = get_entity(zha_device, Platform.SWITCH, entity_type=Switch)
    ias_zone = get_entity(zha_device, Platform.BINARY_SENSOR, entity_type=IASZone)

    assert switch.primary
    assert not ias_zone.primary

    # When the `on_off` attribute becomes unsupported, the switch is removed and a
    # re-election elects the runner-up instead of permanently leaving the device
    # without a primary entity
    zigpy_dev.endpoints[1].on_off.add_unsupported_attribute(
        general.OnOff.AttributeDefs.on_off.id
    )
    await zha_device.recompute_entities()

    assert (Platform.SWITCH, switch.unique_id) not in zha_device.platform_entities
    assert ias_zone.primary

    # Writing a value clears the unsupported flag; the rediscovered switch wins
    # back the election
    zigpy_dev.endpoints[1].on_off.update_attribute(
        general.OnOff.AttributeDefs.on_off.id, zigpy.types.Bool.false
    )
    await zha_device.recompute_entities()

    switch = get_entity(zha_device, Platform.SWITCH, entity_type=Switch)
    assert switch.primary
    assert not ias_zone.primary


async def test_force_create_skips_support_check(zha_gateway: Gateway) -> None:
    """Test that a force-created entity is kept while its attribute is unsupported."""

    registry = DeviceRegistry()

    @registry.register_device
    class ForcedOnLevelQuirk(Device):
        _device_match = DeviceMatch(applies_to=(ModelInfo("Philips", "LCT014"),))

        def discover_entities(self) -> Iterator[PlatformEntity]:
            yield from super().discover_entities()

            endpoint = self.endpoints[11]
            yield OnLevelConfigurationEntity(
                endpoint=endpoint,
                device=self,
                cluster=endpoint.zigpy_endpoint.level,
                force_create=True,
                unique_id_suffix="forced",
            )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/philips-lct014-0x01001a02.json",
        )
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # The fixture marks `on_level` as unsupported
    assert zigpy_dev.endpoints[11].level.is_attribute_unsupported(
        general.LevelControl.AttributeDefs.on_level.name
    )

    default_key = (Platform.NUMBER, f"{zigpy_dev.ieee}-11-8-on_level")
    forced_key = (Platform.NUMBER, f"{zigpy_dev.ieee}-11-8-forced")

    assert default_key not in zha_device.platform_entities
    assert forced_key in zha_device.platform_entities

    await zha_device.recompute_entities()

    assert default_key not in zha_device.platform_entities
    assert forced_key in zha_device.platform_entities


async def test_entity_type_overrides_class_category(zha_gateway: Gateway) -> None:
    """Test that `entity_type` only overrides the class's category when given."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-lct014-0x01001a02.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    endpoint = zha_device.endpoints[11]

    def create(
        entity_type: EntityType | None,
    ) -> StartUpCurrentLevelConfigurationEntity:
        return StartUpCurrentLevelConfigurationEntity(
            endpoint=endpoint,
            device=zha_device,
            cluster=endpoint.zigpy_endpoint.level,
            entity_type=entity_type,
        )

    assert create(None).entity_category == EntityCategory.CONFIG
    assert create(EntityType.STANDARD).entity_category is None
    assert create(EntityType.CONFIG).entity_category == EntityCategory.CONFIG
    assert create(EntityType.DIAGNOSTIC).entity_category == EntityCategory.DIAGNOSTIC


async def test_unique_id_overrides_legacy_unique_id(zha_gateway: Gateway) -> None:
    """Test that an explicit `unique_id` overrides a class's legacy unique ID."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-lct014-0x01001a02.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    endpoint = zha_device.endpoints[11]

    legacy = HueLight(
        endpoint=endpoint, device=zha_device, cluster=endpoint.zigpy_endpoint.on_off
    )
    overridden = HueLight(
        endpoint=endpoint,
        device=zha_device,
        cluster=endpoint.zigpy_endpoint.on_off,
        unique_id=f"{zigpy_dev.ieee}-11-override",
    )

    assert legacy.unique_id == f"{zigpy_dev.ieee}-11"
    assert overridden.unique_id == f"{zigpy_dev.ieee}-11-override"
    assert overridden.unique_id_base == f"{zigpy_dev.ieee}-11-override"


async def test_primary_entity_election_ignores_enabled(zha_gateway: Gateway) -> None:
    """Test the election ignores runtime enabled state.

    The primary entity describes the main feature of the device, which does not
    change when its entity is disabled (via the entity registry in HA).
    """

    # A smart plug with an IAS zone
    zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [
                    general.OnOff.cluster_id,
                    security.IasZone.cluster_id,
                ],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.SMART_PLUG,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    switch = get_entity(zha_device, Platform.SWITCH, entity_type=Switch)
    ias_zone = get_entity(zha_device, Platform.BINARY_SENSOR, entity_type=IASZone)

    assert switch.primary
    assert not ias_zone.primary

    # A disabled entity stays primary, the runner-up does not take its spot
    switch.disable()
    await zha_device.recompute_entities()

    assert switch.primary
    assert not ias_zone.primary

    # Re-enabling changes nothing
    switch.enable()
    await zha_device.recompute_entities()

    assert switch.primary
    assert not ias_zone.primary

    # An explicitly primary entity also keeps its spot when disabled
    ias_zone._attr_primary = True
    await zha_device.recompute_entities()

    ias_zone.disable()
    await zha_device.recompute_entities()

    assert ias_zone.primary
    assert not switch.primary


async def test_primary_entity_election_explicit_primary_takes_over(
    zha_gateway: Gateway,
) -> None:
    """Test an explicitly primary entity replaces a previously computed winner."""

    # Night light with a bulb and a motion sensor
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/third-reality-inc-3rsnl02043z-0x0000003c.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    light = get_entity(zha_device, Platform.LIGHT, entity_type=Light)
    motion = get_entity(zha_device, Platform.BINARY_SENSOR, entity_type=IASZone)
    assert light.primary

    # Mark the motion sensor as explicitly primary, like a quirk would.
    # Recomputing the entities re-runs the primary entity election.
    motion._attr_primary = True
    await zha_device.recompute_entities()

    assert motion.primary
    assert not light.primary


async def test_quirks_v2_primary_entity(zha_gateway: Gateway) -> None:
    """Test quirks v2 primary entity."""
    registry = DeviceRegistry()

    (
        QuirkBuilder("CentraLite", "3405-L")
        .sensor(
            attribute_name=PowerConfiguration.AttributeDefs.battery_quantity.id,
            cluster_id=PowerConfiguration.cluster_id,
            translation_key="battery_quantity",
            fallback_name="Battery quantity",
            primary=True,
        )
        .add_to_registry(registry)
    )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    (primary,) = [e for e in zha_device.platform_entities.values() if e.primary]
    assert primary.translation_key == "battery_quantity"


async def test_quirks_v2_prevent_default_entities(zha_gateway: Gateway) -> None:
    """Test quirks v2 can prevent creating default entities."""
    registry = DeviceRegistry()

    (
        QuirkBuilder("CentraLite", "3405-L")
        .prevent_default_entity_creation(endpoint_id=123)
        .prevent_default_entity_creation(cluster_id=0x4567)
        .prevent_default_entity_creation(unique_id_suffix="_something")
        .prevent_default_entity_creation(function=lambda entity: None)
        .prevent_default_entity_creation(
            function=lambda entity: entity.__class__.__name__ == "IdentifyButton"
        )
        .add_to_registry(registry)
    )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    with pytest.raises(KeyError):
        zha_device.get_platform_entity(
            Platform.BUTTON, unique_id="00:0d:6f:00:05:65:83:f2-1-3"
        )

    non_virtual = [
        e
        for e in zha_device.platform_entities.values()
        if e.PLATFORM != Platform.VIRTUAL
    ]
    assert len(non_virtual) == 7


async def test_quirks_v2_change_entity_metadata(zha_gateway: Gateway) -> None:
    """Test quirks v2 can change entity metadata."""
    registry = DeviceRegistry()

    def filter_func(entity) -> bool:
        return entity.__class__.__name__ == "LQISensor"

    (
        QuirkBuilder("CentraLite", "3405-L")
        .change_entity_metadata(
            unique_id_suffix="-lqi",
            new_device_class=SensorDeviceClass.POWER,
            new_state_class=SensorStateClass.MEASUREMENT,
            new_entity_category=EntityType.CONFIG,
            new_entity_registry_enabled_default=False,
            new_translation_key="custom_lqi_key",
            new_translation_placeholders={"placeholder": "123"},
            new_fallback_name="Custom LQI Name",
        )
        .change_entity_metadata(
            function=filter_func,
            new_unique_id="custom_lqi_unique_id",
        )
        .change_entity_metadata(
            endpoint_id=1,
            cluster_id=general.Identify.cluster_id,
            cluster_type=ClusterType.Server,
            new_primary=True,
        )
        # A generated quirks-v2 entity has no class-level `_cluster_match`, but
        # does have a concrete backing cluster. A cluster_id-filtered metadata
        # change must still reach it.
        .sensor(
            PowerConfiguration.AttributeDefs.battery_voltage.name,
            PowerConfiguration.cluster_id,
            translation_key="generated_battery_voltage",
            fallback_name="Generated battery voltage",
            unique_id_suffix="generated_battery_voltage",
        )
        .change_entity_metadata(
            endpoint_id=1,
            cluster_id=PowerConfiguration.cluster_id,
            cluster_type=ClusterType.Server,
            unique_id_suffix="generated_battery_voltage",
            new_translation_key="changed_via_cluster_id",
        )
        .add_to_registry(registry)
    )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # Find the LQI sensor entity to verify metadata changes were applied
    lqi_entity = get_entity(
        zha_device, platform=Platform.SENSOR, qualifier="custom_lqi_unique_id"
    )

    assert lqi_entity is not None, "LQI sensor entity should exist"

    # Verify metadata changes were applied - first filter matches by endpoint_id=1, cluster_id=Basic and unique_id_suffix="-lqi"
    assert lqi_entity._attr_device_class == SensorDeviceClass.POWER
    assert lqi_entity._attr_state_class == SensorStateClass.MEASUREMENT
    assert lqi_entity._attr_entity_category == EntityType.CONFIG
    assert lqi_entity._attr_entity_registry_enabled_default is False
    assert lqi_entity._attr_translation_key == "custom_lqi_key"
    assert lqi_entity._attr_translation_placeholders == {"placeholder": "123"}
    assert lqi_entity._attr_fallback_name == "Custom LQI Name"

    # Verify metadata changes from second filter - function-based match
    assert lqi_entity.unique_id == "custom_lqi_unique_id"

    button_entity = get_entity(zha_device, platform=Platform.BUTTON)
    assert button_entity._attr_primary is True

    # The cluster_id-filtered change must have reached the generated entity,
    # even though it has no class-level `_cluster_match`.
    generated_sensor = get_entity(
        zha_device, platform=Platform.SENSOR, qualifier="generated_battery_voltage"
    )
    assert generated_sensor._attr_translation_key == "changed_via_cluster_id"


async def test_quirks_v2_translation_placeholders(zha_gateway: Gateway) -> None:
    """Test quirks v2 translation_placeholders on entities."""
    registry = DeviceRegistry()

    (
        QuirkBuilder("CentraLite", "3405-L")
        .sensor(
            PowerConfiguration.AttributeDefs.battery_voltage.name,
            PowerConfiguration.cluster_id,
            translation_key="some_battery_sensor",
            translation_placeholders={"sensor_index": "1"},
            fallback_name="Some battery sensor {sensor_index}",
        )
        .add_to_registry(registry)
    )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    entity = get_entity(
        zha_device, platform=Platform.SENSOR, qualifier="battery_voltage"
    )
    assert entity is not None

    assert (
        entity.translation_placeholders
        == entity.state.translation_placeholders
        == {"sensor_index": "1"}
    )


async def test_quirks_v2_exposed_features(zha_gateway: Gateway) -> None:
    """Test quirks v2 exposed features."""
    registry = DeviceRegistry()

    (
        QuirkBuilder("CentraLite", "3405-L")
        .exposes_feature("some_feature")
        .exposes_feature("another_feature", config={"option": True})
        .add_to_registry(registry)
    )

    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # can access the set of exposed features, similar to v1 quirks
    assert zha_device.exposes_features == {"some_feature", "another_feature"}

    # can access the quirk metadata for config features
    assert zha_device.quirk_metadata.exposes_features == (
        ExposesFeatureMetadata(feature="some_feature"),
        ExposesFeatureMetadata(feature="another_feature", config={"option": True}),
    )


async def test_join_binding_reporting(zha_gateway: Gateway) -> None:
    """Test that new joins go through binding and attribute reporting."""

    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/espressif-zigbeecarbondioxidesensor.json",
    )

    co2 = zigpy_dev.endpoints[10].carbon_dioxide_concentration

    with (
        patch.object(co2, "bind", wraps=co2.bind) as mock_bind,
        patch.object(
            co2, "configure_reporting_multiple", wraps=co2.configure_reporting_multiple
        ) as mock_reporting_config,
    ):
        await join_zigpy_device(zha_gateway, zigpy_dev)

    assert mock_bind.mock_calls == [call()]
    assert mock_reporting_config.mock_calls == [
        call(
            {
                CarbonDioxideConcentration.AttributeDefs.measured_value: ReportingConfig(
                    30, 900, 1e-6
                )
            }
        )
    ]


async def test_endpoint_none_profile(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test endpoint with None profile id being skipped."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zigpy_dev.endpoints[3].profile_id = None
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.async_get_std_clusters() == {}
    assert "Skipping endpoint, profile is None" in caplog.text


async def test_styrbar_press_events(zha_gateway: Gateway) -> None:
    """Test that the STYRBAR `press` scene command becomes a well-formed zha_event."""

    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-remote-control-n2.json",
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    listener = mock.Mock()
    zha_device.on_all_events(listener)

    zigpy_dev.packet_received(
        zigpy.types.ZigbeePacket(
            src_ep=1,
            dst_ep=1,
            tsn=64,
            profile_id=260,
            cluster_id=5,
            data=zigpy.types.SerializableBytes(b"\x05|\x11@\x07\x01\x01\r\x00"),
        )
    )

    assert listener.mock_calls == [
        call(
            ZHAEvent(
                device_ieee=zigpy.types.EUI64.convert("ab:cd:ef:12:6b:e7:d0:70"),
                unique_id="ab:cd:ef:12:6b:e7:d0:70",
                data={
                    "unique_id": "ab:cd:ef:12:6b:e7:d0:70:1:0x0005_CLIENT",
                    "endpoint_id": 1,
                    "cluster_id": 5,
                    "command": "press",
                    "args": [257, 13, 0],
                    "params": {"param1": 257, "param2": 13, "param3": 0},
                },
                event_type="zha_event",
                event="zha_event",
            )
        )
    ]


async def test_unquirked_client_cluster_events(zha_gateway: Gateway) -> None:
    """Test zha_events for OnOff/LevelControl client commands on a non-quirked remote."""

    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/innr-rc-250-0x21086500.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    listener = mock.Mock()
    zha_device.on_all_events(listener)

    # OnOff toggle (command_id=0x02, no args)
    zigpy_dev.packet_received(
        zigpy.types.ZigbeePacket(
            src_ep=1,
            dst_ep=1,
            tsn=1,
            profile_id=zigpy.profiles.zha.PROFILE_ID,
            cluster_id=general.OnOff.cluster_id,
            data=zigpy.types.SerializableBytes(b"\x01\x01\x02"),
        )
    )

    # LevelControl move(move_mode=Up, rate=50) (command_id=0x01)
    zigpy_dev.packet_received(
        zigpy.types.ZigbeePacket(
            src_ep=1,
            dst_ep=1,
            tsn=2,
            profile_id=zigpy.profiles.zha.PROFILE_ID,
            cluster_id=general.LevelControl.cluster_id,
            data=zigpy.types.SerializableBytes(b"\x01\x02\x01\x00\x32"),
        )
    )

    # LevelControl stop (command_id=0x03, no args)
    zigpy_dev.packet_received(
        zigpy.types.ZigbeePacket(
            src_ep=1,
            dst_ep=1,
            tsn=3,
            profile_id=zigpy.profiles.zha.PROFILE_ID,
            cluster_id=general.LevelControl.cluster_id,
            data=zigpy.types.SerializableBytes(b"\x01\x03\x03"),
        )
    )

    device_ieee = zigpy.types.EUI64.convert("ab:cd:ef:12:25:3a:b6:6f")
    assert listener.mock_calls == [
        call(
            ZHAEvent(
                device_ieee=device_ieee,
                unique_id="ab:cd:ef:12:25:3a:b6:6f",
                data={
                    "unique_id": "ab:cd:ef:12:25:3a:b6:6f:1:0x0006_CLIENT",
                    "endpoint_id": 1,
                    "cluster_id": general.OnOff.cluster_id,
                    "command": "attribute_updated",
                    "args": {
                        "attribute_id": 0,
                        "attribute_name": "on_off",
                        "attribute_value": True,
                        "value": True,
                    },
                    "params": {},
                },
                event_type="zha_event",
                event="zha_event",
            )
        ),
        call(
            ZHAEvent(
                device_ieee=device_ieee,
                unique_id="ab:cd:ef:12:25:3a:b6:6f",
                data={
                    "unique_id": "ab:cd:ef:12:25:3a:b6:6f:1:0x0006_CLIENT",
                    "endpoint_id": 1,
                    "cluster_id": general.OnOff.cluster_id,
                    "command": "toggle",
                    "args": [],
                    "params": {},
                },
                event_type="zha_event",
                event="zha_event",
            )
        ),
        call(
            ZHAEvent(
                device_ieee=device_ieee,
                unique_id="ab:cd:ef:12:25:3a:b6:6f",
                data={
                    "unique_id": "ab:cd:ef:12:25:3a:b6:6f:1:0x0008_CLIENT",
                    "endpoint_id": 1,
                    "cluster_id": general.LevelControl.cluster_id,
                    "command": "move",
                    "args": [general.LevelControl.MoveMode.Up, 50],
                    "params": {
                        "move_mode": general.LevelControl.MoveMode.Up,
                        "rate": 50,
                        "options_mask": None,
                        "options_override": None,
                    },
                },
                event_type="zha_event",
                event="zha_event",
            )
        ),
        call(
            ZHAEvent(
                device_ieee=device_ieee,
                unique_id="ab:cd:ef:12:25:3a:b6:6f",
                data={
                    "unique_id": "ab:cd:ef:12:25:3a:b6:6f:1:0x0008_CLIENT",
                    "endpoint_id": 1,
                    "cluster_id": general.LevelControl.cluster_id,
                    "command": "stop",
                    "args": [],
                    "params": {
                        "options_mask": None,
                        "options_override": None,
                    },
                },
                event_type="zha_event",
                event="zha_event",
            )
        ),
    ]


async def test_somrig_events(zha_gateway: Gateway) -> None:
    """Test that Somrig events are handled correctly."""

    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-somrig-shortcut-button-0x01000021.json",
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    listener = mock.Mock()
    zha_device.on_all_events(listener)

    # ShortcutV2Cluster:initial_press(new_position=0)
    zigpy_dev.packet_received(
        zigpy.types.ZigbeePacket(
            src_ep=1,
            dst_ep=1,
            tsn=0,
            profile_id=260,
            cluster_id=64640,
            data=zigpy.types.SerializableBytes(b"\x15|\x11\x0f\x01\x00"),
        )
    )

    assert listener.mock_calls == [
        call(
            ZHAEvent(
                device_ieee=zigpy.types.EUI64.convert("ab:cd:ef:12:6d:e6:02:47"),
                unique_id="ab:cd:ef:12:6d:e6:02:47",
                data={
                    "unique_id": "ab:cd:ef:12:6d:e6:02:47:1:0xfc80_CLIENT",
                    "endpoint_id": 1,
                    "cluster_id": 64640,
                    "command": "initial_press",
                    "args": [0],
                    "params": {"new_position": 0},
                },
                event_type="zha_event",
                event="zha_event",
            )
        )
    ]


async def test_symfonisk_events(
    zha_gateway: Gateway,
) -> None:
    """Test that Symfonisk events are handled correctly."""

    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-symfonisk-sound-remote-gen2-0x00010012.json",
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    listener = mock.Mock()
    zha_device.on_all_events(listener)

    # ShortcutV1Cluster:shortcut_v1_events(shortcut_button=1, shortcut_event=1)
    zigpy_dev.packet_received(
        zigpy.types.ZigbeePacket(
            src_ep=1,
            dst_ep=1,
            tsn=0,
            profile_id=260,
            cluster_id=64639,
            data=zigpy.types.SerializableBytes(b"\x15|\x11\x1f\x01\x01\x01"),
        )
    )

    assert listener.mock_calls == [
        call(
            ZHAEvent(
                device_ieee=zigpy.types.EUI64.convert("ab:cd:ef:12:52:61:2b:43"),
                unique_id="ab:cd:ef:12:52:61:2b:43",
                data={
                    "unique_id": "ab:cd:ef:12:52:61:2b:43:1:0xfc7f_CLIENT",
                    "endpoint_id": 1,
                    "cluster_id": 64639,
                    "command": "shortcut_v1_events",
                    "args": [1, 1],
                    "params": {"shortcut_button": 1, "shortcut_event": 1},
                },
                event_type="zha_event",
                event="zha_event",
            )
        )
    ]


async def test_device_on_remove_callback_failure(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that device.on_remove continues when callback fails."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-sml001-0x43007401.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    failing_callback = mock.Mock(side_effect=Exception("Callback failed"))
    zha_device._on_remove_callbacks.append(failing_callback)

    await zha_device.on_remove()

    assert failing_callback.call_count == 1
    assert "Failed to execute on_remove callback" in caplog.text
    assert "Callback failed" in caplog.text


async def test_device_on_remove_platform_entity_failure(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that device.on_remove continues when platform entity removal fails."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-sml001-0x43007401.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    switch_entity = get_entity(zha_device, platform=Platform.SWITCH)
    with patch.object(
        switch_entity, "on_remove", side_effect=Exception("Entity removal failed")
    ):
        await zha_device.on_remove()

    assert "Failed to remove platform entity" in caplog.text
    assert "Entity removal failed" in caplog.text


async def test_device_on_remove_pending_entity_failure(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that device.on_remove continues when pending entity removal fails."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/philips-sml001-0x43007401.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    update_entity = get_entity(zha_device, platform=Platform.UPDATE)
    zha_device._pending_entities.append(update_entity)

    with patch.object(
        update_entity,
        "on_remove",
        side_effect=Exception("Pending entity removal failed"),
    ):
        await zha_device.on_remove()

    assert "Failed to remove pending entity" in caplog.text
    assert "Pending entity removal failed" in caplog.text


async def test_initial_entity_discovery_does_not_emit_events(
    zha_gateway: Gateway,
) -> None:
    """Test that first device initialization does not emit entity events."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    # Reset to pre-initialization state
    for entity in list(zha_device.platform_entities.values()):
        await zha_device._remove_entity(entity, emit_event=False)
    zha_device._initialized = False

    event_listener = mock.Mock()
    zha_device.on_event(DeviceEntityAddedEvent.event_type, event_listener)

    # First initialization: entities are discovered but no events should fire
    await zha_device.async_initialize(from_cache=True)

    assert len(zha_device.platform_entities) > 0
    assert event_listener.call_count == 0


async def test_reinitialize_emits_events_for_new_entities(
    zha_gateway: Gateway,
) -> None:
    """Test that re-initializing a device emits events for new entities."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    unique_id = "68:0a:e2:ff:fe:8f:fa:33-1-768-start_up_color_temperature"
    entity = zha_device.get_platform_entity(Platform.NUMBER, unique_id)
    await zha_device._remove_entity(entity, emit_event=False)

    event_listener = mock.Mock()
    zha_device.on_event(DeviceEntityAddedEvent.event_type, event_listener)

    # Re-initialize with existing entities: new entity should emit an event
    await zha_device.async_initialize(from_cache=True)

    assert event_listener.call_count == 1
    assert event_listener.call_args[0][0] == DeviceEntityAddedEvent(
        platform=Platform.NUMBER,
        unique_id=unique_id,
    )


async def test_reinitialize_after_on_remove_emits_events(
    zha_gateway: Gateway,
) -> None:
    """Test that re-init after on_remove (all entities cleared) still emits events."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    entity_count = len(zha_device.platform_entities)

    # Simulate a full removal, clearing all entities
    await zha_device.on_remove()
    assert len(zha_device.platform_entities) == 0

    event_listener = mock.Mock()
    zha_device.on_event(DeviceEntityAddedEvent.event_type, event_listener)

    await zha_device.async_initialize(from_cache=True)

    assert len(zha_device.platform_entities) == entity_count
    assert event_listener.call_count == entity_count


async def test_added_entity_state_depends_on_other_new_entity(
    zha_gateway: Gateway,
) -> None:
    """Test that the state of an added entity can be read when its event is emitted."""
    # The default tone, level and strobe selects read their value from the siren
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/frient-a-s-sirzb-112-0x0000e387.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    entities = set(zha_device.platform_entities)
    states = {}

    def read_state(event: DeviceEntityAddedEvent) -> None:
        entity = zha_device.get_platform_entity(event.platform, event.unique_id)
        states[event.platform, event.unique_id] = entity.state

    zha_device.on_event(DeviceEntityAddedEvent.event_type, read_state)

    zha_gateway.device_reinterviewed(zigpy_dev)
    await zha_gateway.async_block_till_done()

    assert states.keys() == entities


async def test_reinitialize_does_not_activate_live_entity_copies(
    zha_gateway: Gateway,
) -> None:
    """Test that re-initializing a live device does not duplicate its listeners."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-on-off-switch.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    entities = dict(zha_device.platform_entities)

    listener = mock.Mock()
    zha_device.on_all_events(listener)

    async def initialize_and_receive(*args: Any, **kwargs: Any) -> None:
        # A sleepy remote becoming available again: it keeps sending commands
        # while its attributes are read
        zigpy_dev.packet_received(
            zigpy.types.ZigbeePacket(
                src_ep=1,
                dst_ep=1,
                tsn=1,
                profile_id=zigpy.profiles.zha.PROFILE_ID,
                cluster_id=general.OnOff.cluster_id,
                data=zigpy.types.SerializableBytes(b"\x01\x01\x01"),
            )
        )
        await initialize_cluster_configs(*args, **kwargs)

    with patch(
        "zha.zigbee.device.initialize_cluster_configs",
        side_effect=initialize_and_receive,
    ) as mock_initialize:
        await zha_device.async_initialize(from_cache=False)

    assert mock_initialize.call_count == 1

    # The command emits a single zha_event
    on_events = [
        mock_call.args[0]
        for mock_call in listener.mock_calls
        if isinstance(mock_call.args[0], ZHAEvent)
        and mock_call.args[0].data.get("command") == "on"
    ]
    assert len(on_events) == 1

    # The live entities were kept rather than replaced by new copies
    assert zha_device.platform_entities.keys() == entities.keys()
    assert all(
        zha_device.platform_entities[key] is entity for key, entity in entities.items()
    )


async def test_reinitialize_does_not_activate_live_entity_copies_renamed_by_quirk(
    zha_gateway: Gateway,
) -> None:
    """Test that re-initializing skips copies of entities whose ID a quirk changed."""
    registry = DeviceRegistry()
    (
        QuirkBuilder("CentraLite", "3405-L")
        .change_entity_metadata(
            function=lambda entity: isinstance(entity, LQISensor),
            new_unique_id="custom_lqi_unique_id",
        )
        .add_to_registry(registry)
    )
    zigpy_dev = registry.resolve(
        await zigpy_device_from_json(
            zha_gateway.application_controller,
            "tests/data/devices/centralite-3405-l-0x10025310.json",
        )
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    entities = dict(zha_device.platform_entities)
    assert (Platform.SENSOR, "custom_lqi_unique_id") in entities

    pending_during_reads: list[PlatformEntity] = []

    async def initialize_and_capture(*args: Any, **kwargs: Any) -> None:
        pending_during_reads.extend(zha_device._pending_entities)
        await initialize_cluster_configs(*args, **kwargs)

    with patch(
        "zha.zigbee.device.initialize_cluster_configs",
        side_effect=initialize_and_capture,
    ):
        await zha_device.async_initialize(from_cache=False)

    # No copy of a live entity was activated, the renamed one included
    assert pending_during_reads == []
    assert zha_device.platform_entities.keys() == entities.keys()
    assert all(
        zha_device.platform_entities[key] is entity for key, entity in entities.items()
    )


async def test_remove_entity_no_event(zha_gateway: Gateway) -> None:
    """Test that _remove_entity with emit_event=False does not emit."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    event_listener = mock.Mock()
    zha_device.on_event(DeviceEntityRemovedEvent.event_type, event_listener)

    existing_entity = next(iter(zha_device.platform_entities.values()))
    await zha_device._remove_entity(existing_entity, emit_event=False)

    assert event_listener.call_count == 0


async def test_entity_recomputation(zha_gateway: Gateway) -> None:
    """Test entity recomputation."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    event_listener = mock.Mock()
    zha_device.on_all_events(event_listener)

    entities1 = set(zha_device.platform_entities.values())

    # We lose track of the color temperature
    zha_device._zigpy_device.endpoints[1].light_color.add_unsupported_attribute(
        Color.AttributeDefs.start_up_color_temperature.id
    )
    await zha_device.recompute_entities()

    entities2 = set(zha_device.platform_entities.values())
    assert entities2 - entities1 == set()
    assert len(entities1 - entities2) == 1
    assert (
        list(entities1 - entities2)[0].unique_id
        == "68:0a:e2:ff:fe:8f:fa:33-1-768-start_up_color_temperature"
    )
    assert event_listener.mock_calls == [
        call(
            DeviceEntityRemovedEvent(
                platform=Platform.NUMBER,
                unique_id="68:0a:e2:ff:fe:8f:fa:33-1-768-start_up_color_temperature",
                remove=True,
            )
        )
    ]

    event_listener.reset_mock()

    # We add it back by writing a value, which clears the unsupported flag
    zha_device._zigpy_device.endpoints[1].light_color.update_attribute(
        Color.AttributeDefs.start_up_color_temperature.id, 250
    )
    await zha_device.recompute_entities()

    entities3 = set(zha_device.platform_entities.values())
    assert (
        list(entities3 - entities2)[0].unique_id
        == "68:0a:e2:ff:fe:8f:fa:33-1-768-start_up_color_temperature"
    )
    assert {e.unique_id for e in entities1} == {e.unique_id for e in entities3}

    assert event_listener.mock_calls == [
        call(
            DeviceEntityAddedEvent(
                platform=Platform.NUMBER,
                unique_id="68:0a:e2:ff:fe:8f:fa:33-1-768-start_up_color_temperature",
            )
        )
    ]


async def test_add_entity_duplicate(zha_gateway: Gateway) -> None:
    """Test that adding a duplicate entity raises an error."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    existing_entity = next(iter(zha_device.platform_entities.values()))

    with pytest.raises(ValueError, match="unique ID already taken"):
        zha_device._add_entity(existing_entity)


async def test_remove_entity_nonexistent(zha_gateway: Gateway) -> None:
    """Test that removing a nonexistent entity raises an error."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/ikea-of-sweden-tradfri-bulb-gu10-ws-400lm-0x23095631.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    existing_entity = next(iter(zha_device.platform_entities.values()))
    await zha_device._remove_entity(existing_entity)

    with pytest.raises(ValueError, match="unique ID not found"):
        await zha_device._remove_entity(existing_entity)


async def test_gateway_reconfigure_with_swap(
    zha_gateway: Gateway,
) -> None:
    """Test gateway.async_reinterview_device rebuilds when reinterview swaps."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.status.name == "INITIALIZED"
    assert len(zha_device.platform_entities) > 0

    # Create a group containing this device so we can verify that group
    # subscriptions are refreshed after the reinterview rebuild.
    zha_group = await zha_gateway.async_create_zigpy_group("Test Group", members=None)
    await zha_gateway.async_block_till_done()
    assert zha_group is not None

    # The device's endpoint has no `Groups` cluster, so it cannot join a group
    # itself, and the mock endpoint.request doesn't add it to the zigpy group
    # either, so add it manually.
    zha_group.zigpy_group.add_member(zigpy_dev.endpoints[3], suppress_event=True)

    # Register a mock group entity so the group subscribes to member entities.
    mock_group_entity = mock.MagicMock()
    mock_group_entity.PLATFORM = Platform.SWITCH
    mock_group_entity.unique_id = "mock_group_switch"
    zha_group.register_group_entity(mock_group_entity)

    new_zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        endpoints={
            3: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
        manufacturer="NewManufacturer",
        model="NewModel",
    )

    async def fake_reinterview():
        # Simulate the end result of a successful zigpy reinterview.
        zha_gateway.application_controller.devices[zigpy_dev.ieee] = new_zigpy_dev
        zha_group.zigpy_group.add_member(
            new_zigpy_dev.endpoints[3], suppress_event=True
        )
        zha_gateway.device_reinterviewed(new_zigpy_dev)

    with (
        patch.object(zigpy_dev, "reinterview", side_effect=fake_reinterview),
        patch.object(zha_device, "emit_reconfigure_done") as mock_emit,
    ):
        await zha_gateway.async_reinterview_device(zigpy_dev.ieee)
        await zha_gateway.async_block_till_done()
        # On swap, the rebuild path emits reconfigure_done exactly once via
        # async_configure() — async_reinterview_device does not emit itself.
        assert mock_emit.call_count == 1

    await zha_gateway.async_block_till_done()

    assert zha_device.device is new_zigpy_dev
    assert zha_device.manufacturer == "NewManufacturer"
    assert zha_device.model == "NewModel"
    assert zha_device.status.name == "INITIALIZED"
    assert len(zha_device.endpoints) > 0
    assert len(zha_device.platform_entities) > 0

    # Verify the group is subscribed to the NEW entity, not the old one.
    # Cause a real state change on the new entity and check the group got it.
    new_switch = get_entity(zha_device, platform=Platform.SWITCH)
    mock_group_entity.debounced_update.reset_mock()
    new_switch._cluster.update_attribute(
        general.OnOff.AttributeDefs.on_off.id, zigpy.types.Bool.true
    )
    new_switch.maybe_emit_state_changed_event()
    assert mock_group_entity.debounced_update.called


async def test_gateway_reconfigure_no_swap(
    zha_gateway: Gateway,
) -> None:
    """Test gateway.async_reinterview_device does normal configure when no swap."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    old_zigpy_dev = zha_device.device
    old_entities = dict(zha_device.platform_entities)

    with (
        patch.object(zigpy_dev, "reinterview", new_callable=AsyncMock),
        patch.object(zha_device, "emit_reconfigure_done") as mock_emit,
    ):
        await zha_gateway.async_reinterview_device(zigpy_dev.ieee)
        # No swap → emit reconfigure_done so the HA frontend unsticks.
        assert mock_emit.call_count == 1

    assert zha_device.device is old_zigpy_dev
    assert zha_device.platform_entities == old_entities


async def test_remove_entity_drops_mapping_on_on_remove_failure(
    zha_gateway: Gateway,
) -> None:
    """Regression test: `on_remove()` failure must not leave a zombie entry.

    If `_remove_entity` left the entity in `_platform_entities` after
    `on_remove()` raised, a re-interview rediscovering the same unique_id
    would silently drop the replacement and the stale entity would shadow
    it indefinitely.
    """
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    entity = next(iter(zha_device.platform_entities.values()))
    key = (entity.PLATFORM, entity.unique_id)
    assert key in zha_device._platform_entities

    with (
        patch.object(entity, "on_remove", side_effect=Exception("boom")),
        pytest.raises(Exception, match="boom"),
    ):
        await zha_device._remove_entity(entity)

    assert key not in zha_device._platform_entities


async def test_gateway_reconfigure_with_swap_rebuild_failure(
    zha_gateway: Gateway,
) -> None:
    """Test that a rebuild failure unsticks the frontend without lying.

    On configure/initialize failure after a swap, `async_configure()` doesn't
    reach its own `emit_reconfigure_done`, so the gateway emits explicitly to
    unstick the HA reconfigure dialog.  The `DeviceFullInitEvent(CONFIGURED)`
    is suppressed because entities are partial — reporting CONFIGURED would
    mislead the frontend's pairing-status display.
    """
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    new_zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        endpoints={
            3: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_gateway.application_controller.devices[zigpy_dev.ieee] = new_zigpy_dev

    full_init_listener = mock.Mock()
    zha_gateway.on_event("device_fully_initialized", full_init_listener)

    with (
        patch.object(
            Device,
            "async_configure",
            side_effect=Exception("configure failed"),
        ),
        patch.object(zha_device, "emit_reconfigure_done") as mock_emit,
    ):
        zha_gateway.application_controller.listener_event(
            "device_reinterviewed", new_zigpy_dev
        )
        await zha_gateway.async_block_till_done()

    # Reconfigure-done emit MUST fire to unstick the HA dialog.
    assert mock_emit.call_count == 1
    # FullInit must NOT fire — entities are partial after a failed rebuild.
    assert full_init_listener.call_count == 0


async def test_gateway_reconfigure_with_swap_initialize_failure(
    zha_gateway: Gateway,
) -> None:
    """Test that a configure-success + initialize-failure doesn't double-emit.

    `async_configure()` emits `reconfigure_done` internally on success.  If
    `async_initialize()` then raises, the gateway must NOT emit a second
    `reconfigure_done`.
    """
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    new_zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        endpoints={
            3: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_gateway.application_controller.devices[zigpy_dev.ieee] = new_zigpy_dev

    full_init_listener = mock.Mock()
    zha_gateway.on_event("device_fully_initialized", full_init_listener)

    with (
        patch.object(
            Device,
            "async_initialize",
            side_effect=Exception("initialize failed"),
        ),
        patch.object(
            zha_device, "emit_reconfigure_done", wraps=zha_device.emit_reconfigure_done
        ) as mock_emit,
    ):
        zha_gateway.application_controller.listener_event(
            "device_reinterviewed", new_zigpy_dev
        )
        await zha_gateway.async_block_till_done()

    # `async_configure()` succeeded and emitted `reconfigure_done` once.
    # The gateway must NOT emit a second time on the initialize failure.
    assert mock_emit.call_count == 1
    # FullInit must NOT fire — entities are partial.
    assert full_init_listener.call_count == 0


async def test_gateway_reconfigure_reinterview_raises_still_emits(
    zha_gateway: Gateway,
) -> None:
    """Test that a `reinterview()` exception still emits reconfigure_done.

    Without the `finally`, an exception left the HA frontend stuck on
    "reconfiguring" indefinitely.
    """
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    with (
        patch.object(
            zigpy_dev,
            "reinterview",
            side_effect=ZigbeeException("reinterview failed"),
        ),
        patch.object(zha_device, "emit_reconfigure_done") as mock_emit,
        pytest.raises(ZigbeeException),
    ):
        await zha_gateway.async_reinterview_device(zigpy_dev.ieee)

    assert mock_emit.call_count == 1


async def test_gateway_device_reinterviewed_ota_path(
    zha_gateway: Gateway,
) -> None:
    """Test that the gateway handles device_reinterviewed from OTA/zigpy."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert zha_device.status.name == "INITIALIZED"
    assert len(zha_device.platform_entities) > 0

    new_zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        endpoints={
            3: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
        manufacturer="OTAManufacturer",
        model="OTAModel",
    )
    zha_gateway.application_controller.devices[zigpy_dev.ieee] = new_zigpy_dev

    # Simulate zigpy firing device_reinterviewed (e.g. after OTA)
    zha_gateway.application_controller.listener_event(
        "device_reinterviewed", new_zigpy_dev
    )
    await zha_gateway.async_block_till_done()

    assert zha_device.device is new_zigpy_dev
    assert zha_device.manufacturer == "OTAManufacturer"
    assert zha_device.model == "OTAModel"
    assert zha_device.status.name == "INITIALIZED"
    assert len(zha_device.platform_entities) > 0


async def test_device_reinterviewed_cancels_pending_init_task(
    zha_gateway: Gateway,
) -> None:
    """Test that device_reinterviewed cancels an in-flight init task for the device."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    pending_task = mock.MagicMock()
    zha_gateway._device_init_tasks[zigpy_dev.ieee] = pending_task

    zha_gateway.device_reinterviewed(zigpy_dev)
    await zha_gateway.async_block_till_done()

    pending_task.cancel.assert_called_once()
    assert zha_device.device is zigpy_dev


async def test_device_reinterviewed_unknown_device(
    zha_gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that device_reinterviewed logs a warning for an unknown device."""
    unknown_zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        endpoints={
            1: {
                SIG_EP_INPUT: [general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
        ieee="11:22:33:44:55:66:77:88",
    )

    with caplog.at_level(logging.WARNING):
        zha_gateway.application_controller.listener_event(
            "device_reinterviewed", unknown_zigpy_dev
        )
        await zha_gateway.async_block_till_done()

    assert "not found in ZHA" in caplog.text


async def test_device_reinterviewed_configure_failure(
    zha_gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that a configure failure during reinterview is logged but not raised."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    new_zigpy_dev = create_mock_zigpy_device(
        zha_gateway,
        endpoints={
            3: {
                SIG_EP_INPUT: [general.OnOff.cluster_id, general.Basic.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zigpy.profiles.zha.DeviceType.ON_OFF_SWITCH,
                SIG_EP_PROFILE: zigpy.profiles.zha.PROFILE_ID,
            }
        },
    )
    zha_gateway.application_controller.devices[zigpy_dev.ieee] = new_zigpy_dev

    with (
        patch.object(
            zha_device,
            "async_configure",
            side_effect=Exception("configure failed"),
        ),
        caplog.at_level(logging.WARNING),
    ):
        zha_gateway.application_controller.listener_event(
            "device_reinterviewed", new_zigpy_dev
        )
        await zha_gateway.async_block_till_done()

    assert "Failed to configure/initialize device" in caplog.text


async def test_custom_configuration_failure_on_join(
    zha_gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that a device still joins if the custom configuration of its quirk fails."""
    # The quirk reads attributes of the Basic cluster as its custom configuration
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/tz3000-a37eix1s-ts0004.json",
    )
    zigpy_dev.endpoints[1].basic.read_attributes.side_effect = TimeoutError()

    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    assert "Failed to apply the custom configuration of the quirk" in caplog.text
    assert zigpy_dev.endpoints[1].on_off.bind.await_count == 1
    assert (Platform.LIGHT, f"{zigpy_dev.ieee}-1") in zha_device.platform_entities


async def test_custom_configuration_failure_on_reconfigure(
    zha_gateway: Gateway,
) -> None:
    """Test that a device keeps its entities if the custom configuration fails."""
    zigpy_dev = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/tz3000-a37eix1s-ts0004.json",
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)
    entities = set(zha_device.platform_entities)
    assert entities

    # The entities are removed before the device is configured again
    zigpy_dev.endpoints[1].basic.read_attributes.side_effect = TimeoutError()
    zha_gateway.device_reinterviewed(zigpy_dev)
    await zha_gateway.async_block_till_done()

    assert set(zha_device.platform_entities) == entities


async def test_async_reinterview_device_unknown_ieee(
    zha_gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that async_reinterview_device warns when the ZHA device is unknown."""
    unknown_ieee = zigpy.types.EUI64.convert("11:22:33:44:55:66:77:88")

    with caplog.at_level(logging.WARNING):
        await zha_gateway.async_reinterview_device(unknown_ieee)

    assert "not found for reinterview" in caplog.text


async def test_async_reinterview_device_active_coordinator(
    zha_gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that async_reinterview_device skips the active coordinator."""
    zigpy_dev = zigpy_device(zha_gateway, with_basic_cluster=True)
    zha_device = await join_zigpy_device(zha_gateway, zigpy_dev)

    with (
        patch.object(
            type(zha_device),
            "is_active_coordinator",
            new_callable=mock.PropertyMock,
            return_value=True,
        ),
        patch.object(
            zigpy_dev, "reinterview", new_callable=AsyncMock
        ) as mock_reinterview,
        caplog.at_level(logging.DEBUG),
    ):
        await zha_gateway.async_reinterview_device(zigpy_dev.ieee)

    assert "Skipping reinterview for active coordinator" in caplog.text
    mock_reinterview.assert_not_called()
