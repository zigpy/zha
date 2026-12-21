"""Test the check for coordinator firmware with known problems."""

from collections.abc import Iterator
import logging
from unittest.mock import patch

import pytest
from zigpy.application import ControllerApplication
from zigpy.state import NodeInfo
import zigpy_znp.zigbee.application

from zha.application.const import RadioType
from zha.application.coordinator_firmware import (
    CoordinatorFirmwareProblem,
    OutdatedCoordinatorFirmware,
    check_coordinator_firmware,
)
from zha.application.gateway import Gateway
from zha.application.helpers import ZHAData


@pytest.mark.parametrize(
    ("radio_type", "version", "expected"),
    [
        (
            RadioType.znp,
            "Z-Stack 20210120",
            OutdatedCoordinatorFirmware(
                radio_type=RadioType.znp,
                current_version="Z-Stack 20210120",
                minimum_version="20211217",
                problems=(
                    CoordinatorFirmwareProblem.ZSTACK_ENDPOINT_PROFILE_FILTER,
                    CoordinatorFirmwareProblem.ZSTACK_NO_XIAOMI_MANUFACTURER_CODE,
                ),
            ),
        ),
        (
            RadioType.znp,
            "Z-Stack 20210708",
            OutdatedCoordinatorFirmware(
                radio_type=RadioType.znp,
                current_version="Z-Stack 20210708",
                minimum_version="20211217",
                problems=(
                    CoordinatorFirmwareProblem.ZSTACK_NO_XIAOMI_MANUFACTURER_CODE,
                ),
            ),
        ),
        (RadioType.znp, "Z-Stack 20211217", None),
        (RadioType.znp, "Z-Stack 20250321", None),
        # Other Z-Stack families and builds without a code revision aren't checked
        (RadioType.znp, "Z-Stack 3.0.x 20190608", None),
        (RadioType.znp, "Z-Stack Home 1.2 20190608", None),
        (RadioType.znp, "Z-Stack 0", None),
        (RadioType.znp, None, None),
        # The version scheme belongs to the radio type
        (RadioType.ezsp, "Z-Stack 20210120", None),
        (RadioType.ezsp, "7.4.4.0 build 0", None),
        (RadioType.deconz, "0x26720700", None),
    ],
)
def test_check_coordinator_firmware(
    radio_type: RadioType,
    version: str | None,
    expected: OutdatedCoordinatorFirmware | None,
) -> None:
    """Test which firmware versions are reported as outdated."""
    assert check_coordinator_firmware(radio_type, NodeInfo(version=version)) == expected


@pytest.fixture(name="coordinator_version")
def coordinator_version_fixture() -> str | None:
    """Return the firmware version the coordinator reports."""
    return None


@pytest.fixture(name="zha_data")
def znp_zha_data_fixture(zha_data: ZHAData) -> ZHAData:
    """Configure ZHA for a ZNP radio."""
    zha_data.config.coordinator_configuration.radio_type = RadioType.znp.name
    return zha_data


@pytest.fixture(name="zigpy_app_controller")
def znp_zigpy_app_controller_fixture(
    zigpy_app_controller: ControllerApplication, coordinator_version: str | None
) -> Iterator[ControllerApplication]:
    """Return the mocked application controller for a ZNP radio."""
    zigpy_app_controller.state.node_info.version = coordinator_version

    with patch.object(
        zigpy_znp.zigbee.application.ControllerApplication,
        "new",
        return_value=zigpy_app_controller,
    ):
        yield zigpy_app_controller


@pytest.mark.parametrize("coordinator_version", ["Z-Stack 20210708"])
async def test_gateway_outdated_coordinator_firmware(
    zha_gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the gateway reports and logs outdated coordinator firmware."""
    assert zha_gateway.radio_type is RadioType.znp
    assert zha_gateway.outdated_coordinator_firmware == OutdatedCoordinatorFirmware(
        radio_type=RadioType.znp,
        current_version="Z-Stack 20210708",
        minimum_version="20211217",
        problems=(CoordinatorFirmwareProblem.ZSTACK_NO_XIAOMI_MANUFACTURER_CODE,),
    )
    # The gateway logs this while it starts, in the fixture's setup
    assert [
        record.getMessage()
        for record in caplog.get_records("setup")
        if record.levelno == logging.WARNING
        and "coordinator firmware" in record.getMessage()
    ] == [
        "The coordinator firmware Z-Stack 20210708 has known problems"
        " (zstack_no_xiaomi_manufacturer_code), update it to 20211217 or newer"
    ]


@pytest.mark.parametrize("coordinator_version", ["Z-Stack 20250321"])
async def test_gateway_current_coordinator_firmware(
    zha_gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the gateway reports nothing for current coordinator firmware."""
    assert zha_gateway.radio_type is RadioType.znp
    assert zha_gateway.outdated_coordinator_firmware is None
    assert not [
        record
        for record in caplog.get_records("setup")
        if "coordinator firmware" in record.getMessage()
    ]
