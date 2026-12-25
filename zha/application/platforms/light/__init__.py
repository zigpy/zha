"""Lights on Zigbee Home Automation networks."""

# pylint: disable=too-many-lines

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections import Counter
import contextlib
import dataclasses
import itertools
import logging
from typing import TYPE_CHECKING, Any

from zigpy.zcl import (
    AttributeReadEvent,
    AttributeReportedEvent,
    AttributeUpdatedEvent,
    AttributeWrittenEvent,
    ReportingConfig,
)
from zigpy.zcl.clusters.general import Identify, LevelControl, OnOff
from zigpy.zcl.clusters.lighting import Color, ColorCapabilities, Options
from zigpy.zcl.foundation import Status

from zha.application import Platform
from zha.application.helpers import safe_read
from zha.application.platforms import (
    DEFAULT_UPDATE_GROUP_FROM_CHILD_DELAY,
    AttrConfig,
    BaseEntity,
    BaseEntityState,
    ClusterConfig,
    ClusterMatch,
    EntityCategory,
    GroupEntity,
    PlatformEntity,
    PlatformFeatureGroup,
    ZclPlatformEntity,
    register_entity,
    register_group_entity,
)
from zha.application.platforms.helpers import (
    find_state_attributes,
    mean_tuple,
    reduce_attribute,
)
from zha.application.platforms.light.const import (
    ASSUME_UPDATE_GROUP_FROM_CHILD_DELAY,
    ATTR_BRIGHTNESS,
    ATTR_COLOR_MODE,
    ATTR_COLOR_TEMP,
    ATTR_EFFECT,
    ATTR_EFFECT_LIST,
    ATTR_MAX_MIREDS,
    ATTR_MIN_MIREDS,
    ATTR_SUPPORTED_COLOR_MODES,
    ATTR_SUPPORTED_FEATURES,
    ATTR_XY_COLOR,
    DEFAULT_EXTRA_TRANSITION_DELAY_LONG,
    DEFAULT_EXTRA_TRANSITION_DELAY_SHORT,
    DEFAULT_LONG_TRANSITION_TIME,
    DEFAULT_MIN_BRIGHTNESS,
    DEFAULT_MIN_TRANSITION_MANUFACTURERS,
    DEFAULT_ON_OFF_TRANSITION,
    EFFECT_COLORLOOP,
    EFFECT_OFF,
    FLASH_EFFECTS,
    LIGHT_PROFILE_DEVICE_TYPES,
    ColorMode,
    FlashMode,
    LightEntityFeature,
)
from zha.application.platforms.light.helpers import (
    filter_supported_color_modes,
    is_brightness_supported,
)
from zha.debounce import Debouncer
from zha.decorators import periodic

if TYPE_CHECKING:
    from zha.application.gateway import Gateway
    from zha.zigbee.device import BaseDevice, Device
    from zha.zigbee.endpoint import Endpoint
    from zha.zigbee.group import Group

_LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True, kw_only=True)
class LightState(BaseEntityState):
    """State for light entities."""

    on: bool | None
    brightness: int | None
    xy_color: tuple[float, float] | None
    color_temp: int | None
    effect_list: list[str] | None
    effect: str
    supported_features: LightEntityFeature
    color_mode: ColorMode | None
    supported_color_modes: set[ColorMode]
    off_with_transition: bool
    off_brightness: int | None
    min_mireds: int | None
    max_mireds: int | None


