"""Test zha alarm control panel."""

import asyncio
from collections.abc import AsyncGenerator
import contextlib
import gc
import logging
from unittest.mock import AsyncMock, call, patch, sentinel

import pytest
from zigpy.device import ZigbeeDevice
from zigpy.exceptions import DeliveryError
from zigpy.zcl.clusters import security
import zigpy.zcl.foundation as zcl_f

from tests.common import join_zigpy_device, zigpy_device_from_json
from zha.application import Platform
from zha.application.gateway import Gateway
from zha.application.helpers import ZHAData
from zha.application.platforms.alarm_control_panel import (
    ALARM_STATE_TO_PANEL_STATUS,
    AlarmControlPanel,
)
from zha.application.platforms.alarm_control_panel.const import (
    IAS_ACE_STATE_MAP,
    AlarmState,
)
from zha.zigbee.device import Device

_LOGGER = logging.getLogger(__name__)


@pytest.mark.parametrize("error", [DeliveryError("asleep"), TimeoutError()])
async def test_alarm_control_panel_asleep(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Test that failing to reach a sleeping keypad is not logged as an error."""
    zigpy_device: ZigbeeDevice = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/frient-a-s-kepzb-110-0x00020005.json",
    )
    zha_device: Device = await join_zigpy_device(zha_gateway, zigpy_device)
    alarm_entity = zha_device.get_entity(Platform.ALARM_CONTROL_PANEL)

    with patch(
        "zigpy.zcl.clusters.security.IasAce.client_command",
        new=AsyncMock(side_effect=error),
    ) as client_command:
        await alarm_entity.async_alarm_arm_away("4321")
        await zha_gateway.async_block_till_done()

    assert client_command.await_count == 2
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_AWAY

    # asyncio logs the exceptions nobody retrieved when it destroys the tasks
    gc.collect()
    assert "never retrieved" not in caplog.text
    assert "Failed to send arm_response" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_alarm_control_panel_default_response_first(zha_gateway: Gateway) -> None:
    """Test that the default response is not held up by the replies of the panel."""
    zigpy_device: ZigbeeDevice = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/frient-a-s-kepzb-110-0x00020005.json",
    )
    await join_zigpy_device(zha_gateway, zigpy_device)
    cluster = zigpy_device.endpoints[44].out_clusters[security.IasAce.cluster_id]
    arm = security.IasAce.ServerCommandDefs.arm

    with patch.object(zigpy_device, "request", new=AsyncMock()) as request:
        cluster.handle_message(
            zcl_f.ZCLHeader.cluster(
                tsn=0x42,
                command_id=arm.id,
                direction=zcl_f.Direction.Client_to_Server,
            ),
            arm.schema(security.IasAce.ArmMode.Arm_All_Zones, "4321", 0),
        )
        await zha_gateway.async_block_till_done()

    headers = [
        zcl_f.ZCLHeader.deserialize(c.kwargs["data"])[0] for c in request.mock_calls
    ]
    assert [(h.frame_control.is_cluster, h.command_id) for h in headers] == [
        (False, zcl_f.GeneralCommand.Default_Response),
        (True, security.IasAce.ClientCommandDefs.arm_response.id),
        (True, security.IasAce.ClientCommandDefs.panel_status_changed.id),
    ]


@patch(
    "zigpy.zcl.clusters.security.IasAce.client_command",
    new=AsyncMock(return_value=[sentinel.data, zcl_f.Status.SUCCESS]),
)
async def test_alarm_control_panel(
    zha_gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test zhaws alarm control panel platform."""
    zigpy_device: ZigbeeDevice = await zigpy_device_from_json(
        zha_gateway.application_controller,
        "tests/data/devices/frient-a-s-kepzb-110-0x00020005.json",
    )
    zha_device: Device = await join_zigpy_device(zha_gateway, zigpy_device)
    cluster: security.IasAce = zigpy_device.endpoints[44].out_clusters[
        security.IasAce.cluster_id
    ]
    alarm_entity: AlarmControlPanel = zha_device.platform_entities.get(
        (
            Platform.ALARM_CONTROL_PANEL,
            f"{zigpy_device.ieee}-44-{security.IasAce.cluster_id}",
        )
    )
    assert alarm_entity is not None
    assert isinstance(alarm_entity, AlarmControlPanel)

    # test that the state is STATE_ALARM_DISARMED
    assert alarm_entity.state.alarm_state == AlarmState.DISARMED

    # arm_away
    cluster.client_command.reset_mock()
    await alarm_entity.async_alarm_arm_away("4321")
    await zha_gateway.async_block_till_done()
    assert cluster.client_command.call_count == 2
    assert cluster.client_command.await_count == 2
    assert cluster.client_command.call_args == call(
        4,
        security.IasAce.PanelStatus.Armed_Away,
        0,
        security.IasAce.AudibleNotification.Default_Sound,
        security.IasAce.AlarmStatus.No_Alarm,
    )
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_AWAY  # type: ignore[comparison-overlap]

    # disarm
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # trip alarm from faulty code entry. First we need to arm away
    cluster.client_command.reset_mock()
    await alarm_entity.async_alarm_arm_away("4321")
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_AWAY
    cluster.client_command.reset_mock()

    # now simulate a faulty code entry sequence
    await alarm_entity.async_alarm_disarm("0000")
    await alarm_entity.async_alarm_disarm("0000")
    await alarm_entity.async_alarm_disarm("0000")
    await zha_gateway.async_block_till_done()

    assert alarm_entity.state.alarm_state == AlarmState.TRIGGERED
    assert cluster.client_command.call_count == 6
    assert cluster.client_command.await_count == 6
    assert cluster.client_command.call_args == call(
        4,
        security.IasAce.PanelStatus.In_Alarm,
        0,
        security.IasAce.AudibleNotification.Default_Sound,
        security.IasAce.AlarmStatus.Emergency,
    )

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # arm_home
    await alarm_entity.async_alarm_arm_home("4321")
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_HOME
    assert cluster.client_command.call_count == 2
    assert cluster.client_command.await_count == 2
    assert cluster.client_command.call_args == call(
        4,
        security.IasAce.PanelStatus.Armed_Stay,
        0,
        security.IasAce.AudibleNotification.Default_Sound,
        security.IasAce.AlarmStatus.No_Alarm,
    )

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # arm_night
    await alarm_entity.async_alarm_arm_night("4321")
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_NIGHT
    assert cluster.client_command.call_count == 2
    assert cluster.client_command.await_count == 2
    assert cluster.client_command.call_args == call(
        4,
        security.IasAce.PanelStatus.Armed_Night,
        0,
        security.IasAce.AudibleNotification.Default_Sound,
        security.IasAce.AlarmStatus.No_Alarm,
    )

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # arm from panel
    cluster.listener_event(
        "cluster_command", 1, 0, [security.IasAce.ArmMode.Arm_All_Zones, "", 0]
    )
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_AWAY

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # arm day home only from panel
    cluster.listener_event(
        "cluster_command", 1, 0, [security.IasAce.ArmMode.Arm_Day_Home_Only, "", 0]
    )
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_HOME

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # arm night sleep only from panel
    cluster.listener_event(
        "cluster_command", 1, 0, [security.IasAce.ArmMode.Arm_Night_Sleep_Only, "", 0]
    )
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_NIGHT

    # panel asks for the current status
    cluster.client_command.reset_mock()
    cluster.listener_event("cluster_command", 1, 7, [])
    await zha_gateway.async_block_till_done()
    assert cluster.client_command.mock_calls == [
        call(
            5,
            security.IasAce.PanelStatus.Armed_Night,
            0,
            security.IasAce.AudibleNotification.Default_Sound,
            security.IasAce.AlarmStatus.No_Alarm,
        )
    ]
    assert cluster.client_command.await_count == 1
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_NIGHT

    # disarm from panel with bad code
    cluster.listener_event(
        "cluster_command", 1, 0, [security.IasAce.ArmMode.Disarm, "", 0]
    )
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.ARMED_NIGHT

    # disarm from panel with bad code for 2nd time still armed
    cluster.listener_event(
        "cluster_command", 1, 0, [security.IasAce.ArmMode.Disarm, "", 0]
    )
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.TRIGGERED

    # disarm from panel with good code
    cluster.listener_event(
        "cluster_command", 1, 0, [security.IasAce.ArmMode.Disarm, "4321", 0]
    )
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.DISARMED

    # disarm when already disarmed
    cluster.listener_event(
        "cluster_command", 1, 0, [security.IasAce.ArmMode.Disarm, "4321", 0]
    )
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.DISARMED
    assert "IAS ACE already disarmed" in caplog.text

    # panic from panel
    cluster.listener_event("cluster_command", 1, 4, [])
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.TRIGGERED

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # fire from panel
    cluster.listener_event("cluster_command", 1, 3, [])
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.TRIGGERED

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)

    # emergency from panel
    cluster.listener_event("cluster_command", 1, 2, [])
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.TRIGGERED

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)
    assert alarm_entity.state.alarm_state == AlarmState.DISARMED

    await alarm_entity.async_alarm_trigger()
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.TRIGGERED

    # reset the panel
    await reset_alarm_panel(zha_gateway, cluster, alarm_entity)
    assert alarm_entity.state.alarm_state == AlarmState.DISARMED

    alarm_entity.code_required_arm_actions = True
    await alarm_entity.async_alarm_arm_away()
    await zha_gateway.async_block_till_done()
    assert alarm_entity.state.alarm_state == AlarmState.DISARMED
    assert "Invalid code supplied to IAS ACE" in caplog.text


