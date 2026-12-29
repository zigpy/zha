"""Test the detection of link key mismatches."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import logging
from typing import Any
from unittest.mock import patch

import pytest
from zigpy.exceptions import DeliveryError
from zigpy.profiles import zha
import zigpy.state
import zigpy.types as t
from zigpy.zcl.clusters.general import Basic, OnOff
from zigpy.zcl.foundation import (
    GENERAL_COMMANDS,
    Direction,
    GeneralCommand,
    ReadAttributeRecord,
    Status as ZclStatus,
    TypeValue,
    ZCLHeader,
)
import zigpy.zdo.types as zdo_t
import zigpy_znp.types as znp_t

from tests.common import (
    SIG_EP_INPUT,
    SIG_EP_OUTPUT,
    SIG_EP_PROFILE,
    SIG_EP_TYPE,
    create_mock_zigpy_device,
    join_zigpy_device,
)
from zha.application.const import RadioType
from zha.application.gateway import Gateway
from zha.zigbee.device import Device
from zha.zigbee.link_key import (
    LinkKeyCheckReason as Reason,
    LinkKeyCheckResult,
    LinkKeyStatus as Status,
)

GOOD_IEEE = t.EUI64.convert("00:0d:6f:00:0a:90:69:01")
BAD_IEEE = t.EUI64.convert("00:0d:6f:00:0a:90:69:02")
KEY = t.KeyData(range(0xA0, 0xB0))

OK = LinkKeyCheckResult(status=Status.OK, reason=Reason.ENCRYPTED_READ_ANSWERED)
SUSPECTED = LinkKeyCheckResult(
    status=Status.SUSPECTED_MISMATCH, reason=Reason.ENCRYPTED_READS_NOT_ACKNOWLEDGED
)

NO_APS_ACK = DeliveryError("No APS ACK", status=znp_t.Status.APS_NO_ACK)


def unknown(reason: Reason) -> LinkKeyCheckResult:
    """Create an unknown result."""
    return LinkKeyCheckResult(status=Status.UNKNOWN, reason=reason)


def set_radio_type(gateway: Gateway, radio_type: RadioType) -> None:
    """Change the radio type of a running gateway."""
    gateway.config.config.coordinator_configuration.radio_type = radio_type.name


@dataclass
class FakeRadio:
    """Radio that delivers requests to devices, which answer them by default."""

    gateway: Gateway
    packets: list[t.ZigbeePacket] = field(default_factory=list)

    # Outcome of the n-th plain and the n-th encrypted request to a device
    plain: dict[t.EUI64, Callable[[int], Exception | None]] = field(
        default_factory=dict
    )
    encrypted: dict[t.EUI64, Callable[[int], Exception | None]] = field(
        default_factory=dict
    )

    # Devices whose replies arrive even if sending fails
    reply_on_error: set[t.EUI64] = field(default_factory=set)

    def sent_to(self, ieee: t.EUI64) -> list[t.ZigbeePacket]:
        """Return the packets sent to a device."""
        nwk = self.gateway.application_controller.get_device(ieee=ieee).nwk
        return [p for p in self.packets if p.dst.address == nwk]

    def encryption(self, ieee: t.EUI64) -> list[bool]:
        """Return whether each packet sent to a device was encrypted, in order."""
        return [
            t.TransmitOptions.APS_Encryption in p.tx_options for p in self.sent_to(ieee)
        ]

    async def send_packet(self, packet: t.ZigbeePacket) -> None:
        """Send a packet."""
        app = self.gateway.application_controller
        ieee = app.get_device(nwk=packet.dst.address).ieee
        encrypted = t.TransmitOptions.APS_Encryption in packet.tx_options
        index = self.encryption(ieee).count(encrypted)
        self.packets.append(packet)

        outcomes = self.encrypted if encrypted else self.plain
        exc = outcomes.get(ieee, lambda index: None)(index)

        if exc is None or ieee in self.reply_on_error:
            app.packet_received(self._reply(packet))

        if exc is not None:
            raise exc

    def _reply(self, packet: t.ZigbeePacket) -> t.ZigbeePacket:
        """Create the reply to a read request."""
        command_id = GeneralCommand.Read_Attributes_rsp
        header = ZCLHeader.general(
            tsn=packet.tsn,
            command_id=command_id,
            direction=Direction.Server_to_Client,
        )
        payload = GENERAL_COMMANDS[command_id].schema(
            status_records=[
                ReadAttributeRecord(
                    attrid=Basic.AttributeDefs.zcl_version.id,
                    status=ZclStatus.SUCCESS,
                    value=TypeValue(type=0x20, value=t.uint8_t(3)),
                )
            ]
        )

        return t.ZigbeePacket(
            src=packet.dst,
            src_ep=packet.dst_ep,
            dst=packet.src,
            dst_ep=packet.src_ep,
            profile_id=packet.profile_id,
            cluster_id=packet.cluster_id,
            data=t.SerializableBytes(header.serialize() + payload.serialize()),
        )


async def join_device(
    gateway: Gateway,
    ieee: t.EUI64,
    *,
    logical_type: zdo_t.LogicalType = zdo_t.LogicalType.Router,
    cluster_id: int = Basic.cluster_id,
    stored_key: bool = True,
) -> Device:
    """Join a device."""
    zigpy_device = create_mock_zigpy_device(
        gateway,
        {
            1: {
                SIG_EP_INPUT: [cluster_id],
                SIG_EP_OUTPUT: [],
                SIG_EP_TYPE: zha.DeviceType.ON_OFF_LIGHT,
                SIG_EP_PROFILE: zha.PROFILE_ID,
            }
        },
        ieee=str(ieee),
        nwk=0x1000 + ieee[0],
    )
    zigpy_device.node_desc = zigpy_device.node_desc.replace(logical_type=logical_type)

    if stored_key:
        gateway.state.network_info.key_table.append(
            zigpy.state.Key(key=KEY, partner_ieee=ieee)
        )

    return await join_zigpy_device(gateway, zigpy_device)


@pytest.fixture
def gateway(zha_gateway: Gateway) -> Gateway:
    """Gateway with a radio that supports the check."""
    set_radio_type(zha_gateway, RadioType.znp)
    return zha_gateway


@pytest.fixture
def radio(gateway: Gateway) -> Iterator[FakeRadio]:
    """Radio of the gateway."""
    radio = FakeRadio(gateway)

    with patch.object(
        gateway.application_controller, "send_packet", side_effect=radio.send_packet
    ):
        yield radio


async def test_mismatch(
    gateway: Gateway, radio: FakeRadio, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a router with the right key next to one with a wrong key."""
    await join_device(gateway, GOOD_IEEE)
    await join_device(gateway, BAD_IEEE)
    radio.encrypted[BAD_IEEE] = lambda index: NO_APS_ACK

    with caplog.at_level(logging.DEBUG):
        results = await gateway.async_check_link_keys()

    assert results == {GOOD_IEEE: OK, BAD_IEEE: SUSPECTED}
    assert radio.encryption(GOOD_IEEE) == [False, True]
    assert radio.encryption(BAD_IEEE) == [False, True, True, True, False]

    # Encryption is the only difference between the reads
    for packet in radio.sent_to(BAD_IEEE):
        header, payload = ZCLHeader.deserialize(packet.data.serialize())
        command, rest = GENERAL_COMMANDS[
            GeneralCommand.Read_Attributes
        ].schema.deserialize(payload)

        assert header.command_id == GeneralCommand.Read_Attributes
        assert header.tsn == packet.tsn
        assert command.attribute_ids == [Basic.AttributeDefs.zcl_version.id]
        assert not rest
        assert packet.cluster_id == Basic.cluster_id
        assert packet.dst_ep == 1
        assert t.TransmitOptions.ACK in packet.tx_options

        # Without it, zigpy-znp times out before Z-Stack reports the missing APS ACK
        assert packet.extended_timeout

    # Key material must never be exposed
    for key in (str(KEY), KEY.serialize().hex(), repr(KEY)):
        assert key not in caplog.text
        assert key not in repr(results)