class BaseLight(BaseEntity, ABC):
    """Operations common to all light entities."""

    PLATFORM = Platform.LIGHT
    _attr_primary_weight = 10

    def __init__(self, *args, **kwargs):
        """Initialize the light."""
        super().__init__(*args, **kwargs)
        self._min_mireds: int | None = 153
        self._max_mireds: int | None = 500
        self._xy_color: tuple[float, float] | None = None
        self._color_mode = ColorMode.UNKNOWN  # Set by subclasses
        self._color_temp: int | None = None
        self._supported_features: LightEntityFeature = LightEntityFeature(0)
        self._state: bool | None
        self._brightness: int | None = None
        self._off_with_transition: bool = False
        self._off_brightness: int | None = None
        self._effect_list: list[str] | None = None
        self._effect: str = EFFECT_OFF
        self._supported_color_modes: set[ColorMode] = set()

    @property
    def state(self) -> LightState:
        """Return the state of the light."""
        return LightState(
            **super().state.__dict__,
            on=self.is_on,
            brightness=self.brightness,
            xy_color=self.xy_color,
            color_temp=self.color_temp,
            effect_list=self.effect_list,
            effect=self.effect,
            supported_features=self.supported_features,
            color_mode=self.color_mode,
            supported_color_modes=self.supported_color_modes,
            off_with_transition=self._off_with_transition,
            off_brightness=self._off_brightness,
            min_mireds=self.min_mireds,
            max_mireds=self.max_mireds,
        )

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the xy color value [float, float]."""
        return self._xy_color

    @property
    def color_temp(self) -> int | None:
        """Return the CT color value in mireds."""
        return self._color_temp

    @property
    def color_mode(self) -> ColorMode | None:
        """Return the color mode."""
        return self._color_mode

    @property
    def effect_list(self) -> list[str] | None:
        """Return the list of supported effects."""
        return self._effect_list

    @property
    def effect(self) -> str:
        """Return the current effect."""
        return self._effect

    @property
    def supported_features(self) -> LightEntityFeature:
        """Flag supported features."""
        return self._supported_features

    @property
    def supported_color_modes(self) -> set[ColorMode]:
        """Flag supported color modes."""
        return self._supported_color_modes

    @property
    def is_on(self) -> bool:
        """Return true if entity is on."""
        if self._state is None:
            return False
        return self._state

    @property
    def brightness(self) -> int | None:
        """Return the brightness of this light."""
        return self._brightness

    @property
    def min_mireds(self) -> int | None:
        """Return the coldest color_temp that this light supports."""
        return self._min_mireds

    @property
    def max_mireds(self) -> int | None:
        """Return the warmest color_temp that this light supports."""
        return self._max_mireds

    @abstractmethod
    async def async_turn_on(
        self,
        *,
        transition: float | None = None,
        brightness: int | None = None,
        effect: str | None = None,
        flash: FlashMode | None = None,
        color_temp: int | None = None,
        xy_color: tuple[float, float] | None = None,
    ) -> None:
        """Turn the entity on."""

    @abstractmethod
    async def async_turn_off(self, *, transition: float | None = None) -> None:
        """Turn the entity off."""

    def restore_external_state_attributes(
        self,
        *,
        state: bool | None,
        off_with_transition: bool | None,
        off_brightness: int | None,
        brightness: int | None,
        color_temp: int | None,
        xy_color: tuple[float, float] | None,
        color_mode: ColorMode | None,
        effect: str | None,
    ) -> None:
        """Restore extra state attributes that are stored outside of the ZCL cache."""
        if state is not None:
            self._state = state
        if off_with_transition is not None:
            self._off_with_transition = off_with_transition
        if off_brightness is not None:
            self._off_brightness = off_brightness
        if brightness is not None:
            self._brightness = brightness
        if color_temp is not None:
            self._color_temp = color_temp
        if xy_color is not None:
            self._xy_color = xy_color
        # Older persisted states may contain a color_mode not in supported modes
        if color_mode is not None and color_mode in self._supported_color_modes:
            self._color_mode = color_mode
        if effect is not None:
            self._effect = effect


DEFAULT_COORDINATOR_LED_XY_COLOR = (0.3127, 0.3290)
DEFAULT_COORDINATOR_LED_BRIGHTNESS = 75


def _clamp_rgb_channel(value: float) -> int:
    """Clamp an RGB channel to an 8-bit integer."""
    return max(0, min(255, int(round(value))))


def _xy_brightness_to_rgb(x: float, y: float, brightness: int) -> tuple[int, int, int]:
    """Convert XY + brightness into an RGB tuple."""
    if y <= 0 or brightness <= 0:
        return (0, 0, 0)

    y_luma = 1.0
    x_tristimulus = (y_luma / y) * x
    z_tristimulus = (y_luma / y) * (1 - x - y)

    red = (x_tristimulus * 1.656492) - (y_luma * 0.354851) - (z_tristimulus * 0.255038)
    green = (
        -(x_tristimulus * 0.707196) + (y_luma * 1.655397) + (z_tristimulus * 0.036152)
    )
    blue = (x_tristimulus * 0.051713) - (y_luma * 0.121364) + (z_tristimulus * 1.01153)

    if red > blue and red > green and red > 1.0:
        green /= red
        blue /= red
        red = 1.0
    elif green > blue and green > red and green > 1.0:
        red /= green
        blue /= green
        green = 1.0
    elif blue > red and blue > green and blue > 1.0:
        red /= blue
        green /= blue
        blue = 1.0

    def gamma_correct(value: float) -> float:
        value = max(0.0, value)
        if value <= 0.0031308:
            return 12.92 * value
        return (1.055 * pow(value, 1 / 2.4)) - 0.055

    scale = min(255, brightness) / 255
    return (
        _clamp_rgb_channel(gamma_correct(red) * 255 * scale),
        _clamp_rgb_channel(gamma_correct(green) * 255 * scale),
        _clamp_rgb_channel(gamma_correct(blue) * 255 * scale),
    )


class CoordinatorLED(BaseLight, PlatformEntity):
    """Coordinator LED control exposed through bellows XNCP."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_fallback_name = "Coordinator LED"
    _attr_primary = False

    def __init__(self, device: BaseDevice) -> None:
        """Init the coordinator LED entity."""
        slugified_device_id = device.unique_id.replace(":", "-")
        super().__init__(device, unique_id=f"{slugified_device_id}_coordinator_led")
        self._state = False
        self._brightness = DEFAULT_COORDINATOR_LED_BRIGHTNESS
        self._color_mode = ColorMode.XY
        self._supported_color_modes = {ColorMode.XY}
        self._xy_color = DEFAULT_COORDINATOR_LED_XY_COLOR
        self._restore_on_startup = False

    def on_add(self) -> None:
        """Run when entity is added."""
        super().on_add()
        self._schedule_restore_turn_on()

    def restore_external_state_attributes(
        self,
        *,
        state: bool | None,
        off_with_transition: bool | None,
        off_brightness: int | None,
        brightness: int | None,
        color_temp: int | None,
        xy_color: tuple[float, float] | None,
        color_mode: ColorMode | None,
        effect: str | None,
    ) -> None:
        """Restore coordinator LED state and replay the last on-state optimistically."""
        super().restore_external_state_attributes(
            state=False,
            off_with_transition=off_with_transition,
            off_brightness=off_brightness,
            brightness=brightness,
            color_temp=color_temp,
            xy_color=xy_color,
            color_mode=color_mode,
            effect=effect,
        )
        self._restore_on_startup = bool(state)
        self._schedule_restore_turn_on()

    def _schedule_restore_turn_on(self) -> None:
        """Replay the restored LED state after startup."""
        if not self._restore_on_startup or not self.available:
            return

        self._restore_on_startup = False
        task = self._device.gateway.async_create_task(
            self._async_restore_turn_on(),
            name=f"{self.unique_id}_restore_turn_on",
        )
        self._tracked_tasks.append(task)

        def remove_task(done_task: asyncio.Task) -> None:
            with contextlib.suppress(ValueError):
                self._tracked_tasks.remove(done_task)

        task.add_done_callback(remove_task)

    async def _async_restore_turn_on(self) -> None:
        """Restore the last known LED state after startup."""
        try:
            await self.async_turn_on(
                brightness=self._brightness,
                xy_color=self._xy_color,
            )
        except Exception:  # pylint: disable=broad-except
            self.error("Failed to restore coordinator LED state", exc_info=True)

    def _resolve_led_color(
        self,
        brightness: int | None,
        xy_color: tuple[float, float] | None,
    ) -> tuple[int, tuple[float, float], tuple[int, int, int]]:
        """Resolve brightness, XY color and the RGB value to send, without mutating state."""
        if brightness is not None:
            target_brightness = max(DEFAULT_MIN_BRIGHTNESS, min(255, brightness))
        elif self._brightness is None:
            target_brightness = DEFAULT_COORDINATOR_LED_BRIGHTNESS
        else:
            target_brightness = self._brightness

        target_xy = xy_color or self._xy_color or DEFAULT_COORDINATOR_LED_XY_COLOR
        rgb = _xy_brightness_to_rgb(target_xy[0], target_xy[1], target_brightness)
        return target_brightness, target_xy, rgb

    async def _async_set_led_state(self, red: int, green: int, blue: int) -> None:
        """Send the LED state to the coordinator."""
        ezsp = getattr(self._device.gateway.application_controller, "_ezsp", None)
        if ezsp is None or not hasattr(ezsp, "xncp_set_led_state"):
            raise RuntimeError("Coordinator does not expose XNCP LED control")

        await ezsp.xncp_set_led_state(red=red, green=green, blue=blue)

    async def async_turn_on(
        self,
        *,
        transition: float | None = None,
        brightness: int | None = None,
        effect: str | None = None,
        flash: FlashMode | None = None,
        color_temp: int | None = None,
        xy_color: tuple[float, float] | None = None,
    ) -> None:
        """Turn the entity on."""

        resolved_xy_color: tuple[float, float] | None = None
        if xy_color is not None:
            resolved_xy_color = (float(xy_color[0]), float(xy_color[1]))

        target_brightness, target_xy, (red, green, blue) = self._resolve_led_color(
            brightness, resolved_xy_color
        )
        await self._async_set_led_state(red=red, green=green, blue=blue)

        # Only commit the new values once the adapter accepted them
        self._brightness = target_brightness
        self._xy_color = target_xy
        self._state = True
        self.maybe_emit_state_changed_event()

    async def async_turn_off(self, *, transition: float | None = None) -> None:
        """Turn the entity off."""
        await self._async_set_led_state(red=0, green=0, blue=0)
        self._state = False
        self.maybe_emit_state_changed_event()


