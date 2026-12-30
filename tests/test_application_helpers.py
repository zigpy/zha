"""Test zha application helpers."""

from typing import Any
from unittest.mock import AsyncMock, call, patch

import pytest
import voluptuous as vol
from zigpy.device import ZigbeeDevice
from zigpy.profiles import zha
import zigpy.types as t
from zigpy.zcl.clusters.general import Basic, Identify, LevelControl, OnOff, Ota
from zigpy.zcl.clusters.hvac import Thermostat
from zigpy.zcl.clusters.security import IasZone
from zigpy.zcl.foundation import (
    Status,
    WriteAttributesResponse,
    WriteAttributesStatusRecord,
)
import zigpy.zdo.types as zdo_t

from tests.common import (
    SIG_EP_INPUT,
    SIG_EP_OUTPUT,
    SIG_EP_PROFILE,
    SIG_EP_TYPE,
    create_mock_zigpy_device,
    join_zigpy_device,
)
from zha.application.gateway import Gateway
from zha.application.helpers import (
    async_is_bindable_target,
    convert_install_code,
    convert_to_zcl_values,
    convert_zcl_value,
    get_matched_clusters,
    qr_to_install_code,
    write_attributes_safe,
)
from zha.exceptions import ZHAException

IEEE_GROUPABLE_DEVICE = "01:2d:6f:00:0a:90:69:e8"
IEEE_GROUPABLE_DEVICE2 = "02:2d:6f:00:0a:90:69:e8"


ZIGPY_DEVICE = {
    1: {
        SIG_EP_INPUT: [Basic.cluster_id, OnOff.cluster_id],
        SIG_EP_OUTPUT: [],
        SIG_EP_TYPE: zha.DeviceType.ON_OFF_SWITCH,
        SIG_EP_PROFILE: zha.PROFILE_ID,
    }
}

ZIGPY_DEVICE_NOT_BINDABLE = {
    1: {
        SIG_EP_INPUT: [Basic.cluster_id, IasZone.cluster_id],
        SIG_EP_OUTPUT: [],
        SIG_EP_TYPE: zha.DeviceType.IAS_ZONE,
        SIG_EP_PROFILE: zha.PROFILE_ID,
    }
}


REMOTE_ZIGPY_DEVICE = {
    1: {
        SIG_EP_INPUT: [Basic.cluster_id],
        SIG_EP_OUTPUT: [OnOff.cluster_id],
        SIG_EP_TYPE: zha.DeviceType.REMOTE_CONTROL,
        SIG_EP_PROFILE: zha.PROFILE_ID,
    }
}


async def test_async_is_bindable_target(
    zha_gateway: Gateway,  # pylint: disable=unused-argument
) -> None:
    """Test zha if a device is a binding target for another device."""
    zigpy_device: ZigbeeDevice = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE)
    zigpy_device.node_desc.mac_capability_flags |= (
        0b_0000_0100  # this one is mains powered
    )
    zigpy_device_not_bindable: ZigbeeDevice = create_mock_zigpy_device(
        zha_gateway, ZIGPY_DEVICE_NOT_BINDABLE, ieee=IEEE_GROUPABLE_DEVICE2, nwk=0x2345
    )
    remote_zigpy_device: ZigbeeDevice = create_mock_zigpy_device(
        zha_gateway, REMOTE_ZIGPY_DEVICE, ieee=IEEE_GROUPABLE_DEVICE, nwk=0x1234
    )

    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    not_bindable_zha_device = await join_zigpy_device(
        zha_gateway, zigpy_device_not_bindable
    )
    remote_zha_device = await join_zigpy_device(zha_gateway, remote_zigpy_device)

    assert async_is_bindable_target(remote_zha_device, zha_device)

    assert not async_is_bindable_target(not_bindable_zha_device, remote_zha_device)


async def test_get_matched_clusters(
    zha_gateway: Gateway,  # pylint: disable=unused-argument
) -> None:
    """Test getting matched clusters for 2 zha devices."""
    zigpy_device: ZigbeeDevice = create_mock_zigpy_device(zha_gateway, ZIGPY_DEVICE)
    zigpy_device.node_desc.mac_capability_flags |= (
        0b_0000_0100  # this one is mains powered
    )
    zigpy_device_not_bindable: ZigbeeDevice = create_mock_zigpy_device(
        zha_gateway, ZIGPY_DEVICE_NOT_BINDABLE, ieee=IEEE_GROUPABLE_DEVICE2, nwk=0x2345
    )
    remote_zigpy_device: ZigbeeDevice = create_mock_zigpy_device(
        zha_gateway, REMOTE_ZIGPY_DEVICE, ieee=IEEE_GROUPABLE_DEVICE, nwk=0x1234
    )
    zha_device = await join_zigpy_device(zha_gateway, zigpy_device)
    not_bindable_zha_device = await join_zigpy_device(
        zha_gateway, zigpy_device_not_bindable
    )
    remote_zha_device = await join_zigpy_device(zha_gateway, remote_zigpy_device)

    matches = await get_matched_clusters(remote_zha_device, zha_device)
    assert len(matches) == 1
    assert (
        matches[0].source_cluster
        == remote_zha_device.device.endpoints[1].out_clusters[OnOff.cluster_id]
    )
    assert matches[0].target_ieee == zha_device.ieee
    assert matches[0].target_ep_id == 1

    assert not await get_matched_clusters(not_bindable_zha_device, remote_zha_device)