async def reset_alarm_panel(
    zha_gateway: Gateway,
    cluster: security.IasAce,
    entity: AlarmControlPanel,
) -> None:
    """Reset the state of the alarm panel."""
    cluster.client_command.reset_mock()
    await entity.async_alarm_disarm("4321")
    await zha_gateway.async_block_till_done()
    assert entity.state.alarm_state == AlarmState.DISARMED
    assert cluster.client_command.call_count == 2
    assert cluster.client_command.await_count == 2
    assert cluster.client_command.call_args == call(
        4,
        security.IasAce.PanelStatus.Panel_Disarmed,
        0,
        security.IasAce.AudibleNotification.Default_Sound,
        security.IasAce.AlarmStatus.No_Alarm,
    )
    cluster.client_command.reset_mock()


KEYPAD_JSON = "tests/data/devices/frient-a-s-kepzb-110-0x00020005.json"


@contextlib.asynccontextmanager
async def _gateway(zha_data: ZHAData, app) -> AsyncGenerator[Gateway]:
    """Start a gateway on an existing zigpy application, then shut it down."""
    with (
        patch("bellows.zigbee.application.ControllerApplication.new", return_value=app),
        patch("bellows.zigbee.application.ControllerApplication", return_value=app),
    ):
        gateway = await Gateway.async_from_config(zha_data)
        await gateway.async_initialize()
        await gateway.async_block_till_done()
        await gateway.async_initialize_devices_and_entities()
    try:
        yield gateway
    finally:
        await gateway.async_block_till_done()
        await gateway.shutdown()
        await asyncio.sleep(0)