class BaseSharedLight(BaseLight):
    """Operations common to all light entities."""

    _FORCE_ON = False
    _DEFAULT_MIN_TRANSITION_TIME: float = 0

    def __init__(self, *args, **kwargs):
        """Initialize the light."""
        super().__init__(*args, **kwargs)
        self._zha_config_transition: float = self._DEFAULT_MIN_TRANSITION_TIME
        self._zha_config_enhanced_light_transition: bool = False
        self._zha_config_enable_light_transitioning_flag: bool = True
        self._on_off_cluster = None
        self._level_cluster = None
        self._color_cluster = None
        self._identify_cluster = None
        self._transitioning_individual: bool = False
        self._transitioning_group: bool = False
        self._transition_listener: asyncio.TimerHandle | None = None
        self._transition_brightness_buffer: int | None = None

        self._internal_supported_color_modes: set[ColorMode] = set()

    @property
    def _color_capabilities(self) -> ColorCapabilities:
        """Return ZCL color capabilities of the light."""
        if self._color_cluster is None:
            return Color.ColorCapabilities.XY_attributes
        color_capabilities = self._color_cluster.get(
            Color.AttributeDefs.color_capabilities.name
        )
        if color_capabilities is None:
            return Color.ColorCapabilities.XY_attributes
        return Color.ColorCapabilities(color_capabilities)

    @property
    def _color_temperature(self) -> int | None:
        if self._color_cluster is None:
            return None
        return self._color_cluster.get(Color.AttributeDefs.color_temperature.name)

    @property
    def _color_xy_supported(self) -> bool:
        return Color.ColorCapabilities.XY_attributes in self._color_capabilities

    @property
    def _color_temp_supported(self) -> bool:
        return (
            Color.ColorCapabilities.Color_temperature in self._color_capabilities
        ) or self._color_temperature is not None

    @property
    def _color_loop_supported(self) -> bool:
        return Color.ColorCapabilities.Color_loop in self._color_capabilities

    @property
    def _color_options(self) -> Options:
        if self._color_cluster is None:
            return Color.Options(0)
        return Color.Options(
            self._color_cluster.get(Color.AttributeDefs.options.name, 0)
        )

    @property
    def _execute_if_off_supported(self) -> bool:
        return Color.Options.Execute_if_off in self._color_options

    _COLOR_MIN_MIREDS = 153
    _COLOR_MAX_MIREDS = 500

    @property
    def _color_min_mireds(self) -> int:
        if self._color_cluster is None:
            return self._COLOR_MIN_MIREDS
        min_mireds = self._color_cluster.get(
            Color.AttributeDefs.color_temp_physical_min.name, self._COLOR_MIN_MIREDS
        )
        if min_mireds == 0:
            min_mireds = self._COLOR_MIN_MIREDS
        return min_mireds

    @property
    def _color_max_mireds(self) -> int:
        if self._color_cluster is None:
            return self._COLOR_MAX_MIREDS
        max_mireds = self._color_cluster.get(
            Color.AttributeDefs.color_temp_physical_max.name, self._COLOR_MAX_MIREDS
        )
        if max_mireds == 0:
            max_mireds = self._COLOR_MAX_MIREDS
        return max_mireds

    @property
    @abstractmethod
    def _gateway(self) -> Gateway:
        """Return the gateway."""

    @property
    def state(self) -> LightState:
        """Return the state of the light."""
        return dataclasses.replace(
            super().state,
            # XXX: for backwards compatibility
            supported_color_modes=self._internal_supported_color_modes,
        )

    def recompute_capabilities(self) -> None:
        """Recompute supported features and color modes."""
        super().recompute_capabilities()
        light_options = self._gateway.config.config.light_options
        self._zha_config_transition = light_options.default_light_transition
        self._zha_config_enhanced_light_transition = (
            light_options.enable_enhanced_light_transition
        )
        self._zha_config_enable_light_transitioning_flag = (
            light_options.enable_light_transitioning_flag
        )

    async def async_turn_on(
        self,
        *,
        transition: float | None = None,
        brightness: int | None = None,
        effect: str | None = None,
        flash: FlashMode | None = None,
        color_temp: int | None = None,
        xy_color: tuple[float, float] | None = None,
    ) -> None:
        """Turn the entity on."""
        duration = (
            transition if transition is not None else self._zha_config_transition
        ) or (
            # if 0 is passed in some devices still need the minimum default
            self._DEFAULT_MIN_TRANSITION_TIME
        )

        execute_if_off_supported = (
            self._GROUP_SUPPORTS_EXECUTE_IF_OFF
            if isinstance(self, LightGroup)
            else (self._color_cluster is not None and self._execute_if_off_supported)
        )

        # A device theoretically could lie about having brightness support and omit the
        # actual LevelControl cluster needed to control it
        brightness_supported = (
            is_brightness_supported(self._internal_supported_color_modes)
            and self._level_cluster is not None
        )

        set_transition_flag = (
            brightness_supported or color_temp is not None or xy_color is not None
        ) and self._zha_config_enable_light_transitioning_flag
        transition_time = (
            (
                duration + DEFAULT_EXTRA_TRANSITION_DELAY_SHORT
                if (
                    (brightness is not None or transition is not None)
                    and brightness_supported
                    or (self._off_with_transition and self._off_brightness is not None)
                    or color_temp is not None
                    or xy_color is not None
                )
                else DEFAULT_ON_OFF_TRANSITION + DEFAULT_EXTRA_TRANSITION_DELAY_SHORT
            )
            if set_transition_flag
            else 0
        )

        # If we need to pause attribute report parsing, we'll do so here.
        # After successful calls, we later start a timer to unset the flag after
        # transition_time.
        # - On an error on the first move to level call, we unset the flag immediately
        #   if no previous timer is running.
        # - On an error on subsequent calls, we start the transition timer,
        #   as a brightness call might have come through.
        if set_transition_flag:
            self.async_transition_set_flag()

        try:
            await self._async_turn_on_impl(
                transition=transition,
                brightness=brightness,
                effect=effect,
                flash=flash,
                color_temp=color_temp,
                xy_color=xy_color,
                duration=duration,
                execute_if_off_supported=execute_if_off_supported,
                brightness_supported=brightness_supported,
                set_transition_flag=set_transition_flag,
                transition_time=transition_time,
            )
        finally:
            # If the task was cancelled (e.g. by a mode: restart automation) before
            # the transition timer was started, clean up the transitioning flag so
            # the light does not get stuck in a transitioning state indefinitely.
            self._async_cleanup_transition_if_stuck(set_transition_flag)

    async def _async_turn_on_impl(  # noqa: C901
        self,
        *,
        transition: float | None,
        brightness: int | None,
        effect: str | None,
        flash: FlashMode | None,
        color_temp: int | None,
        xy_color: tuple[float, float] | None,
        duration: float,
        execute_if_off_supported: bool,
        brightness_supported: bool,
        set_transition_flag: bool,
        transition_time: float,
    ) -> None:
        """Implement the turn on logic."""
        # If the light is currently off but a turn_on call with a color/temperature is
        # sent, the light needs to be turned on first at a low brightness level where
        # the light is immediately transitioned to the correct color. Afterwards, the
        # transition is only from the low brightness to the new brightness.
        # Otherwise, the transition is from the color the light had before being turned
        # on to the new color. This can look especially bad with transitions longer than
        # a second. We do not want to do this for devices that need to be forced to use
        # the on command because we would end up with 4 commands sent:
        # move to level, on, color, move to level... We also will not set this
        # if the bulb is already in the desired color mode with the desired color
        # or color temperature.
        new_color_provided_while_off = (
            self._zha_config_enhanced_light_transition
            and not self._FORCE_ON
            and not self._state
            and (
                (
                    color_temp is not None
                    and (
                        self._color_temp != color_temp
                        or self._color_mode != ColorMode.COLOR_TEMP
                    )
                )
                or (
                    xy_color is not None
                    and (self._xy_color != xy_color or self._color_mode != ColorMode.XY)
                )
            )
            and brightness_supported
            and not execute_if_off_supported
        )

        if (
            brightness is None
            and (self._off_with_transition or new_color_provided_while_off)
            and self._off_brightness is not None
        ):
            brightness = self._off_brightness

        if brightness is not None:
            level = min(254, brightness)
        else:
            level = self._brightness or 254

        t_log = {}

        if new_color_provided_while_off:
            assert self._level_cluster is not None

            # If the light is currently off, we first need to turn it on at a low
            # brightness level with no transition.
            # After that, we set it to the desired color/temperature with no transition.
            result = await self._level_cluster.move_to_level_with_on_off(
                level=DEFAULT_MIN_BRIGHTNESS,
                transition_time=int(10 * self._DEFAULT_MIN_TRANSITION_TIME),
            )
            t_log["move_to_level_with_on_off"] = result
            if result[1] is not Status.SUCCESS:
                # First 'move to level' call failed, so if the transitioning delay
                # isn't running from a previous call,
                # the flag can be unset immediately
                if set_transition_flag and not self._transition_listener:
                    self.async_transition_complete()
                self.debug("turned on: %s", t_log)
                return
            # Currently only setting it to "on", as the correct level state will
            # be set at the second move_to_level call
            self._state = True

        if execute_if_off_supported:
            self.debug("handling color commands before turning on/level")
            if not await self.async_handle_color_commands(
                color_temp,
                duration,  # duration is ignored by lights when off
                xy_color,
                new_color_provided_while_off,
                t_log,
            ):
                # Color calls before on/level calls failed,
                # so if the transitioning delay isn't running from a previous call,
                # the flag can be unset immediately
                if set_transition_flag and not self._transition_listener:
                    self.async_transition_complete()
                self.debug("turned on: %s", t_log)
                return

        if (
            (brightness is not None or transition is not None)
            and not new_color_provided_while_off
            and brightness_supported
        ):
            assert self._level_cluster is not None

            result = await self._level_cluster.move_to_level_with_on_off(
                level=level,
                transition_time=int(10 * duration),
            )
            t_log["move_to_level_with_on_off"] = result
            if result[1] is not Status.SUCCESS:
                # First 'move to level' call failed, so if the transitioning delay
                # isn't running from a previous call, the flag can be unset immediately
                if set_transition_flag and not self._transition_listener:
                    self.async_transition_complete()
                self.debug("turned on: %s", t_log)
                return
            self._state = bool(level)
            if level:
                self._brightness = level

        if (
            (brightness is None and transition is None)
            and not new_color_provided_while_off
            or (self._FORCE_ON and brightness != 0)
        ):
            assert self._on_off_cluster is not None

            # since FORCE_ON lights don't turn on with move_to_level_with_on_off,
            # we should call the on command on the on_off cluster
            # if brightness is not 0.
            result = await self._on_off_cluster.on()
            t_log["on_off"] = result
            if result[1] is not Status.SUCCESS:
                # 'On' call failed, but as brightness may still transition
                # (for FORCE_ON lights), we start the timer to unset the flag after
                # the transition_time if necessary.
                self.async_transition_start_timer(transition_time)
                self.debug("turned on: %s", t_log)
                return
            self._state = True

        if not execute_if_off_supported:
            self.debug("handling color commands after turning on/level")
            if not await self.async_handle_color_commands(
                color_temp,
                duration,
                xy_color,
                new_color_provided_while_off,
                t_log,
            ):
                # Color calls failed, but as brightness may still transition,
                # we start the timer to unset the flag
                self.async_transition_start_timer(transition_time)
                self.debug("turned on: %s", t_log)
                return

        if new_color_provided_while_off:
            assert self._level_cluster is not None

            # The light has the correct color, so we can now transition
            # it to the correct brightness level.
            result = await self._level_cluster.move_to_level(
                level=level, transition_time=int(10 * duration)
            )
            t_log["move_to_level_if_color"] = result
            if result[1] is not Status.SUCCESS:
                # Second 'move to level' call failed; the light is on but at the
                # wrong brightness. If no previous timer is running, unset the flag
                # immediately so attribute reports are not ignored indefinitely.
                if set_transition_flag and not self._transition_listener:
                    self.async_transition_complete()
                self.debug("turned on: %s", t_log)
                return
            self._state = bool(level)
            if level:
                self._brightness = level

        # Our light is guaranteed to have just started the transitioning process
        # if necessary, so we start the delay for the transition (to stop parsing
        # attribute reports after the completed transition).
        self.async_transition_start_timer(transition_time)

        if self._color_cluster is not None:
            if effect == EFFECT_COLORLOOP:
                result = await self._color_cluster.color_loop_set(
                    update_flags=(
                        Color.ColorLoopUpdateFlags.Action
                        | Color.ColorLoopUpdateFlags.Direction
                        | Color.ColorLoopUpdateFlags.Time
                    ),
                    action=Color.ColorLoopAction.Activate_from_current_hue,
                    direction=Color.ColorLoopDirection.Increment,
                    time=transition if transition else 7,
                    start_hue=0,
                )
                t_log["color_loop_set"] = result
                self._effect = EFFECT_COLORLOOP
            elif self._effect == EFFECT_COLORLOOP and effect != EFFECT_COLORLOOP:
                result = await self._color_cluster.color_loop_set(
                    update_flags=Color.ColorLoopUpdateFlags.Action,
                    action=Color.ColorLoopAction.Deactivate,
                    direction=Color.ColorLoopDirection.Decrement,
                    time=0,
                    start_hue=0,
                )
                t_log["color_loop_set"] = result
                self._effect = EFFECT_OFF

        if flash is not None:
            assert self._identify_cluster is not None
            result = await self._identify_cluster.trigger_effect(
                effect_id=FLASH_EFFECTS[flash],
                effect_variant=Identify.EffectVariant.Default,
            )
            t_log["trigger_effect"] = result

        self._off_with_transition = False
        self._off_brightness = None
        self.debug("turned on: %s", t_log)
        self.maybe_emit_state_changed_event()

    async def async_turn_off(self, *, transition: float | None = None) -> None:
        """Turn the entity off."""
        brightness_supported = (
            is_brightness_supported(self._internal_supported_color_modes)
            and self._level_cluster is not None
        )

        transition_time = (
            transition or self._DEFAULT_MIN_TRANSITION_TIME
            if transition is not None
            else DEFAULT_ON_OFF_TRANSITION
        ) + DEFAULT_EXTRA_TRANSITION_DELAY_SHORT

        # Start pausing attribute report parsing, but not for on/off-only
        # lights (they have no transition to wait for, and a follow-up
        # turn_on would not clear the buffered off-report).
        set_transition_flag = (
            brightness_supported and self._zha_config_enable_light_transitioning_flag
        )
        if set_transition_flag:
            self.async_transition_set_flag()

        try:
            # is not none looks odd here, but it will override built in bulb
            # transition times if we pass 0 in here
            if transition is not None and brightness_supported:
                assert self._level_cluster is not None

                result = await self._level_cluster.move_to_level_with_on_off(
                    level=0,
                    transition_time=int(
                        10 * (transition or self._DEFAULT_MIN_TRANSITION_TIME)
                    ),
                )
            else:
                assert self._on_off_cluster is not None
                result = await self._on_off_cluster.off()

            # Pause parsing attribute reports until transition is complete
            if set_transition_flag:
                self.async_transition_start_timer(transition_time)
            self.debug("turned off: %s", result)
            if result[1] is not Status.SUCCESS:
                return
            self._state = False

            if brightness_supported and not self._off_with_transition:
                # store current brightness so that the next turn_on uses it:
                # when using "enhanced turn on"
                self._off_brightness = self._brightness
                if transition is not None:
                    # save for when calling turn_on without a brightness:
                    # current_level is set to 1 after transitioning to level 0,
                    # needed for correct state with light groups
                    self._brightness = 1
                    self._off_with_transition = transition is not None

            self.maybe_emit_state_changed_event()
        finally:
            # If the task was cancelled before the transition timer was started,
            # clean up the transitioning flag so the light does not get stuck.
            self._async_cleanup_transition_if_stuck(set_transition_flag)

    async def async_handle_color_commands(
        self,
        color_temp,
        duration,
        xy_color,
        new_color_provided_while_off,
        t_log,
    ):
        """Process ZCL color commands."""
        transition_time = (
            self._DEFAULT_MIN_TRANSITION_TIME
            if new_color_provided_while_off
            else duration
        )

        if color_temp is not None:
            assert self._color_cluster is not None

            result = await self._color_cluster.move_to_color_temp(
                color_temp_mireds=color_temp,
                transition_time=int(10 * transition_time),
            )
            t_log["move_to_color_temp"] = result
            if result[1] is not Status.SUCCESS:
                return False
            self._color_mode = ColorMode.COLOR_TEMP
            self._color_temp = color_temp
            self._xy_color = None

        if xy_color is not None:
            assert self._color_cluster is not None

            result = await self._color_cluster.move_to_color(
                color_x=int(xy_color[0] * 65535),
                color_y=int(xy_color[1] * 65535),
                transition_time=int(10 * transition_time),
            )
            t_log["move_to_color"] = result
            if result[1] is not Status.SUCCESS:
                return False
            self._color_mode = ColorMode.XY
            self._xy_color = xy_color
            self._color_temp = None

        return True

    @property
    def is_transitioning(self) -> bool:
        """Return if the light is transitioning."""
        return self._transitioning_individual or self._transitioning_group

    def async_transition_set_flag(self) -> None:
        """Set _transitioning to True."""
        self.debug("setting transitioning flag to True")
        self._transitioning_individual = True
        self._transitioning_group = False
        self._transition_brightness_buffer = None
        if isinstance(self, LightGroup):
            for platform_entity in self.group.get_platform_entities(Light.PLATFORM):
                assert isinstance(platform_entity, Light)
                platform_entity.transition_on()

        self._async_unsub_transition_listener()

    def async_transition_start_timer(self, transition_time) -> None:
        """Start a timer to unset _transitioning_individual after transition_time.

        If necessary.
        """
        if not transition_time:
            return
        # For longer transitions, we want to extend the timer a bit more
        if transition_time >= DEFAULT_LONG_TRANSITION_TIME:
            transition_time += DEFAULT_EXTRA_TRANSITION_DELAY_LONG
        self.debug("starting transitioning timer for %s", transition_time)
        self._transition_listener = asyncio.get_running_loop().call_later(
            transition_time,
            self.async_transition_complete,
        )
        self._tracked_handles.append(self._transition_listener)

    def _async_unsub_transition_listener(self) -> None:
        """Unsubscribe transition listener."""
        if self._transition_listener:
            self._transition_listener.cancel()
            self._transition_listener = None

            with contextlib.suppress(ValueError):
                self._tracked_handles.remove(self._transition_listener)

    def _async_cleanup_transition_if_stuck(self, guarded: bool) -> None:
        """Call async_transition_complete if the flag is set but no timer is running.

        Used in finally blocks to handle task cancellation gracefully.
        """
        if guarded and self._transitioning_individual and not self._transition_listener:
            self.async_transition_complete()

    def async_transition_complete(self, _=None) -> None:
        """Set _transitioning_individual to False and write HA state."""
        self.debug("transition complete - future attribute reports will write HA state")
        self._transitioning_individual = False
        self._async_unsub_transition_listener()
        if self._transition_brightness_buffer is not None:
            self.debug(
                "applying buffered brightness %s from transition",
                self._transition_brightness_buffer,
            )
            if self._transition_brightness_buffer == 0:
                # The device is actually off; override the optimistic on-state.
                self._state = False
            else:
                self._brightness = self._transition_brightness_buffer
            self._transition_brightness_buffer = None
        self.maybe_emit_state_changed_event()
        if isinstance(self, LightGroup):
            for platform_entity in self.group.get_platform_entities(Light.PLATFORM):
                assert isinstance(platform_entity, Light)
                platform_entity.transition_off()

            if self._debounced_member_refresh is not None:
                self.debug("transition complete - refreshing group member states")

                self.group.gateway.async_create_task(
                    self._debounced_member_refresh.async_call(),
                    "zha.light-refresh-debounced-member",
                )

    async def on_remove(self) -> None:
        """Clean up when entity is removed."""
        self._async_unsub_transition_listener()
        await super().on_remove()