async def test_single_lost_frame_is_not_a_mismatch(
    gateway: Gateway, radio: FakeRadio
) -> None:
    """Test that one answered encrypted read is enough."""
    await join_device(gateway, GOOD_IEEE)
    radio.encrypted[GOOD_IEEE] = lambda index: NO_APS_ACK if index < 2 else None

    assert await gateway.async_check_link_keys() == {GOOD_IEEE: OK}
    assert radio.encryption(GOOD_IEEE) == [False, True, True, True]


async def test_lost_aps_ack(gateway: Gateway, radio: FakeRadio) -> None:
    """Test that a reply counts even if the APS ACK got lost."""
    await join_device(gateway, GOOD_IEEE)
    radio.encrypted[GOOD_IEEE] = lambda index: NO_APS_ACK
    radio.reply_on_error.add(GOOD_IEEE)

    assert await gateway.async_check_link_keys() == {GOOD_IEEE: OK}
    assert radio.encryption(GOOD_IEEE) == [False, True]


async def test_acknowledged_without_reply(gateway: Gateway) -> None:
    """Test that an APS ACK alone is not an answer."""
    await join_device(gateway, GOOD_IEEE)

    # The default `send_packet` mock succeeds without a reply
    assert await gateway.async_check_link_keys() == {
        GOOD_IEEE: unknown(Reason.PLAIN_READ_FAILED)
    }


