"""Coordinator firmware builds with known problems that a firmware update fixes.

Each entry names the first firmware build that fixes a problem. The check compares
the firmware version the radio library reported for the coordinator against these
entries, so that a consumer (Home Assistant) can ask the user to update.

Only add an entry for a problem that a firmware update is known to fix and that
users run into, with a reference to where it was found.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import enum
import re

from zigpy.state import NodeInfo

from zha.application.const import RadioType


class CoordinatorFirmwareProblem(enum.StrEnum):
    """A problem caused by outdated coordinator firmware.

    The values are stable identifiers, e.g. for translation keys of a consumer.
    """

    # Z-Stack before 20210708 drops incoming frames whose profile doesn't match the
    # profile registered on the destination endpoint. zigpy-znp works around this by
    # binding devices to a coordinator endpoint with a matching profile, which then
    # drops the reports of ZLL devices that report with the Home Automation profile
    # (zigpy/zha-device-handlers#4652).
    ZSTACK_ENDPOINT_PROFILE_FILTER = "zstack_endpoint_profile_filter"

    # Z-Stack before 20211217 never answers a Node_Desc_req with Xiaomi's
    # manufacturer code. Later builds do for devices with the 04:CF:8C and 54:EF:44
    # IEEE prefixes, when the coordinator can look up the requester's address. Several
    # of these devices report differently or stop reporting without it
    # (zigpy/zha-device-handlers#5957).
    ZSTACK_NO_XIAOMI_MANUFACTURER_CODE = "zstack_no_xiaomi_manufacturer_code"


@dataclass(frozen=True, kw_only=True)
class _KnownProblem:
    """A firmware problem, fixed in a given build."""

    problem: CoordinatorFirmwareProblem
    fixed_in: int


@dataclass(frozen=True, kw_only=True)
class _FirmwareFamily:
    """Firmware builds of one radio type that share a version scheme."""

    radio_type: RadioType
    # Returns a comparable build number, or None if the version isn't of this family
    parse_version: Callable[[NodeInfo], int | None]
    # Formats a build number the way users see it in the firmware release names
    format_version: Callable[[int], str]
    problems: tuple[_KnownProblem, ...]


# zigpy-znp reports Z-Stack 3.x.0 coordinator firmware as "Z-Stack <CodeRevision>",
# where the code revision of Koenkk's builds is the build date (YYYYMMDD). Z-Stack
# 3.0.x and Home 1.2 builds (CC2530/CC2531/CC2538) carry a different prefix and builds
# without a code revision report 0: neither matches.
_ZSTACK_3X0_VERSION = re.compile(r"^Z-Stack (?P<build>\d{8})$")


def _parse_zstack_3x0_version(node_info: NodeInfo) -> int | None:
    if node_info.version is None:
        return None

    match = _ZSTACK_3X0_VERSION.match(node_info.version)
    if match is None:
        return None

    return int(match.group("build"))


_FIRMWARE_FAMILIES: tuple[_FirmwareFamily, ...] = (
    _FirmwareFamily(
        radio_type=RadioType.znp,
        parse_version=_parse_zstack_3x0_version,
        format_version=str,
        problems=(
            _KnownProblem(
                problem=CoordinatorFirmwareProblem.ZSTACK_ENDPOINT_PROFILE_FILTER,
                fixed_in=20210708,
            ),
            _KnownProblem(
                problem=CoordinatorFirmwareProblem.ZSTACK_NO_XIAOMI_MANUFACTURER_CODE,
                fixed_in=20211217,
            ),
        ),
    ),
)


@dataclass(frozen=True, kw_only=True)
class OutdatedCoordinatorFirmware:
    """The coordinator runs firmware with known problems."""

    radio_type: RadioType
    current_version: str
    # The oldest build that fixes all of `problems`
    minimum_version: str
    problems: tuple[CoordinatorFirmwareProblem, ...]


def check_coordinator_firmware(
    radio_type: RadioType, node_info: NodeInfo
) -> OutdatedCoordinatorFirmware | None:
    """Return the known problems of the coordinator's firmware, if there are any."""
    for family in _FIRMWARE_FAMILIES:
        if family.radio_type is not radio_type:
            continue

        # The families of a radio type must not parse the same versions: the first
        # family that parses the version decides
        build = family.parse_version(node_info)
        if build is None:
            continue

        problems = [known for known in family.problems if build < known.fixed_in]
        if not problems:
            return None

        assert node_info.version is not None
        return OutdatedCoordinatorFirmware(
            radio_type=radio_type,
            current_version=node_info.version,
            minimum_version=family.format_version(
                max(known.fixed_in for known in problems)
            ),
            problems=tuple(known.problem for known in problems),
        )

    return None