@register_entity(OnOff.cluster_id)
class Light(BaseSharedLight, ZclPlatformEntity):
    """Representation of a ZHA or ZLL light."""

    _attr_translation_key: str = "light"
    _attr_group_member = True
    _REFRESH_INTERVAL = (2700, 4500)
    __polling_interval: int

    _cluster_match = ClusterMatch(
        server_clusters=frozenset({OnOff.cluster_id}),
        optional_server_clusters=frozenset({Color.cluster_id, LevelControl.cluster_id}),
        profile_device_types=LIGHT_PROFILE_DEVICE_TYPES,
        feature_priority=(PlatformFeatureGroup.LIGHT_OR_SWITCH_OR_SHADE, 0),
    )

    _server_cluster_config = {
        OnOff.cluster_id: ClusterConfig(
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
        ),
        LevelControl.cluster_id: ClusterConfig(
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
        ),
        Color.cluster_id: ClusterConfig(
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
        ),
    }

    def __init__(
        self,
        endpoint: Endpoint,
        device: Device,
        **kwargs,
    ) -> None:
        """Initialize the light."""
        super().__init__(
            endpoint=endpoint,
            device=device,
            **kwargs,
            legacy_discovery_unique_id=f"{endpoint.device.ieee}-{endpoint.id}",
        )
        self._on_off_cluster = endpoint.zigpy_endpoint.in_clusters[OnOff.cluster_id]
        self._state: bool = bool(
            self._on_off_cluster.get(OnOff.AttributeDefs.on_off.name)
        )
        self._level_cluster = endpoint.zigpy_endpoint.in_clusters.get(
            LevelControl.cluster_id
        )
        self._color_cluster = endpoint.zigpy_endpoint.in_clusters.get(Color.cluster_id)
        self._identify_cluster = device.identify_cluster

        self._refresh_task: asyncio.Task | None = None

        self.recompute_capabilities()

    @property
    def _gateway(self) -> Gateway:
        return self._device.gateway

    def on_add(self) -> None:
        """Run when entity is added."""
        super().on_add()
        assert self._on_off_cluster is not None
        for event_type in (
            AttributeReadEvent,
            AttributeReportedEvent,
            AttributeUpdatedEvent,
            AttributeWrittenEvent,
        ):
            self._on_remove_callbacks.append(
                self._on_off_cluster.on_event(
                    event_type.event_type, self.handle_attribute_updated
                )
            )

        if self._level_cluster is not None:
            for event_type in (
                AttributeReadEvent,
                AttributeReportedEvent,
                AttributeUpdatedEvent,
                AttributeWrittenEvent,
            ):
                self._on_remove_callbacks.append(
                    self._level_cluster.on_event(
                        event_type.event_type, self.handle_level_attribute_updated
                    )
                )

        self.start_polling()

    def recompute_capabilities(self) -> None:
        """Recompute capabilities."""
        super().recompute_capabilities()

        effect_list = [EFFECT_OFF]

        self._internal_supported_color_modes = {ColorMode.ONOFF}
        if self._level_cluster is not None:
            self._internal_supported_color_modes.add(ColorMode.BRIGHTNESS)
            self._supported_features |= LightEntityFeature.TRANSITION
            self._brightness = self._level_cluster.get(
                LevelControl.AttributeDefs.current_level.name
            )

        if self._color_cluster is not None:
            self._min_mireds: int = self._color_min_mireds
            self._max_mireds: int = self._color_max_mireds

            if self._color_temp_supported:
                self._internal_supported_color_modes.add(ColorMode.COLOR_TEMP)
                self._color_temp = self._color_temperature

            if self._color_xy_supported:
                self._internal_supported_color_modes.add(ColorMode.XY)
                curr_x = self._color_cluster.get(Color.AttributeDefs.current_x.name)
                curr_y = self._color_cluster.get(Color.AttributeDefs.current_y.name)
                if curr_x is not None and curr_y is not None:
                    self._xy_color = (curr_x / 65535, curr_y / 65535)
                else:
                    self._xy_color = (0, 0)

            if self._color_loop_supported:
                self._supported_features |= LightEntityFeature.EFFECT
                effect_list.append(EFFECT_COLORLOOP)
                if (
                    self._color_cluster.get(Color.AttributeDefs.color_loop_active.name)
                    == 1
                ):
                    self._effect = EFFECT_COLORLOOP

        self._supported_color_modes = supported_color_modes = (
            filter_supported_color_modes(self._internal_supported_color_modes)
        )
        if len(supported_color_modes) == 1:
            self._color_mode = next(iter(supported_color_modes))
        else:  # Light supports color_temp + xy, determine which mode the light is in
            assert self._color_cluster is not None
            if (
                self._color_cluster.get(Color.AttributeDefs.color_mode.name)
                == Color.ColorMode.Color_temperature
            ):
                self._color_mode = ColorMode.COLOR_TEMP
            else:
                self._color_mode = ColorMode.XY

        if self._identify_cluster is not None:
            self._supported_features |= LightEntityFeature.FLASH

        self._effect_list = effect_list

    def handle_level_attribute_updated(
        self,
        event: AttributeReadEvent
        | AttributeReportedEvent
        | AttributeUpdatedEvent
        | AttributeWrittenEvent,
    ) -> None:
        """Set the brightness of this light between 0..254.

        brightness level 255 is a special value instructing the device to come
        on at `on_level` Zigbee attribute value, regardless of the last set
        level
        """
        if event.attribute_id != LevelControl.AttributeDefs.current_level.id:
            return
        value = max(0, min(254, event.value))
        if self.is_transitioning:
            self.debug(
                "received level change event %s while transitioning - buffering",
                event,
            )
            self._transition_brightness_buffer = value
            return
        self._brightness = value
        self.maybe_emit_state_changed_event()

    def start_polling(self) -> None:
        """Start polling."""
        self._refresh_task = self.device.gateway.async_create_background_task(
            self._refresh(),
            name=f"light_refresh_{self.unique_id}",
            eager_start=True,
            untracked=True,
        )
        self._tracked_tasks.append(self._refresh_task)
        self.debug(
            "started polling with refresh interval of %s",
            getattr(self, "__polling_interval"),
        )

    def enable(self) -> None:
        """Enable the entity."""
        super().enable()
        self.start_polling()

    def disable(self) -> None:
        """Disable the entity."""
        super().disable()
        if self._refresh_task:
            self._tracked_tasks.remove(self._refresh_task)
            self._refresh_task.cancel()
            self._refresh_task = None

    @periodic(_REFRESH_INTERVAL)
    async def _refresh(self) -> None:
        """Call async_get_state at an interval."""
        await self.async_update()

    def transition_on(self):
        """Handle a transition start event from a group."""
        self.debug("group transition started - setting member transitioning flag")
        self._transitioning_group = True

    def transition_off(self):
        """Handle a transition finished event from a group."""
        self.debug("group transition completed - unsetting member transitioning flag")
        self._transitioning_group = False

    def handle_attribute_updated(
        self,
        event: AttributeReadEvent
        | AttributeReportedEvent
        | AttributeUpdatedEvent
        | AttributeWrittenEvent,
    ) -> None:
        """Set the state."""
        if event.attribute_id != OnOff.AttributeDefs.on_off.id:
            return
        if self.is_transitioning:
            self.debug(
                "received onoff %s while transitioning - buffering",
                event.value,
            )
            if not event.value:
                self._transition_brightness_buffer = 0
            return
        self._state = bool(event.value)
        if event.value:
            self._off_with_transition = False
            self._off_brightness = None
        self.maybe_emit_state_changed_event()

    async def async_update(self) -> None:
        """Attempt to retrieve the state from the light."""
        if self.is_transitioning:
            self.debug("skipping async_update while transitioning")
            return
        if not self.device.gateway.config.allow_polling or not self._device.available:
            self.debug(
                "skipping polling for updated state, available: %s, allow polled requests: %s",
                self._device.available,
                self.device.gateway.config.allow_polling,
            )
            return
        self.debug("polling current state")

        if self._on_off_cluster is not None:
            results = await safe_read(
                self._on_off_cluster,
                [OnOff.AttributeDefs.on_off.name],
                allow_cache=False,
                only_cache=False,
            )
            state = results.get(OnOff.AttributeDefs.on_off.name)
            # check if transition started whilst waiting for polled state
            if self.is_transitioning:
                return  # type: ignore[unreachable]

            if state is not None:
                self._state = state
                if state:  # reset "off with transition" flag if the light is on
                    self._off_with_transition = False
                    self._off_brightness = None

        if self._level_cluster is not None:
            results = await safe_read(
                self._level_cluster,
                [LevelControl.AttributeDefs.current_level.name],
                allow_cache=False,
                only_cache=False,
            )
            level = results.get(LevelControl.AttributeDefs.current_level.name)
            # check if transition started whilst waiting for polled state
            if self.is_transitioning:
                return  # type: ignore[unreachable]
            if level is not None:
                self._brightness = level

        if self._color_cluster is not None:
            attributes = [
                Color.AttributeDefs.color_mode.name,
                Color.AttributeDefs.current_x.name,
                Color.AttributeDefs.current_y.name,
            ]
            if self._color_temp_supported:
                attributes.append(Color.AttributeDefs.color_temperature.name)
            if self._color_loop_supported:
                attributes.append(Color.AttributeDefs.color_loop_active.name)

            results = await safe_read(
                self._color_cluster,
                attributes,
                allow_cache=False,
                only_cache=False,
            )

            # although rare, a transition might have been started while we were waiting
            # for the polled attributes, so abort if we are transitioning,
            # as that state will not be accurate
            if self.is_transitioning:
                return  # type: ignore[unreachable]

            if (color_mode := results.get("color_mode")) is not None:
                # Determine the effective color mode: if only one mode is
                # supported, use it regardless of what the device reports
                if len(self._supported_color_modes) == 1:
                    effective_mode = next(iter(self._supported_color_modes))
                elif color_mode == Color.ColorMode.Color_temperature:
                    effective_mode = ColorMode.COLOR_TEMP
                else:
                    effective_mode = ColorMode.XY
                self._color_mode = effective_mode

                if effective_mode == ColorMode.COLOR_TEMP:
                    color_temp = results.get("color_temperature")
                    if color_temp is not None:
                        self._color_temp = color_temp
                        self._xy_color = None
                elif effective_mode == ColorMode.XY:
                    color_x = results.get("current_x")
                    color_y = results.get("current_y")
                    if color_x is not None and color_y is not None:
                        self._xy_color = (color_x / 65535, color_y / 65535)
                        self._color_temp = None

            color_loop_active = results.get("color_loop_active")
            if color_loop_active is not None:
                if color_loop_active == 1:
                    self._effect = EFFECT_COLORLOOP
                else:
                    self._effect = EFFECT_OFF
        self.maybe_emit_state_changed_event()