async def test_no_working_device(gateway: Gateway, radio: FakeRadio) -> None:
    """Test that nothing is suspected if encryption works with no device at all."""
    for ieee in (GOOD_IEEE, BAD_IEEE):
        await join_device(gateway, ieee)
        radio.encrypted[ieee] = lambda index: NO_APS_ACK

    assert await gateway.async_check_link_keys() == {
        GOOD_IEEE: unknown(Reason.NO_WORKING_DEVICE),
        BAD_IEEE: unknown(Reason.NO_WORKING_DEVICE),
    }


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        DeliveryError("No status"),
        DeliveryError("No key", status=znp_t.Status.SEC_NO_KEY),
        DeliveryError("No route", status=znp_t.Status.NWK_NO_ROUTE),
    ],
)
async def test_inconclusive_failure(
    gateway: Gateway, radio: FakeRadio, error: Exception
) -> None:
    """Test that only a missing APS ACK counts as a failure to decrypt."""
    await join_device(gateway, GOOD_IEEE)
    await join_device(gateway, BAD_IEEE)
    radio.encrypted[BAD_IEEE] = lambda index: error if index == 1 else NO_APS_ACK

    assert await gateway.async_check_link_keys() == {
        GOOD_IEEE: OK,
        BAD_IEEE: unknown(Reason.INCONCLUSIVE_FAILURE),
    }
    assert radio.encryption(BAD_IEEE) == [False, True, True]


@pytest.mark.parametrize(
    ("failing_index", "expected_requests"),
    [(0, [False]), (1, [False, True, True, True, False])],
)
async def test_unreachable_device(
    gateway: Gateway,
    radio: FakeRadio,
    failing_index: int,
    expected_requests: list[bool],
) -> None:
    """Test a device that does not answer plain reads before or after the check."""
    await join_device(gateway, GOOD_IEEE)
    await join_device(gateway, BAD_IEEE)
    radio.plain[BAD_IEEE] = lambda index: NO_APS_ACK if index == failing_index else None
    radio.encrypted[BAD_IEEE] = lambda index: NO_APS_ACK

    assert await gateway.async_check_link_keys() == {
        GOOD_IEEE: OK,
        BAD_IEEE: unknown(Reason.PLAIN_READ_FAILED),
    }
    assert radio.encryption(BAD_IEEE) == expected_requests


@pytest.mark.parametrize(
    ("join_kwargs", "available", "reason"),
    [
        ({"stored_key": False}, True, Reason.NO_STORED_KEY),
        ({}, False, Reason.DEVICE_UNAVAILABLE),
        ({"cluster_id": OnOff.cluster_id}, True, Reason.NO_BASIC_CLUSTER),
    ],
)
async def test_nothing_sent_to_ineligible_router(
    gateway: Gateway,
    radio: FakeRadio,
    join_kwargs: dict[str, Any],
    available: bool,
    reason: Reason,
) -> None:
    """Test routers that cannot be checked."""
    device = await join_device(gateway, BAD_IEEE, **join_kwargs)
    device.available = available

    assert await gateway.async_check_link_keys() == {BAD_IEEE: unknown(reason)}
    assert radio.packets == []


@pytest.mark.parametrize(
    "radio_type", [radio for radio in RadioType if radio is not RadioType.znp]
)
async def test_unsupported_radio(
    gateway: Gateway, radio: FakeRadio, radio_type: RadioType
) -> None:
    """Test that other radios never report a mismatch and send nothing."""
    set_radio_type(gateway, radio_type)
    await join_device(gateway, BAD_IEEE)
    radio.encrypted[BAD_IEEE] = lambda index: NO_APS_ACK

    assert await gateway.async_check_link_keys() == {
        BAD_IEEE: unknown(Reason.UNSUPPORTED_RADIO)
    }
    assert radio.packets == []


async def test_device_selection(gateway: Gateway, radio: FakeRadio) -> None:
    """Test that only routers are checked, and that they can be selected."""
    await join_device(gateway, GOOD_IEEE)
    await join_device(gateway, BAD_IEEE)
    end_device = await join_device(
        gateway,
        t.EUI64.convert("00:0d:6f:00:0a:90:69:03"),
        logical_type=zdo_t.LogicalType.EndDevice,
    )

    assert await gateway.async_check_link_keys([GOOD_IEEE, end_device.ieee]) == {
        GOOD_IEEE: OK
    }
    assert radio.encryption(GOOD_IEEE) == [False, True]
    assert len(radio.packets) == 2
