"""Support for ZHA sirens."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
from enum import Enum, IntFlag
from typing import TYPE_CHECKING, Any

from zigpy.profiles import zha
from zigpy.zcl.clusters.security import (
    IasWd,
    SirenLevel,
    Squawk,
    SquawkMode,
    Strobe,
    StrobeLevel,
    WarningMode,
    WarningType,
)

from zha.application import Platform
from zha.application.helpers import raise_for_command_status
from zha.application.platforms import (
    BaseEntityState,
    ClusterConfig,
    ClusterMatch,
    PlatformEntity,
    PlatformFeatureGroup,
    ZclPlatformEntity,
    register_entity,
)
from zha.quirks import SIREN_BASIC

if TYPE_CHECKING:
    from zha.zigbee.device import Device
    from zha.zigbee.endpoint import Endpoint

DEFAULT_DURATION = 5  # seconds


class SirenEntityFeature(IntFlag):
    """Supported features of the siren entity."""

    TURN_ON = 1
    TURN_OFF = 2
    TONES = 4
    VOLUME_SET = 8
    DURATION = 16


@dataclass(frozen=True, kw_only=True)
class SirenState(BaseEntityState):
    """State for siren entities."""

    is_on: bool
    available_tones: dict[int, str]
    supported_features: SirenEntityFeature


class BaseSiren(PlatformEntity, ABC):
    """Abstract base class for ZHA siren entities."""

    PLATFORM = Platform.SIREN

    _attr_is_on: bool = False
    _attr_available_tones: dict[int, str]
    _attr_supported_features: SirenEntityFeature

    @property
    def state(self) -> SirenState:
        """Get the state of the siren."""
        return SirenState(
            **super().state.__dict__,
            is_on=self.is_on,
            available_tones=self.available_tones,
            supported_features=self.supported_features,
        )

    @property
    def is_on(self) -> bool:
        """Return true if the entity is on."""
        return self._attr_is_on

    @property
    def available_tones(self) -> dict[int, str]:
        """Return available tones."""
        return self._attr_available_tones

    @property
    def supported_features(self) -> SirenEntityFeature:
        """Return supported features."""
        return self._attr_supported_features

    @abstractmethod
    async def async_turn_on(
        self,
        duration: int | None = None,
        tone: int | None = None,
        volume_level: int | None = None,
        # These kwargs are ZHA extensions to the base HA entity signature
        strobe: int | None = None,
        strobe_duty_cycle: int | None = None,
        strobe_intensity: int | None = None,
    ) -> None:
        """Turn on siren."""

    @abstractmethod
    async def async_turn_off(self) -> None:
        """Turn off siren."""

    # This method is a ZHA extension to the base HA siren entity
    @abstractmethod
    async def async_squawk(
        self,
        *,
        mode: SquawkMode,
        strobe: int,
        squawk_level: int,
    ) -> None:
        """Issue a brief squawk pulse."""


class BaseZclSiren(BaseSiren, ZclPlatformEntity, ABC):
    """Base class for ZHA IAS WD siren entities with shared ZCL logic."""

    _off_listener: asyncio.TimerHandle | None
    _cluster_match = ClusterMatch(
        server_clusters=frozenset({IasWd.cluster_id}),
    )
    _server_cluster_config = {
        IasWd.cluster_id: ClusterConfig(
            bind=True,
        ),
    }

    def __init__(
        self,
        endpoint: Endpoint,
        device: Device,
        **kwargs: Any,
    ) -> None:
        """Init ZCL siren base."""
        self._off_listener = None

        legacy_discovery_unique_id = (
            f"{endpoint.device.ieee}-{endpoint.id}"
            if (
                endpoint.zigpy_endpoint.device_type == zha.DeviceType.IAS_WARNING_DEVICE
            )
            else f"{endpoint.device.ieee}-{endpoint.id}-{int(IasWd.cluster_id)}"
        )

        super().__init__(
            endpoint=endpoint,
            device=device,
            legacy_discovery_unique_id=legacy_discovery_unique_id,
            **kwargs,
        )

    def _cancel_off_listener(self) -> None:
        """Cancel and clean up the off listener."""
        if self._off_listener:
            self._off_listener.cancel()

            with contextlib.suppress(ValueError):
                self._tracked_handles.remove(self._off_listener)

            self._off_listener = None

    async def async_turn_off(self) -> None:
        """Turn off siren."""
        warning = WarningType(
            mode=WarningMode.Stop,
            strobe=Strobe.No_strobe,
            level=SirenLevel.High_level_sound,
        )
        result = await self._cluster.start_warning(
            warning=warning,
            warning_duration=5,
            strobe_duty_cycle=0,
            strobe_level=StrobeLevel.High_level_strobe,
        )
        raise_for_command_status(result, "turn off siren")
        self._cancel_off_listener()
        self._attr_is_on = False
        self.maybe_emit_state_changed_event()

    async def async_squawk(
        self,
        *,
        mode: SquawkMode,
        strobe: int,
        squawk_level: int,
    ) -> None:
        """Issue an IAS WD squawk command."""
        squawk = Squawk(
            mode=mode,
            strobe=strobe,
            level=squawk_level,
        )
        result = await self._cluster.squawk(squawk=squawk)
        raise_for_command_status(result, "send siren squawk")

    def _async_set_off(self) -> None:
        """Set is_on to False and write HA state."""
        self._attr_is_on = False
        self._cancel_off_listener()
        self.maybe_emit_state_changed_event()


@register_entity(IasWd.cluster_id)
class AdvancedSiren(BaseZclSiren):
    """Representation of a ZHA siren with full tone, level, and strobe support."""

    _attr_fallback_name: str = "Siren"
    _attr_primary_weight = 4

    _cluster_match = ClusterMatch(
        server_clusters=frozenset({IasWd.cluster_id}),
        feature_priority=(PlatformFeatureGroup.SIREN, 0),
    )

    defaults: dict[type[Enum], Enum | None]

    # The defaults are set through the select entities of the same cluster and exist
    # only on the host. They are stored by the name of their enum, as member values.
    _persisted_state_fields = ("WarningMode", "SirenLevel", "Strobe", "StrobeLevel")

    def __init__(
        self,
        endpoint: Endpoint,
        device: Device,
        **kwargs: Any,
    ) -> None:
        """Init this siren."""
        super().__init__(endpoint=endpoint, device=device, **kwargs)
        self._attr_supported_features = (
            SirenEntityFeature.TURN_ON
            | SirenEntityFeature.TURN_OFF
            | SirenEntityFeature.DURATION
            | SirenEntityFeature.VOLUME_SET
            | SirenEntityFeature.TONES
        )
        self._attr_available_tones: dict[int, str] = {
            WarningMode.Burglar: "Burglar",
            WarningMode.Fire: "Fire",
            WarningMode.Emergency: "Emergency",
            WarningMode.Police_Panic: "Police Panic",
            WarningMode.Fire_Panic: "Fire Panic",
            WarningMode.Emergency_Panic: "Emergency Panic",
        }
        self.defaults = {
            WarningMode: None,
            SirenLevel: None,
            Strobe: None,
            StrobeLevel: None,
        }

    def _dump_persisted_state(self) -> dict[str, Any]:
        """Return the siren defaults as a JSON-compatible record."""
        return {
            enum.__name__: None if value is None else int(value.value)
            for enum, value in self.defaults.items()
        }

    def _apply_persisted_state(self, record: Mapping[str, Any]) -> frozenset[str]:
        """Apply stored siren defaults and return the names of those restored."""
        restored = set()

        for enum in self.defaults:
            name = enum.__name__

            if name not in record:
                continue

            value = record[name]

            if value is None:
                self.defaults[enum] = None
            elif type(value) is int and any(member.value == value for member in enum):
                # Checked first: zigpy enums make up members for undefined values
                self.defaults[enum] = enum(value)
            else:
                continue

            restored.add(name)

        return frozenset(restored)

    async def async_turn_on(
        self,
        duration: int | None = None,
        tone: int | None = None,
        volume_level: int | None = None,
        # These kwargs are ZHA extensions to the base HA entity signature
        strobe: int | None = None,
        strobe_duty_cycle: int | None = None,
        strobe_intensity: int | None = None,
    ) -> None:
        """Turn on siren."""
        tone_default = self.defaults[WarningMode]
        siren_tone = (
            tone_default.value if tone_default is not None else WarningMode.Emergency
        )
        level_default = self.defaults[SirenLevel]
        siren_level = (
            level_default.value
            if level_default is not None
            else SirenLevel.High_level_sound
        )
        strobe_default = self.defaults[Strobe]
        should_strobe = (
            strobe_default.value if strobe_default is not None else Strobe.No_strobe
        )
        strobe_level_default = self.defaults[StrobeLevel]
        strobe_level = (
            strobe_level_default.value
            if strobe_level_default is not None
            else StrobeLevel.High_level_strobe
        )
        siren_duration = DEFAULT_DURATION
        if duration is not None:
            siren_duration = duration
        if tone is not None:
            siren_tone = tone
        if volume_level is not None:
            siren_level = int(volume_level)
        if strobe is not None:
            should_strobe = strobe
        if strobe_intensity is not None:
            strobe_level = strobe_intensity
        duty_cycle = (
            strobe_duty_cycle
            if strobe_duty_cycle is not None
            else (50 if should_strobe else 0)
        )

        warning = WarningType(
            mode=siren_tone,
            strobe=should_strobe,
            level=siren_level,
        )
        result = await self._cluster.start_warning(
            warning=warning,
            warning_duration=siren_duration,
            strobe_duty_cycle=duty_cycle,
            strobe_level=strobe_level,
        )
        raise_for_command_status(result, "turn on siren")
        # Replace the previous off timer only once the command went out: a failed
        # command keeps it, and of overlapping calls the last one to finish wins
        self._cancel_off_listener()
        self._attr_is_on = True
        self._off_listener = asyncio.get_running_loop().call_later(
            siren_duration, self._async_set_off
        )
        self._tracked_handles.append(self._off_listener)
        self.maybe_emit_state_changed_event()


@register_entity(IasWd.cluster_id)
class BasicSiren(BaseZclSiren):
    """Representation of a basic ZHA siren with fixed tone, level, and strobe."""

    _attr_fallback_name: str = "Siren"
    _attr_primary_weight = 4

    _cluster_match = ClusterMatch(
        server_clusters=frozenset({IasWd.cluster_id}),
        exposed_features=frozenset({SIREN_BASIC}),
        feature_priority=(PlatformFeatureGroup.SIREN, 1),
    )

    def __init__(
        self,
        endpoint: Endpoint,
        device: Device,
        **kwargs: Any,
    ) -> None:
        """Init this basic siren."""
        super().__init__(endpoint=endpoint, device=device, **kwargs)
        self._attr_supported_features = (
            SirenEntityFeature.TURN_ON
            | SirenEntityFeature.TURN_OFF
            | SirenEntityFeature.DURATION
        )
        self._attr_available_tones: dict[int, str] = {}

    async def async_turn_on(
        self,
        duration: int | None = None,
        tone: int | None = None,
        volume_level: int | None = None,
        # These kwargs are ZHA extensions to the base HA entity signature
        strobe: int | None = None,
        strobe_duty_cycle: int | None = None,
        strobe_intensity: int | None = None,
    ) -> None:
        """Turn on siren with fixed tone, level, and strobe."""
        siren_duration = duration if duration is not None else DEFAULT_DURATION

        warning = WarningType(
            # some Frient sensors send INVALID_VALUE for EMERGENCY
            mode=WarningMode.Burglar,
            strobe=Strobe.No_strobe,
            level=SirenLevel.High_level_sound,
        )
        result = await self._cluster.start_warning(
            warning=warning,
            warning_duration=siren_duration,
            strobe_duty_cycle=0,
            strobe_level=StrobeLevel.High_level_strobe,
        )
        raise_for_command_status(result, "turn on siren")
        # Replace the previous off timer only once the command went out: a failed
        # command keeps it, and of overlapping calls the last one to finish wins
        self._cancel_off_listener()
        self._attr_is_on = True
        self._off_listener = asyncio.get_running_loop().call_later(
            siren_duration, self._async_set_off
        )
        self._tracked_handles.append(self._off_listener)
        self.maybe_emit_state_changed_event()