@register_entity(OnOff.cluster_id)
class HueLight(Light):
    """Representation of a HUE light which does not report attributes."""

    _REFRESH_INTERVAL = (180, 300)

    _cluster_match = ClusterMatch(
        server_clusters=frozenset({OnOff.cluster_id}),
        optional_server_clusters=frozenset({Color.cluster_id, LevelControl.cluster_id}),
        manufacturers=frozenset({"Philips", "Signify Netherlands B.V."}),
        profile_device_types=LIGHT_PROFILE_DEVICE_TYPES,
        # We want this entity to be preferred over the base light
        feature_priority=(PlatformFeatureGroup.LIGHT_OR_SWITCH_OR_SHADE, 1),
    )


@register_entity(OnOff.cluster_id)
class ForceOnLight(Light):
    """Representation of a light which does not respect on/off for move_to_level_with_on_off commands."""

    _FORCE_ON = True

    _cluster_match = ClusterMatch(
        server_clusters=frozenset({OnOff.cluster_id}),
        optional_server_clusters=frozenset({Color.cluster_id, LevelControl.cluster_id}),
        manufacturers=frozenset(
            {
                "Jasco",
                "Jasco Products",
                "Quotra-Vision",
                "eWeLight",
                "eWeLink",
            }
        ),
        profile_device_types=LIGHT_PROFILE_DEVICE_TYPES,
        # We want this entity to be preferred over the base light
        feature_priority=(PlatformFeatureGroup.LIGHT_OR_SWITCH_OR_SHADE, 1),
    )


