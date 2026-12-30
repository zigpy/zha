"""Detection of routers whose APS link key differs from the coordinator's."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
import logging
from typing import TYPE_CHECKING, Final, cast

from zigpy.const import APS_REPLY_TIMEOUT
from zigpy.exceptions import DeliveryError, ZigbeeException
from zigpy.profiles import zha
import zigpy.types as t
import zigpy.zcl
from zigpy.zcl.clusters.general import Basic
from zigpy.zcl.foundation import GENERAL_COMMANDS, GeneralCommand, ZCLHeader
from zigpy.zdo.types import ZDOHeader
import zigpy_znp.types as znp_t

from zha.application.const import RadioType

if TYPE_CHECKING:
    from zha.zigbee.device import Device

_LOGGER = logging.getLogger(__name__)

ENCRYPTED_READ_ATTEMPTS: Final[int] = 3
ENCRYPTED_READ_RETRY_DELAY: Final[float] = 2.0

# Delivery status of a unicast that the destination did not acknowledge at the APS
# layer. A device drops a frame that it cannot decrypt, so it does not acknowledge it.
# Radios that ignore the APS encryption option, or that do not report this status, must
# not be listed: the check cannot give a meaningful result with them.
NO_APS_ACK_STATUS: Final[dict[RadioType, int]] = {
    RadioType.znp: znp_t.Status.APS_NO_ACK,
}


class LinkKeyStatus(StrEnum):
    """Result of a link key check."""

    OK = "ok"
    SUSPECTED_MISMATCH = "suspected_mismatch"
    UNKNOWN = "unknown"


class LinkKeyCheckReason(StrEnum):
    """What a link key check result is based on."""

    # OK
    ENCRYPTED_READ_ANSWERED = "encrypted_read_answered"

    # Suspected mismatch
    ENCRYPTED_READS_NOT_ACKNOWLEDGED = "encrypted_reads_not_acknowledged"

    # Unknown
    UNSUPPORTED_RADIO = "unsupported_radio"
    NO_STORED_KEY = "no_stored_key"
    DEVICE_UNAVAILABLE = "device_unavailable"
    NO_BASIC_CLUSTER = "no_basic_cluster"
    PLAIN_READ_FAILED = "plain_read_failed"
    INCONCLUSIVE_FAILURE = "inconclusive_failure"
    NO_WORKING_DEVICE = "no_working_device"


@dataclass(kw_only=True, frozen=True)
class LinkKeyCheckResult:
    """Result of a link key check, free of key material."""

    status: LinkKeyStatus
    reason: LinkKeyCheckReason


def _unknown(reason: LinkKeyCheckReason) -> LinkKeyCheckResult:
    """Create a result for a check that did not reach a conclusion."""
    return LinkKeyCheckResult(status=LinkKeyStatus.UNKNOWN, reason=reason)


def _is_read_reply(hdr: ZCLHeader | ZDOHeader, tsn: int) -> bool:
    """Check if a received command answers the read request with the given TSN."""
    return (
        isinstance(hdr, ZCLHeader)
        and hdr.tsn == tsn
        and hdr.frame_control.is_general
        and hdr.command_id
        in (GeneralCommand.Read_Attributes_rsp, GeneralCommand.Default_Response)
    )


async def _read_zcl_version(
    device: Device, cluster: zigpy.zcl.Cluster, *, aps_encryption: bool
) -> None:
    """Read `zcl_version` once, raising an exception if the device does not reply.

    The content of the reply is irrelevant. `Cluster.read_attributes` is not used
    because it can neither encrypt a single request nor extend the delivery timeout of
    a router: by default, Z-Stack waits 12s in total for a missing APS ACK, while
    zigpy-znp gives up after 8s and hides the delivery status.
    """
    app = device.gateway.application_controller
    tsn = device.device.get_sequence()
    command_id = GeneralCommand.Read_Attributes
    header = ZCLHeader.general(tsn=tsn, command_id=command_id)
    payload = GENERAL_COMMANDS[command_id].schema(
        attribute_ids=[Basic.AttributeDefs.zcl_version.id]
    )

    tx_options = t.TransmitOptions.ACK

    if aps_encryption:
        tx_options |= t.TransmitOptions.APS_Encryption

    endpoint_id = cast(t.uint8_t, cluster.endpoint.endpoint_id)
    packet = t.ZigbeePacket(
        src=t.AddrModeAddress(
            addr_mode=t.AddrMode.NWK, address=app.state.node_info.nwk
        ),
        src_ep=endpoint_id,
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
        dst_ep=endpoint_id,
        tsn=cast(t.uint8_t, tsn),
        profile_id=cast(t.uint16_t, zha.PROFILE_ID),
        cluster_id=cluster.cluster_id,
        data=t.SerializableBytes(header.serialize() + payload.serialize()),
        extended_timeout=True,
        tx_options=tx_options,
        priority=t.PacketPriority.LOW,
    )

    with app.wait_for_response(
        device.device, [lambda hdr, _: _is_read_reply(hdr, tsn)]
    ) as reply:
        try:
            await app.send_packet(packet)
        except (ZigbeeException, TimeoutError):
            # The APS ACK can get lost even though the request was received
            if not reply.done():
                raise

        async with asyncio.timeout(APS_REPLY_TIMEOUT):
            await reply


async def _check_device(device: Device, no_aps_ack_status: int) -> LinkKeyCheckResult:
    """Compare plain and APS encrypted reads of a single device."""
    network_info = device.gateway.state.network_info

    # This is more than an optimization: Z-Stack creates a key table entry when it
    # encrypts a frame for a device that has none
    if all(key.partner_ieee != device.ieee for key in network_info.key_table):
        return _unknown(LinkKeyCheckReason.NO_STORED_KEY)

    if not device.available:
        return _unknown(LinkKeyCheckReason.DEVICE_UNAVAILABLE)

    if (cluster := device.basic_cluster) is None:
        return _unknown(LinkKeyCheckReason.NO_BASIC_CLUSTER)

    try:
        await _read_zcl_version(device, cluster, aps_encryption=False)
    except (ZigbeeException, TimeoutError):
        return _unknown(LinkKeyCheckReason.PLAIN_READ_FAILED)

    for attempt in range(ENCRYPTED_READ_ATTEMPTS):
        if attempt > 0:
            await asyncio.sleep(ENCRYPTED_READ_RETRY_DELAY)

        try:
            await _read_zcl_version(device, cluster, aps_encryption=True)
        except (ZigbeeException, TimeoutError) as exc:
            device.debug("APS encrypted read failed: %r", exc)

            if not isinstance(exc, DeliveryError) or exc.status != no_aps_ack_status:
                return _unknown(LinkKeyCheckReason.INCONCLUSIVE_FAILURE)
        else:
            return LinkKeyCheckResult(
                status=LinkKeyStatus.OK,
                reason=LinkKeyCheckReason.ENCRYPTED_READ_ANSWERED,
            )

    # Rule out a device that became unreachable in the meantime
    try:
        await _read_zcl_version(device, cluster, aps_encryption=False)
    except (ZigbeeException, TimeoutError):
        return _unknown(LinkKeyCheckReason.PLAIN_READ_FAILED)

    return LinkKeyCheckResult(
        status=LinkKeyStatus.SUSPECTED_MISMATCH,
        reason=LinkKeyCheckReason.ENCRYPTED_READS_NOT_ACKNOWLEDGED,
    )


async def check_link_keys(
    devices: Iterable[Device], radio_type: RadioType
) -> dict[t.EUI64, LinkKeyCheckResult]:
    """Check, one device at a time, if devices can decrypt what we encrypt for them.

    A mismatch is only suspected if at least one other device passes the check.
    Otherwise, the adapter may be unable to send APS encrypted frames at all.
    """
    if (no_aps_ack_status := NO_APS_ACK_STATUS.get(radio_type)) is None:
        return {
            device.ieee: _unknown(LinkKeyCheckReason.UNSUPPORTED_RADIO)
            for device in devices
        }

    results = {
        device.ieee: await _check_device(device, no_aps_ack_status)
        for device in devices
    }

    if all(result.status != LinkKeyStatus.OK for result in results.values()):
        results = {
            ieee: (
                _unknown(LinkKeyCheckReason.NO_WORKING_DEVICE)
                if result.status == LinkKeyStatus.SUSPECTED_MISMATCH
                else result
            )
            for ieee, result in results.items()
        }

    _LOGGER.debug("Link key check results: %s", results)

    return results
