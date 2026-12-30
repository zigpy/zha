"""Cluster configurations shared by the entities of a cluster.

The configurations of all entities on a cluster are merged and the tightest reporting
wins, so entities on the same cluster have to share theirs: relaxing a single copy
would have no effect.
"""

from __future__ import annotations

from typing import Final

from zigpy.zcl import ReportingConfig
from zigpy.zcl.clusters.general import LevelControl, OnOff
from zigpy.zcl.clusters.hvac import Thermostat
from zigpy.zcl.clusters.lighting import Color
from zigpy.zcl.clusters.measurement import OccupancySensing

from zha.application.platforms import AttrConfig, ClusterConfig

THERMOSTAT_CLUSTER_CONFIG: Final = ClusterConfig(
    bind=True,
    attributes={
        Thermostat.AttributeDefs.local_temperature: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=25
            ),
        ),
        Thermostat.AttributeDefs.occupied_cooling_setpoint: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=25
            ),
        ),
        Thermostat.AttributeDefs.occupied_heating_setpoint: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=25
            ),
        ),
        Thermostat.AttributeDefs.unoccupied_cooling_setpoint: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=25
            ),
        ),
        Thermostat.AttributeDefs.unoccupied_heating_setpoint: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=25
            ),
        ),
        Thermostat.AttributeDefs.running_mode: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=1
            ),
        ),
        Thermostat.AttributeDefs.running_state: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=1
            ),
        ),
        Thermostat.AttributeDefs.system_mode: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=1
            ),
        ),
        Thermostat.AttributeDefs.occupancy: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=1
            ),
        ),
        Thermostat.AttributeDefs.pi_cooling_demand: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=5
            ),
        ),
        Thermostat.AttributeDefs.pi_heating_demand: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=5
            ),
        ),
        Thermostat.AttributeDefs.abs_min_heat_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.abs_max_heat_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.abs_min_cool_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.abs_max_cool_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.ctrl_sequence_of_oper: AttrConfig(
            read_on_startup=True,
        ),
        Thermostat.AttributeDefs.max_cool_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.max_heat_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.min_cool_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.min_heat_setpoint_limit: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.local_temperature_calibration: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.setpoint_change_source: AttrConfig(
            read_on_startup=False,
        ),
        Thermostat.AttributeDefs.setpoint_change_source_timestamp: AttrConfig(
            read_on_startup=False,
        ),
    },
)

ON_OFF_CLUSTER_CONFIG: Final = ClusterConfig(
    bind=True,
    attributes={
        OnOff.AttributeDefs.on_off: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=0, max_interval=900, reportable_change=1
            ),
        ),
        OnOff.AttributeDefs.start_up_on_off: AttrConfig(
            read_on_startup=False,
        ),
    },
)

LEVEL_CONTROL_CLUSTER_CONFIG: Final = ClusterConfig(
    bind=True,
    attributes={
        LevelControl.AttributeDefs.current_level: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=1, max_interval=900, reportable_change=1
            ),
        ),
        LevelControl.AttributeDefs.on_off_transition_time: AttrConfig(
            read_on_startup=False,
        ),
        LevelControl.AttributeDefs.on_level: AttrConfig(
            read_on_startup=False,
        ),
        LevelControl.AttributeDefs.on_transition_time: AttrConfig(
            read_on_startup=False,
        ),
        LevelControl.AttributeDefs.off_transition_time: AttrConfig(
            read_on_startup=False,
        ),
        LevelControl.AttributeDefs.default_move_rate: AttrConfig(
            read_on_startup=False,
        ),
        LevelControl.AttributeDefs.start_up_current_level: AttrConfig(
            read_on_startup=False,
        ),
    },
)

COLOR_CLUSTER_CONFIG: Final = ClusterConfig(
    bind=True,
    attributes={
        Color.AttributeDefs.current_x: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=1
            ),
        ),
        Color.AttributeDefs.current_y: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=1
            ),
        ),
        Color.AttributeDefs.color_temperature: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=30, max_interval=900, reportable_change=1
            ),
        ),
        Color.AttributeDefs.color_mode: AttrConfig(
            read_on_startup=True,
        ),
        Color.AttributeDefs.color_temp_physical_min: AttrConfig(
            read_on_startup=False,
        ),
        Color.AttributeDefs.color_temp_physical_max: AttrConfig(
            read_on_startup=False,
        ),
        Color.AttributeDefs.color_capabilities: AttrConfig(
            read_on_startup=False,
        ),
        Color.AttributeDefs.color_loop_active: AttrConfig(
            read_on_startup=True,
        ),
        Color.AttributeDefs.start_up_color_temperature: AttrConfig(
            read_on_startup=False,
        ),
        Color.AttributeDefs.options: AttrConfig(
            read_on_startup=False,
        ),
    },
)

OCCUPANCY_SENSING_CLUSTER_CONFIG: Final = ClusterConfig(
    bind=True,
    attributes={
        OccupancySensing.AttributeDefs.occupancy: AttrConfig(
            read_on_startup=True,
            reporting=ReportingConfig(
                min_interval=0, max_interval=900, reportable_change=1
            ),
        ),
        OccupancySensing.AttributeDefs.pir_o_to_u_delay: AttrConfig(
            read_on_startup=False,
        ),
        OccupancySensing.AttributeDefs.pir_u_to_o_delay: AttrConfig(
            read_on_startup=False,
        ),
    },
)