async def test_get_matched_clusters_coordinator(zha_gateway: Gateway) -> None:
    """Test binding a remote to the coordinator."""
    endpoint = {
        **REMOTE_ZIGPY_DEVICE[1],
        # Only the clusters after `Ota` can be bound to another device
        SIG_EP_OUTPUT: [Ota.cluster_id, LevelControl.cluster_id, OnOff.cluster_id],
    }
    remote = await join_zigpy_device(
        zha_gateway, create_mock_zigpy_device(zha_gateway, {1: endpoint})
    )
    coordinator = zha_gateway.coordinator_zha_device

    with patch.object(
        zha_gateway.application_controller, "get_endpoint_id", side_effect=[2, 3]
    ) as get_endpoint_id:
        matches = await get_matched_clusters(remote, coordinator)

    out_clusters = remote.device.endpoints[1].out_clusters
    assert [match.source_cluster for match in matches] == [
        out_clusters[LevelControl.cluster_id],
        out_clusters[OnOff.cluster_id],
    ]
    # The radio library decides which of its endpoints receives the commands
    assert get_endpoint_id.mock_calls == [
        call(LevelControl.cluster_id, is_server_cluster=True),
        call(OnOff.cluster_id, is_server_cluster=True),
    ]
    assert [match.destination_address for match in matches] == [
        zdo_t.MultiAddress(addrmode=3, ieee=coordinator.ieee, endpoint=2),
        zdo_t.MultiAddress(addrmode=3, ieee=coordinator.ieee, endpoint=3),
    ]