def _get_alarm_entity(
    zha_device: Device, zigpy_device: ZigbeeDevice
) -> AlarmControlPanel:
    return zha_device.platform_entities[
        (
            Platform.ALARM_CONTROL_PANEL,
            f"{zigpy_device.ieee}-44-{security.IasAce.cluster_id}",
        )
    ]


@patch(
    "zigpy.zcl.clusters.security.IasAce.client_command",
    new=AsyncMock(return_value=[sentinel.data, zcl_f.Status.SUCCESS]),
)
async def test_alarm_control_panel_armed_state_survives_restart(
    zha_data: ZHAData,
    zigpy_app_controller,
) -> None:
    """An armed panel must not come back disarmed after a ZHA restart."""
    async with _gateway(zha_data, zigpy_app_controller) as zha_gateway:
        zigpy_device = await zigpy_device_from_json(
            zha_gateway.application_controller, KEYPAD_JSON
        )
        zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
        entity = _get_alarm_entity(zha_device, zigpy_device)
        await entity.async_alarm_arm_away("4321")
        await zha_gateway.async_block_till_done()
        assert entity.state.alarm_state == AlarmState.ARMED_AWAY
        armed_state = entity.state.alarm_state

    # Restart: a new gateway on the same zigpy application builds new zha devices and
    # entities, as after a restart.
    async with _gateway(zha_data, zigpy_app_controller) as zha_gateway:
        zha_device = zha_gateway.get_device(zigpy_device.ieee)
        entity = _get_alarm_entity(zha_device, zigpy_device)

        # Nothing outside the zha entity holds the panel state
        assert entity.state.alarm_state == AlarmState.DISARMED

        # The consumer (Home Assistant) hands the last known state back after a
        # restart, as it does for locks, selects, lights and covers.
        entity.restore_external_state_attributes(state=armed_state)
        assert entity.state.alarm_state == AlarmState.ARMED_AWAY

        # The keypad asking for the panel status gets the restored state, too.
        cluster = zigpy_device.endpoints[44].out_clusters[security.IasAce.cluster_id]
        cluster.client_command.reset_mock()
        cluster.listener_event("cluster_command", 7, 0x07, [])
        await zha_gateway.async_block_till_done()
        assert cluster.client_command.call_args.args[1] == (
            security.IasAce.PanelStatus.Armed_Away
        )


async def test_alarm_control_panel_restore_ignores_unknown_states(
    zha_gateway: Gateway,
) -> None:
    """Restore maps states to panel statuses; others leave the panel untouched."""
    zigpy_device = await zigpy_device_from_json(
        zha_gateway.application_controller, KEYPAD_JSON
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    entity = _get_alarm_entity(zha_device, zigpy_device)

    entity.restore_external_state_attributes(state=AlarmState.TRIGGERED)
    assert entity.state.alarm_state == AlarmState.TRIGGERED
    assert entity.alarm_status == security.IasAce.AlarmStatus.Emergency

    for state in (
        "unavailable",
        "unknown",
        AlarmState.ARMING,
        AlarmState.PENDING,
        None,
    ):
        entity.restore_external_state_attributes(state=state)
        assert entity.state.alarm_state == AlarmState.TRIGGERED

    # Every restorable state round-trips through the panel status it restores
    for alarm_state, panel_status in ALARM_STATE_TO_PANEL_STATUS.items():
        assert IAS_ACE_STATE_MAP[panel_status] == alarm_state

    # A known alarm cause is kept when the triggered state is restored again
    entity.alarm_status = security.IasAce.AlarmStatus.Fire
    entity.restore_external_state_attributes(state=AlarmState.TRIGGERED)
    assert entity.alarm_status == security.IasAce.AlarmStatus.Fire

    # Restoring an armed or disarmed state clears the alarm status
    entity.restore_external_state_attributes(state=AlarmState.ARMED_AWAY)
    assert entity.state.alarm_state == AlarmState.ARMED_AWAY
    assert entity.alarm_status == security.IasAce.AlarmStatus.No_Alarm
