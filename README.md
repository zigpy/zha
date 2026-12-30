# Zigbee Home Automation (ZHA)

[![CI](https://github.com/zigpy/zha/actions/workflows/ci.yml/badge.svg)](https://github.com/zigpy/zha/actions/workflows/ci.yml)
[![Coverage Status](https://codecov.io/gh/zigpy/zha/branch/dev/graph/badge.svg)](https://app.codecov.io/gh/zigpy/zha/tree/dev)
[![python](https://img.shields.io/badge/Python-3.12-3776AB.svg?logo=python)](https://www.python.org)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
[![PyPI version](https://badge.fury.io/py/zha.svg)](https://badge.fury.io/py/zha)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-yellow.svg)](https://opensource.org/license/apache-2.0)


ZHA is a versatile and hardware-independent Zigbee gateway implementation, designed to replace proprietary Zigbee gateways, bridges, hubs, and controllers. With ZHA, you can create a unified Zigbee network, allowing you to easily pair and connect a wide range of Zigbee-based devices for home automation and lighting.

## Key Features

- **Hardware Independence:** ZHA is not tied to any specific hardware, giving you the freedom to choose the Zigbee radio that best suits your needs.
- **Compatibility:** ZHA supports a vast array of Zigbee-based devices, ensuring seamless integration with popular home automation and lighting solutions.
- **Unified Zigbee Network:** By utilizing ZHA, you can establish a single Zigbee network, simplifying device management and enhancing interoperability.
- **Low-Bandwidth Communication:** Zigbee operates on a low-bandwidth communication protocol, utilizing small, low-power digital radios to connect devices within local Zigbee wireless private area networks.

## Thermostat weekly schedules

Weekly schedules are opt-in. A quirk exposes a feature registered in
`zha.zigbee.weekly_schedule.WEEKLY_SCHEDULE_PROVIDERS`; standard ZCL schedules use
`THERMOSTAT_WEEKLY_SCHEDULE`. Other thermostat families can subclass
`WeeklyScheduleProvider`, implement its read, write, limit and optional clear
primitives, declare `WeeklyScheduleCapabilities`, and register their own feature.
Validation, caching, snapshots, change detection and verification are shared.
Uploads with `only_changed=True` write only days whose fresh read differs and
report them in `written_days`.

`has_verified_schedule` is true after a complete, verified upload in the current
session. It is invalidated by known schedule mutations, cluster replacement, or a
failed or mismatching fresh read. Consumers can subscribe to
`EVENT_VERIFIED_CHANGED` on the provider to update their state. Changes made
outside ZHA may not be detected until the schedule is read again.

Thermostat entities can read a heat-only weekly schedule or explicitly upload a
complete seven-day schedule. Uploads require fresh heat limits and a complete
pre-write read, then write and verify each day separately. The in-memory cache may
be incomplete or stale and is not synchronized with changes made outside ZHA.
Clearing removes the entire device schedule, including cooling where supported.
It snapshots and verifies the heat schedule only; cooling is not read back or
included in the snapshot. An unconfirmed clear may still have changed the device;
the affected cache is marked unknown. No automatic retry or rollback is attempted.
The thermostat's operating mode and clock are not changed. Device and radio limits
can be lower than the protocol's transition-count limit. Large schedules may
exceed radio frame limits, and a failed upload can leave the week partly updated.
No unverified device-specific transition limit is enforced.

Uploads take all seven lowercase weekday names, each with ordered `(minute,
centi-degrees Celsius)` transitions beginning at midnight. Results include
`days` with `HH:MM`/Celsius transitions and UTC update timestamps, `complete`,
and `pre_write_snapshot`. A day's `null` transitions are unknown; an empty list
is a known empty schedule. The snapshot is in-memory only. Upload failures report
changed, unknown and unattempted days; they do not automatically roll back.

The independent design was informed by Zigbee2MQTT's
[Bosch BTH-RA converter](https://github.com/Koenkk/zigbee-herdsman-converters/blob/master/src/lib/bosch.ts).

## Getting Started With Development

To bootstrap a development environment for ZHA, follow these steps:

1. Clone the project from the [zigpy](https://github.com/zigpy) organization:

    ```shell
    git clone https://github.com/zigpy/zha.git
    ```

2. Run the setup script:

    ```shell
    cd zha
    script/setup
    ```

    Run it with no other virtual environment active. It installs [uv](https://docs.astral.sh/uv/) if necessary, creates a virtual environment in `.venv`, installs the locked dependencies from `uv.lock` with `uv sync`, and installs the pre-commit hooks.

3. Activate the virtual environment:

    ```shell
    source .venv/bin/activate
    ```

4. If creating new entities or modifying existing ones, unit tests that use device diagnostic files will fail. You can regenerate existing device diagnostic JSON files to incorporate the new entities:

    ```shell
    python -m tools.regenerate_diagnostics
    ```

## License

ZHA is released under the [Apache 2.0 License](https://opensource.org/license/apache-2.0). Please refer to the LICENSE file for more details