@pytest.mark.parametrize(
    ("name", "value", "failed_id", "message"),
    [
        # Two attributes with the same ID, one of them manufacturer-specific
        ("occupied_heating_setpoint", 2100, 0x0012, "occupied_heating_setpoint=2100"),
        ("vacation_mode", 1, 0x0012, "vacation_mode=1"),
        # The failed attribute isn't the given one
        ("occupied_heating_setpoint", 2100, 0x0025, "programing_oper_mode=unknown"),
        ("occupied_heating_setpoint", 2100, 0xABCD, "0xabcd=unknown"),
    ],
)
async def test_write_attributes_safe_error(
    zha_gateway: Gateway, name: str, value: int, failed_id: int, message: str
) -> None:
    """Test the attribute named in the error of a failed write."""
    zigpy_device = create_mock_zigpy_device(
        zha_gateway,
        {
            1: {
                SIG_EP_INPUT: [Basic.cluster_id, Thermostat.cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.THERMOSTAT,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        manufacturer="ubisys",
        model="H1",
    )
    cluster = zigpy_device.endpoints[1].thermostat
    cluster.write_attributes = AsyncMock(
        return_value=[
            WriteAttributesResponse(
                [WriteAttributesStatusRecord(Status.INVALID_VALUE, failed_id)]
            )
        ]
    )

    with pytest.raises(
        ZHAException, match=f"^Failed to write attribute {message}: .*INVALID_VALUE"
    ):
        await write_attributes_safe(cluster, {name: value})


class SomeEnum(t.enum8):
    """Some enum."""

    value_1 = 0x12
    value_2 = 0x34
    value_3 = 0x56


class SomeFlag(t.bitmap8):
    """Some bitmap."""

    flag_1 = 0b00000001
    flag_2 = 0b00000010
    flag_3 = 0b00000100


@pytest.mark.parametrize(
    ("text", "field_type", "result"),
    [
        # Bytes
        (
            "b'Some data\\x00\\x01'",
            t.SerializableBytes,
            t.SerializableBytes(b"Some data\x00\x01"),
        ),
        (
            'b"Some data\\x00\\x01"',
            t.SerializableBytes,
            t.SerializableBytes(b"Some data\x00\x01"),
        ),
        (
            b"Some data\x00\x01".hex(),
            t.SerializableBytes,
            t.SerializableBytes(b"Some data\x00\x01"),
        ),
        # Enum
        ("value 1", SomeEnum, SomeEnum.value_1),
        ("value_1", SomeEnum, SomeEnum.value_1),
        ("SomeEnum.value_1", SomeEnum, SomeEnum.value_1),
        (0x12, SomeEnum, SomeEnum.value_1),
        # Flag
        ("flag 1", SomeFlag, SomeFlag.flag_1),
        ("flag_1", SomeFlag, SomeFlag.flag_1),
        ("SomeFlag.flag_1", SomeFlag, SomeFlag.flag_1),
        ("SomeFlag.flag_1|flag_2", SomeFlag, SomeFlag.flag_1 | SomeFlag.flag_2),
        (0b00000001, SomeFlag, SomeFlag.flag_1),
        ([0b00000001], SomeFlag, SomeFlag.flag_1),
        ([0b00000001, 0b00000010], SomeFlag, SomeFlag.flag_1 | SomeFlag.flag_2),
        (["flag_1", "flag_2"], SomeFlag, SomeFlag.flag_1 | SomeFlag.flag_2),
        # Int
        (0x1234, t.uint16_t, 0x1234),
        ("0x1234", t.uint16_t, 0x1234),
        ("4660", t.uint16_t, 0x1234),
        # Some fallthrough type
        (1.000, t.Single, t.Single(1.000)),
        ("1.000", t.Single, t.Single(1.000)),
    ],
)
def test_convert_zcl_value(text: Any, field_type: Any, result: Any) -> None:
    """Test converting ZCL values."""
    assert convert_zcl_value(text, field_type) == result


@pytest.mark.parametrize(
    "field_type",
    [t.LVBytes, t.LVBytesSize2, t.LongOctetString, t.LimitedLVBytes(16), t.Bytes],
)
def test_convert_zcl_value_octet_string(field_type: Any) -> None:
    """Test converting octet strings from text, and rejecting an int."""
    for value in (
        "0102ff",
        "b'\\x01\\x02\\xff'",
        b"\x01\x02\xff",
        bytearray(b"\x01\x02\xff"),
        [0x01, 0x02, 0xFF],
    ):
        converted = convert_zcl_value(value, field_type)
        assert type(converted) is field_type
        assert converted == b"\x01\x02\xff"

    # An int (or a bool) would otherwise become that many zero bytes
    for value in (3, True):
        with pytest.raises(TypeError):
            convert_zcl_value(value, field_type)


def test_convert_zcl_value_octet_string_own_constructor() -> None:
    """Test that an octet string type with its own constructor parses the text."""

    class Name(t.LVBytes):
        """An octet string created from text."""

        def __new__(cls, value: str | bytes) -> "Name":
            if isinstance(value, str):
                value = value.encode()
            return super().__new__(cls, value)

    converted = convert_zcl_value("0102", Name)
    assert type(converted) is Name
    assert converted == b"0102"


def test_convert_to_zcl_values() -> None:
    """Test converting ZCL values."""

    identify_schema = Identify.ServerCommandDefs.identify.schema
    assert convert_to_zcl_values(
        fields={"identify_time": "1"},
        schema=identify_schema,
    ) == {"identify_time": 1}


INSTALL_CODE = "52797BF4A5084DAA8E1712B61741CA024051"


@pytest.mark.parametrize(
    ("qr_code", "ieee"),
    [
        (f"000D6FFFFED4163B|{INSTALL_CODE}", "00:0d:6f:ff:fe:d4:16:3b"),
        # Somfy, with extra data after the install code
        (f"Z:4CC206FFFE805E7A$I:{INSTALL_CODE}$D:202", "4c:c2:06:ff:fe:80:5e:7a"),
        # Atlantic, with a reversed IEEE address
        (f"Z:22B78EFEFF16A720$I:{INSTALL_CODE}", "20:a7:16:ff:fe:8e:b7:22"),
        (f"HUE:Z:{INSTALL_CODE} M:001788010CE5C843", "00:17:88:01:0c:e5:c8:43"),
    ],
)
def test_qr_to_install_code(qr_code: str, ieee: str) -> None:
    """Test parsing install code QR codes."""
    assert qr_to_install_code(qr_code) == (
        t.EUI64.convert(ieee),
        convert_install_code(INSTALL_CODE),
    )


@pytest.mark.parametrize(
    "qr_code", ["unknown", f"000D6FFFFED4163B|{INSTALL_CODE[:-1]}2"]
)
def test_qr_to_install_code_invalid(qr_code: str) -> None:
    """Test that unknown QR codes and invalid install codes are rejected."""
    with pytest.raises(vol.Invalid, match="couldn't convert qr code"):
        qr_to_install_code(qr_code)


@pytest.mark.parametrize(
    "install_code", ["zz", INSTALL_CODE[:-2], f"{INSTALL_CODE[:-1]}2"]
)
def test_convert_install_code_invalid(install_code: str) -> None:
    """Test that invalid install codes are rejected."""
    with pytest.raises(vol.Invalid):
        convert_install_code(install_code)