@register_entity(OnOff.cluster_id)
class MinTransitionLight(Light):
    """Representation of a light which does not react to any "move to" calls with 0 as a transition."""

    # Transitions are counted in 1/10th of a second increments, so this is the smallest
    _DEFAULT_MIN_TRANSITION_TIME = 0.1

    _cluster_match = ClusterMatch(
        server_clusters=frozenset({OnOff.cluster_id}),
        optional_server_clusters=frozenset({Color.cluster_id, LevelControl.cluster_id}),
        manufacturers=DEFAULT_MIN_TRANSITION_MANUFACTURERS,
        profile_device_types=LIGHT_PROFILE_DEVICE_TYPES,
        # We want this entity to be preferred over the base light
        feature_priority=(PlatformFeatureGroup.LIGHT_OR_SWITCH_OR_SHADE, 1),
    )


@register_group_entity
class LightGroup(BaseSharedLight, GroupEntity):
    """Representation of a light group."""

    def __init__(self, group: Group):
        """Initialize a light group."""
        super().__init__(group)

        self._on_off_cluster = group.zigpy_group.endpoint[OnOff.cluster_id]
        self._level_cluster = group.zigpy_group.endpoint[LevelControl.cluster_id]
        self._color_cluster = group.zigpy_group.endpoint[Color.cluster_id]
        self._identify_cluster = group.zigpy_group.endpoint[Identify.cluster_id]
        self._members_changed_during_transition: bool = False

        self._debounced_member_refresh: Debouncer | None = Debouncer(
            self.group.gateway,
            _LOGGER,
            cooldown=3,
            immediate=True,
            function=self._force_member_updates,
        )

        self.recompute_capabilities()

    @property
    def _gateway(self) -> Gateway:
        return self.group.gateway

    def recompute_capabilities(self) -> None:
        """Recompute capabilities."""
        super().recompute_capabilities()

        light_options = self._gateway.config.config.light_options
        self._zha_config_group_members_assume_state = (
            light_options.group_members_assume_state
        )

        self._zha_config_enhanced_light_transition = False

        if light_options.group_members_assume_state:
            self._change_listener_debouncer.cooldown = (
                ASSUME_UPDATE_GROUP_FROM_CHILD_DELAY
            )
        else:
            self._change_listener_debouncer.cooldown = (
                DEFAULT_UPDATE_GROUP_FROM_CHILD_DELAY
            )

        self._update_member_command_options()

        self._color_mode = ColorMode.UNKNOWN
        self._internal_supported_color_modes = {ColorMode.ONOFF}

        self.update()

    def _update_member_command_options(self) -> None:
        """Derive the group command options that depend on the current members."""
        self._DEFAULT_MIN_TRANSITION_TIME = type(self)._DEFAULT_MIN_TRANSITION_TIME
        self._GROUP_SUPPORTS_EXECUTE_IF_OFF: bool = True

        for member in self.group.members:
            # Ensure we do not send group commands that violate the minimum transition
            # time of any members.
            if member.device.manufacturer in DEFAULT_MIN_TRANSITION_MANUFACTURERS:
                self._DEFAULT_MIN_TRANSITION_TIME = (
                    MinTransitionLight._DEFAULT_MIN_TRANSITION_TIME
                )

            # Check all group members to see if they support execute_if_off.
            # If at least one member has a color cluster and doesn't support it,
            # it's not used.
            for endpoint in member.device._endpoints.values():
                color_cluster = endpoint.zigpy_endpoint.in_clusters.get(
                    Color.cluster_id
                )
                if color_cluster is None:
                    continue
                options = Color.Options(
                    color_cluster.get(Color.AttributeDefs.options.name, 0)
                )
                if Color.Options.Execute_if_off not in options:
                    self._GROUP_SUPPORTS_EXECUTE_IF_OFF = False
                    break

    async def on_remove(self) -> None:
        """Cancel tasks this entity owns."""
        await super().on_remove()
        if self._debounced_member_refresh:
            self._debounced_member_refresh.async_cancel()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the entity on."""
        # "off with transition" and "off brightness" will get overridden when
        # turning on the group, but they are needed for setting the assumed
        # member state correctly, so save them here
        off_brightness = self._off_brightness if self._off_with_transition else None
        await super().async_turn_on(**kwargs)
        if self._zha_config_group_members_assume_state:
            self._make_members_assume_group_state(
                state=True, off_brightness=off_brightness, **kwargs
            )
        if self.is_transitioning:  # when transitioning, state is refreshed at the end
            return
        if self._debounced_member_refresh:
            await self._debounced_member_refresh.async_call()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the entity off."""
        await super().async_turn_off(**kwargs)
        if self._zha_config_group_members_assume_state:
            self._make_members_assume_group_state(state=False, **kwargs)
        if self.is_transitioning:
            return
        if self._debounced_member_refresh:
            await self._debounced_member_refresh.async_call()

    def on_members_changed(self) -> None:
        """Recompute the state after members were added to or removed from the group.

        Not during the group's own transition: its members' reports are not
        applied until the transition ends, and recomputing the state now from
        their pre-transition state would turn a group that is fading out back on
        and drop the brightness it saved for the next turn on. The group refreshes
        its members when the transition ends, and the members whose state changes
        then update the group; see `_force_member_updates` for the case where none
        does.

        The command options that depend on the members are updated right away, so
        the next command takes the new members into account.
        """
        self._update_member_command_options()

        if self.is_transitioning:
            self._members_changed_during_transition = True
            return
        super().on_members_changed()

    def update(self, _: Any = None) -> None:
        """Query all members and determine the light group state."""
        self.debug("Updating light group entity state")
        platform_entities = self._group.get_platform_entities(self.PLATFORM)
        all_states = [entity.state for entity in platform_entities]
        states: list = list(filter(None, all_states))
        self.debug(
            "All platform entity states for group entity members: %s", all_states
        )
        # Unavailable members keep their last state, don't let them keep the group on
        on_states = [state for state in states if state.on and state.available]

        self._state = len(on_states) > 0

        # reset "off with transition" flag if any member is on
        if self._state:
            self._off_with_transition = False
            self._off_brightness = None

        self._brightness = reduce_attribute(on_states, ATTR_BRIGHTNESS)
        self._xy_color = reduce_attribute(on_states, ATTR_XY_COLOR, reduce=mean_tuple)
        self._color_temp = reduce_attribute(on_states, ATTR_COLOR_TEMP)
        self._min_mireds = reduce_attribute(
            states, ATTR_MIN_MIREDS, default=153, reduce=min
        )
        self._max_mireds = reduce_attribute(
            states, ATTR_MAX_MIREDS, default=500, reduce=max
        )

        self._effect_list = None
        all_effect_lists = list(find_state_attributes(states, ATTR_EFFECT_LIST))
        if all_effect_lists:
            # Merge all effects from all effect_lists with a union merge.
            self._effect_list = list(set().union(*all_effect_lists))

        self._effect = EFFECT_OFF
        all_effects = list(find_state_attributes(on_states, ATTR_EFFECT))
        if all_effects:
            # Report the most common effect.
            effects_count = Counter(itertools.chain(all_effects))
            self._effect = effects_count.most_common(1)[0][0]

        supported_color_modes = {ColorMode.ONOFF}
        all_supported_color_modes: list[set[ColorMode]] = list(
            find_state_attributes(states, ATTR_SUPPORTED_COLOR_MODES)
        )
        self._internal_supported_color_modes = set().union(*all_supported_color_modes)

        if all_supported_color_modes:
            # Merge all color modes.
            self._supported_color_modes = supported_color_modes = (
                filter_supported_color_modes(set().union(*all_supported_color_modes))
            )

        self._color_mode = ColorMode.UNKNOWN
        all_color_modes = list(find_state_attributes(on_states, ATTR_COLOR_MODE))
        if all_color_modes:
            # Report the most common color mode, select brightness and onoff last
            color_mode_count = Counter(itertools.chain(all_color_modes))
            if ColorMode.ONOFF in color_mode_count:
                if ColorMode.ONOFF in supported_color_modes:
                    color_mode_count[ColorMode.ONOFF] = -1
                else:
                    color_mode_count.pop(ColorMode.ONOFF)
            if ColorMode.BRIGHTNESS in color_mode_count:
                if ColorMode.BRIGHTNESS in supported_color_modes:
                    color_mode_count[ColorMode.BRIGHTNESS] = 0
                else:
                    color_mode_count.pop(ColorMode.BRIGHTNESS)
            if color_mode_count:
                self._color_mode = color_mode_count.most_common(1)[0][0]
            else:
                self._color_mode = next(iter(supported_color_modes))

        self._supported_features = LightEntityFeature(0)
        for support in find_state_attributes(states, ATTR_SUPPORTED_FEATURES):
            # Merge supported features by emulating support for every feature
            # we find.
            self._supported_features |= support
        # Bitwise-and the supported features with the GroupedLight's features
        # so that we don't break in the future when a new feature is added.
        self._supported_features &= (
            LightEntityFeature.EFFECT
            | LightEntityFeature.FLASH
            | LightEntityFeature.TRANSITION
        )
        self.maybe_emit_state_changed_event()

    async def _force_member_updates(self) -> None:
        """Force the update of members to ensure the states are correct for bulbs that don't report their state."""
        try:
            for platform_entity in self.group.get_platform_entities(Light.PLATFORM):
                await platform_entity.async_update()
        finally:
            if self._members_changed_during_transition and not self.is_transitioning:
                self._members_changed_during_transition = False
                # The refresh above only updates the group if a member's state
                # changed. Members that assume the group state already had the one
                # it set, so a member change during the transition is reflected
                # here. Members that don't assume it change state when the
                # transition took effect, which updates the group anyway, and a
                # member whose poll failed still has its pre-transition state.
                if self._zha_config_group_members_assume_state:
                    self.update()

    def _make_members_assume_group_state(
        self,
        *,
        state: bool,
        off_brightness: int | None = None,
        # The rest are service call kwargs
        transition: float | None = None,
        brightness: int | None = None,
        effect: str | None = None,
        flash: FlashMode | None = None,
        color_temp: int | None = None,
        xy_color: tuple[float, float] | None = None,
    ) -> None:
        """Send an assume event to all members of the group."""

        # check if the parameters were actually updated
        # in the service call before updating members
        if brightness is not None:  # or off brightness
            assumed_brightness = self._brightness
        elif off_brightness is not None:
            # if we turn on the group light with "off brightness",
            # pass that to the members
            assumed_brightness = off_brightness
        else:
            assumed_brightness = None

        if color_temp is not None:
            assumed_color_mode = self._color_mode
            assumed_color_temp = self._color_temp
        else:
            assumed_color_mode = None
            assumed_color_temp = None

        if xy_color is not None:
            assumed_color_mode = self._color_mode
            assumed_xy_color = self._xy_color
        else:
            assumed_color_mode = None
            assumed_xy_color = None

        # setting any other attribute will turn the effect off, so we always set this
        assumed_effect = self._effect

        for platform_entity in self.group.get_platform_entities(Light.PLATFORM):
            assert isinstance(platform_entity, Light)
            if not platform_entity.available:
                continue

            supported_modes = platform_entity._internal_supported_color_modes
            effect_list = platform_entity._effect_list

            brightness_supported = (
                is_brightness_supported(supported_modes)
                and platform_entity._level_cluster is not None
            )

            # unset "off brightness" and "off with transition"
            # if group turned on this light
            if state and not platform_entity._state:
                platform_entity._off_with_transition = False
                platform_entity._off_brightness = None

            # set "off brightness" and "off with transition"
            # if group turned off this light, and the light was not already off
            # (to not override _off_with_transition)
            elif not state and platform_entity._state and brightness_supported:
                # use individual brightness, instead of possibly averaged
                # brightness from group
                platform_entity._off_brightness = platform_entity._brightness
                platform_entity._off_with_transition = self._off_with_transition

            # Note: If individual lights have off_with_transition set, but not the
            # group, and the group is then turned on without a level, individual lights
            # might fall back to brightness level 1.
            # Since all lights might need different brightness levels to be turned on,
            # we can't use one group call. And making individual calls when turning on
            # a ZHA group would cause a lot of traffic. In this case,
            # turn_on should either just be called with a level or individual turn_on
            # calls can be used.

            # state is always set (turn_on/turn_off)
            platform_entity._state = state

            # before assuming a group state attribute, check if the attribute
            # was actually set in that call
            if assumed_brightness is not None and brightness_supported:
                platform_entity._brightness = assumed_brightness
            if assumed_color_mode is not None and assumed_color_mode in supported_modes:
                platform_entity._color_mode = assumed_color_mode
            if (
                assumed_color_temp is not None
                and ColorMode.COLOR_TEMP in supported_modes
            ):
                platform_entity._color_temp = assumed_color_temp
            if assumed_xy_color is not None and ColorMode.XY in supported_modes:
                platform_entity._xy_color = assumed_xy_color
            if (
                assumed_effect is not None
                and effect_list
                and assumed_effect in effect_list
            ):
                platform_entity._effect = assumed_effect

            platform_entity.maybe_emit_state_changed_event()

    def restore_external_state_attributes(
        self,
        *,
        state: bool | None,
        off_with_transition: bool | None,
        off_brightness: int | None,
        brightness: int | None,
        color_temp: int | None,
        xy_color: tuple[float, float] | None,
        color_mode: ColorMode | None,
        effect: str | None,
    ) -> None:
        """Restore extra state attributes."""

        # Group state is calculated from the members,
        # except for off_with_transition and off_brightness
        if off_with_transition is not None:
            self._off_with_transition = off_with_transition
        if off_brightness is not None:
            self._off_brightness = off_brightness
