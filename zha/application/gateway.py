"""Virtual gateway for Zigbee Home Automation."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta, tzinfo
from enum import Enum
import logging
import random
import time
from typing import Any, Final, Self, cast

from zigpy.application import ControllerApplication
from zigpy.config import (
    CONF_DEVICE,
    CONF_DEVICE_BAUDRATE,
    CONF_DEVICE_FLOW_CONTROL,
    CONF_DEVICE_PATH,
    CONF_NWK,
    CONF_NWK_COUNTRY_CODE,
    CONF_NWK_VALIDATE_SETTINGS,
)
import zigpy.device
import zigpy.endpoint
from zigpy.exceptions import ZigbeeException
import zigpy.group
from zigpy.state import State
import zigpy.types as t
from zigpy.types.named import EUI64
from zigpy.zgp import GP_GROUP_ID

from zha.application import discovery
from zha.application.const import (
    UNKNOWN_MANUFACTURER,
    UNKNOWN_MODEL,
    ZHA_GW_MSG,
    ZHA_GW_MSG_CONNECTION_LOST,
    ZHA_GW_MSG_DEVICE_FULL_INIT,
    ZHA_GW_MSG_DEVICE_JOINED,
    ZHA_GW_MSG_DEVICE_LEFT,
    ZHA_GW_MSG_DEVICE_REMOVED,
    ZHA_GW_MSG_GROUP_ADDED,
    ZHA_GW_MSG_GROUP_MEMBER_ADDED,
    ZHA_GW_MSG_GROUP_MEMBER_REMOVED,
    ZHA_GW_MSG_GROUP_REMOVED,
    ZHA_GW_MSG_RAW_INIT,
    RadioType,
)
from zha.application.helpers import GlobalUpdater, ZHAData
from zha.async_ import (
    AsyncUtilMixin,
    cancelling,
    create_eager_task,
    gather_with_limited_concurrency,
)
from zha.event import EventBase
from zha.exceptions import ZHAException
from zha.quirks import (
    DEVICE_REGISTRY,
    QUIRK_REGISTRY_ENTRY_ATTR,
    GreenPowerQuirkRegistryEntry,
    QuirkRegistryEntry,
)
from zha.zigbee.device import (
    BaseDevice,
    Device,
    DeviceStatus,
    ExtendedDeviceInfo,
    GreenPowerDevice,
)
from zha.zigbee.group import Group, GroupInfo, GroupMemberReference

SHUT_DOWN_DELAY_S: Final[float] = 0.1
# Devices pinged at once by their availability checks
_AVAILABILITY_CHECK_CONCURRENCY: Final[int] = 20

# Valid Zigbee group identifiers, per ZCL R8 section 3.6.1. A device answers
# `INVALID_VALUE` to an `AddGroup` for anything outside this range, per ZCL R8
# section 3.6.2.3.2.2
MIN_GROUP_ID: Final[int] = 0x0001
MAX_GROUP_ID: Final[int] = 0xFFF7
# Group IDs we pick ourselves: touchlink initiators hand out IDs upward from 0x0001
# and reserve 0xff00 and up (ZCL R8 section 13.3.4.8.2)
MIN_ALLOCATED_GROUP_ID: Final[int] = 0x0100
MAX_ALLOCATED_GROUP_ID: Final[int] = 0xFEFF
GROUP_ID_ALLOCATION_ATTEMPTS: Final[int] = 10
# Never allocated: the coordinator joins the Green Power sink group itself, so it
# never shows up as a zigpy group
RESERVED_GROUP_IDS: Final[frozenset[int]] = frozenset({GP_GROUP_ID})
_LOGGER = logging.getLogger(__name__)


class DevicePairingStatus(Enum):
    """Status of a device."""

    PAIRED = 1
    INTERVIEW_COMPLETE = 2
    CONFIGURED = 3
    INITIALIZED = 4


@dataclass(kw_only=True, frozen=True)
class ExtendedDeviceInfoWithPairingStatus(ExtendedDeviceInfo):
    """Information about a device with pairing status."""

    pairing_status: DevicePairingStatus


@dataclass(kw_only=True, frozen=True)
class DeviceJoinedDeviceInfo:
    """Information about a device."""

    ieee: EUI64
    nwk: int
    pairing_status: DevicePairingStatus


@dataclass(kw_only=True, frozen=True)
class ConnectionLostEvent:
    """Event to signal that the connection to the radio has been lost."""

    event_type: Final[str] = ZHA_GW_MSG
    event: Final[str] = ZHA_GW_MSG_CONNECTION_LOST
    exception: Exception | None = None


@dataclass(kw_only=True, frozen=True)
class DeviceJoinedEvent:
    """Event to signal that a device has joined the network."""

    device_info: DeviceJoinedDeviceInfo
    event_type: Final[str] = ZHA_GW_MSG
    event: Final[str] = ZHA_GW_MSG_DEVICE_JOINED


@dataclass(kw_only=True, frozen=True)
class DeviceLeftEvent:
    """Event to signal that a device has left the network."""

    ieee: EUI64
    nwk: int
    event_type: Final[str] = ZHA_GW_MSG
    event: Final[str] = ZHA_GW_MSG_DEVICE_LEFT


@dataclass(kw_only=True, frozen=True)
class RawDeviceInitializedDeviceInfo(DeviceJoinedDeviceInfo):
    """Information about a device that has been initialized without quirks loaded."""

    model: str
    manufacturer: str
    signature: dict[str, Any]


@dataclass(kw_only=True, frozen=True)
class RawDeviceInitializedEvent:
    """Event to signal that a device has been initialized without quirks loaded."""

    device_info: RawDeviceInitializedDeviceInfo
    event_type: Final[str] = ZHA_GW_MSG
    event: Final[str] = ZHA_GW_MSG_RAW_INIT


@dataclass(kw_only=True, frozen=True)
class DeviceFullInitEvent:
    """Event to signal that a device has been fully initialized."""

    device_info: ExtendedDeviceInfoWithPairingStatus
    new_join: bool = False
    event_type: Final[str] = ZHA_GW_MSG
    event: Final[str] = ZHA_GW_MSG_DEVICE_FULL_INIT


@dataclass(kw_only=True, frozen=True)
class GroupEvent:
    """Event to signal a group event."""

    event: str
    group_info: GroupInfo
    event_type: Final[str] = ZHA_GW_MSG


@dataclass(kw_only=True, frozen=True)
class DeviceRemovedEvent:
    """Event to signal that a device has been removed."""

    device_info: ExtendedDeviceInfo
    event_type: Final[str] = ZHA_GW_MSG
    event: Final[str] = ZHA_GW_MSG_DEVICE_REMOVED


def _device_factory(zigpy_device: zigpy.device.BaseDevice) -> Callable[..., BaseDevice]:
    """Return the ZHA device class `Device.new` creates for a non-coordinator."""
    entry: QuirkRegistryEntry | GreenPowerQuirkRegistryEntry | None = getattr(
        zigpy_device, QUIRK_REGISTRY_ENTRY_ATTR, None
    )
    if entry is not None and entry.zha_device_factory:
        return entry.zha_device_factory

    if isinstance(zigpy_device, zigpy.device.GreenPowerDevice):
        return GreenPowerDevice

    return Device


class Gateway(AsyncUtilMixin, EventBase):
    """Gateway that handles events that happen on the ZHA Zigbee network."""

    def __init__(self, config: ZHAData) -> None:
        """Initialize the gateway."""
        super().__init__()
        self.config: ZHAData = config
        self._devices: dict[EUI64, BaseDevice] = {}
        self._groups: dict[int, Group] = {}
        # An initialization, a rebuild after a re-interview and the teardown of a
        # removed device must not run at the same time for a device
        self._device_locks: defaultdict[EUI64, asyncio.Lock] = defaultdict(asyncio.Lock)
        # An operation can be cancelled by the next one, which then has to do the rest:
        # finish the rebuild after a re-interview, and announce a new device as such
        self._unfinished_rebuilds: set[EUI64] = set()
        self._unannounced_joins: set[EUI64] = set()
        self.application_controller: ControllerApplication = None
        self.coordinator_zha_device: Device | None = None

        self.shutting_down: bool = False

        self.global_updater: GlobalUpdater = GlobalUpdater(self)
        # Limits the devices pinged at once by their availability checks: most are
        # due at different times, but the ones overdue at startup are due together
        self.availability_check_semaphore: asyncio.Semaphore = asyncio.Semaphore(
            _AVAILABILITY_CHECK_CONCURRENCY
        )
        self.config.gateway = self

    @property
    def radio_type(self) -> RadioType:
        """Get the current radio type."""
        return RadioType[self.config.config.coordinator_configuration.radio_type]

    def get_application_controller_data(
        self,
    ) -> tuple[type[ControllerApplication], dict[str, Any]]:
        """Get an uninitialized instance of a zigpy `ControllerApplication`."""
        app_config = self.config.zigpy_config
        app_config[CONF_DEVICE] = {
            CONF_DEVICE_PATH: self.config.config.coordinator_configuration.path,
            CONF_DEVICE_BAUDRATE: self.config.config.coordinator_configuration.baudrate,
            CONF_DEVICE_FLOW_CONTROL: self.config.config.coordinator_configuration.flow_control,
        }

        if (
            self.config.country_code is not None
            and CONF_NWK_COUNTRY_CODE not in app_config.get(CONF_NWK, {})
        ):
            app_config.setdefault(CONF_NWK, {})
            app_config[CONF_NWK][CONF_NWK_COUNTRY_CODE] = self.config.country_code

        if CONF_NWK_VALIDATE_SETTINGS not in app_config:
            app_config[CONF_NWK_VALIDATE_SETTINGS] = True

        return self.radio_type.controller, app_config

    @classmethod
    async def async_from_config(cls, config: ZHAData) -> Self:
        """Create an instance of a gateway from config objects."""
        instance = cls(config)

        # Load quirks via the injected provider (e.g. `zhaquirks.setup`). ZHA
        # never imports a quirks package itself; the consumer supplies it. The
        # provider owns registry population, the custom-quirks purge and the
        # unbuilt-builder flush — see `zhaquirks.setup`.
        quirks_config = config.config.quirks_configuration
        if quirks_config.enabled:
            if quirks_config.setup_function is None:
                _LOGGER.warning(
                    "Quirks are enabled but no setup function was provided; "
                    "no quirks will be loaded"
                )
            else:
                await instance.async_add_executor_job(
                    quirks_config.setup_function,
                    quirks_config.custom_quirks_path,
                )

        return instance

    async def _async_initialize(self) -> None:
        """Initialize controller and connect radio."""
        self.shutting_down = False

        app_controller_cls, app_config = self.get_application_controller_data()
        # local_timezone is captured once at controller creation time.  For runtime
        # changes (e.g. the host's timezone setting changes) call update_local_timezone()
        # so that both ZHAData and the ControllerApplication stay in sync.
        self.application_controller = await app_controller_cls.new(
            config=app_config,
            auto_form=False,
            start_radio=False,
            device_resolver=DEVICE_REGISTRY.resolve,
            uninitialized_packet_handler=(
                self.config.config.quirks_configuration.uninitialized_packet_handler
            ),
            local_timezone=self.config.local_timezone,
        )
        # `new()` awaits (database load), so `update_local_timezone()` may have run
        # while `application_controller` was still None: re-apply the current value.
        self.application_controller.local_timezone = self.config.local_timezone

        await self.application_controller.startup(auto_form=True)

        coordinator = self.get_or_create_device(self._find_coordinator_device())
        assert isinstance(coordinator, Device)
        self.coordinator_zha_device = coordinator

        await self.load_devices()
        self.load_groups()

        self.application_controller.add_listener(self)
        self.application_controller.groups.add_listener(self)
        self.global_updater.start()

    async def async_initialize(self) -> None:
        """Initialize controller and connect radio."""
        try:
            await self._async_initialize()
        except (Exception, asyncio.CancelledError):
            # Also tear down on cancellation (e.g. a setup timeout), otherwise the
            # radio connection and zigpy's background tasks are left running
            await self.shutdown()
            raise

    def update_local_timezone(self, tz: tzinfo | None) -> None:
        """Update the local timezone used for ZCL Time cluster attributes."""
        self.config.local_timezone = tz
        if self.application_controller is not None:
            self.application_controller.local_timezone = tz

    @asynccontextmanager
    async def request_priority(
        self, priority: t.PacketPriority
    ) -> AsyncGenerator[None, None]:
        """Context manager to request a priority for radio access."""
        async with self.application_controller.request_priority(priority):
            yield

    def async_send_in_background(
        self, request: Awaitable[Any], name: str, eager_start: bool = False
    ) -> None:
        """Send a request nothing waits for, a failure is only logged.

        An exception of an unawaited task would be logged as an error by asyncio, but it
        is normal for a request to fail, e.g. if the device went back to sleep.
        """

        async def send() -> None:
            try:
                await request
            except (ZigbeeException, TimeoutError) as exc:
                _LOGGER.debug("Failed to send %s: %r", name, exc)

        self.async_create_task(send(), name=name, eager_start=eager_start)

    def connection_lost(self, exc: Exception) -> None:
        """Handle connection lost event."""
        _LOGGER.debug("Connection to the radio was lost: %r", exc)
        self.emit(ZHA_GW_MSG_CONNECTION_LOST, ConnectionLostEvent(exception=exc))

    def _find_coordinator_device(self) -> zigpy.device.BaseDevice:
        zigpy_coordinator = self.application_controller.get_device(nwk=0x0000)

        if last_backup := self.application_controller.backups.most_recent_backup():
            with suppress(KeyError):
                zigpy_coordinator = self.application_controller.get_device(
                    ieee=last_backup.node_info.ieee
                )

        return zigpy_coordinator

    async def load_devices(self) -> None:
        """Restore ZHA devices from zigpy application state."""

        assert self.application_controller
        for zigpy_device in self.application_controller.devices.values():
            zha_device = self.get_or_create_device(zigpy_device)
            delta_msg = "not known"
            if zha_device.last_seen is not None:
                delta = round(time.time() - zha_device.last_seen)
                delta_msg = f"{str(timedelta(seconds=delta))} ago"
            _LOGGER.debug(
                (
                    "[%s](%s) restored as '%s', last seen: %s,"
                    " consider_unavailable_time: %s seconds"
                ),
                zha_device.nwk,
                zha_device.name,
                "available" if zha_device.available else "unavailable",
                delta_msg,
                zha_device.consider_unavailable_time,
            )

            await zha_device.async_initialize(from_cache=True)

    def load_groups(self) -> None:
        """Initialize ZHA groups."""

        for group_id, group in self.application_controller.groups.items():
            _LOGGER.info("Loading group with id: 0x%04x", group_id)
            zha_group = self.get_or_create_group(group)
            # we can do this here because the entities are in the
            # entity registry tied to the devices

            for entity in discovery.discover_group_entities(zha_group):
                entity.on_add()

    @property
    def radio_concurrency(self) -> int:
        """Maximum configured radio concurrency."""
        return (
            self.application_controller._concurrent_requests_semaphore.max_concurrency
        )  # pylint: disable=protected-access

    async def async_fetch_updated_state_mains(self) -> None:
        """Fetch updated state for mains powered devices."""
        _LOGGER.debug("Fetching current state for mains powered devices")

        now = time.time()

        # Only delay startup to poll mains-powered devices that are online
        online_devices = [
            dev
            for dev in self.devices.values()
            if dev.is_mains_powered
            and dev.last_seen is not None
            and (now - dev.last_seen) < dev.consider_unavailable_time
        ]

        # Prioritize devices that have recently been contacted
        online_devices.sort(key=lambda dev: cast(float, dev.last_seen), reverse=True)

        # Make sure that we always leave slots for non-startup requests
        max_poll_concurrency = max(1, self.radio_concurrency - 4)

        await gather_with_limited_concurrency(
            max_poll_concurrency,
            *(dev.async_initialize(from_cache=False) for dev in online_devices),
        )

        _LOGGER.debug("completed fetching current state for mains powered devices")

    async def async_initialize_devices_and_entities(self) -> None:
        """Fetch the state of mains powered devices and then allow polling.

        The devices and their entities were already initialized from the zigpy cache by
        `load_devices`.
        """

        # A counter only exists once the radio library counts something. Messages received
        # while the devices were loading can add some, handle those messages first.
        await asyncio.sleep(0)
        assert self.coordinator_zha_device is not None
        await self.coordinator_zha_device.async_initialize(from_cache=True)

        async def fetch_updated_state() -> None:
            """Fetch updated state for mains powered devices."""
            if self.config.config.device_options.enable_mains_startup_polling:
                async with self.request_priority(t.PacketPriority.LOW):
                    await self.async_fetch_updated_state_mains()
            else:
                _LOGGER.debug("Polling of mains powered devices at startup is disabled")
            _LOGGER.debug("Allowing polled requests")
            self.config.allow_polling = True

        # background the fetching of state for mains powered devices
        self.async_create_background_task(
            fetch_updated_state(), "zha.gateway-fetch_updated_state"
        )

    def device_joined(self, device: zigpy.device.BaseDevice) -> None:
        """Handle device joined.

        At this point, no information about the device is known other than its
        address
        """

        self.emit(
            ZHA_GW_MSG_DEVICE_JOINED,
            DeviceJoinedEvent(
                device_info=DeviceJoinedDeviceInfo(
                    ieee=device.ieee,
                    nwk=device.nwk,
                    pairing_status=DevicePairingStatus.PAIRED,
                )
            ),
        )

    def raw_device_initialized(self, device: zigpy.device.BaseDevice) -> None:  # pylint: disable=unused-argument
        """Handle a device initialization without quirks loaded."""

        # A GPD has no model or manufacturer strings
        if isinstance(device, zigpy.device.ZigbeeDevice):
            model, manufacturer = device.model, device.manufacturer
        else:
            model, manufacturer = None, None

        self.emit(
            ZHA_GW_MSG_RAW_INIT,
            RawDeviceInitializedEvent(
                device_info=RawDeviceInitializedDeviceInfo(
                    ieee=device.ieee,
                    nwk=device.nwk,
                    pairing_status=DevicePairingStatus.INTERVIEW_COMPLETE,
                    model=model if model else UNKNOWN_MODEL,
                    manufacturer=manufacturer if manufacturer else UNKNOWN_MANUFACTURER,
                    signature=device.get_signature(),
                )
            ),
        )

    def device_initialized(self, device: zigpy.device.BaseDevice) -> None:
        """Handle device joined and basic information discovered."""
        if device.ieee in self._device_init_tasks:
            _LOGGER.warning(
                "Cancelling previous initialization task for device %s",
                str(device.ieee),
            )
        self._start_device_init_task(
            device, self.async_device_initialized, "device_initialized_task"
        )

    def device_reinterviewed(self, device: zigpy.device.BaseDevice) -> None:
        """Handle zigpy device_reinterviewed event (e.g. after OTA or reconfigure)."""
        if device.ieee in self._device_init_tasks:
            _LOGGER.debug(
                "Cancelling previous initialization task for reinterviewed device %s",
                str(device.ieee),
            )
        if device.ieee in self._devices:
            self._unfinished_rebuilds.add(device.ieee)
        self._start_device_init_task(
            device, self._async_device_reinterviewed, "device_reinterviewed_task"
        )

    def _start_device_init_task(
        self,
        device: zigpy.device.BaseDevice,
        operation: Callable[[zigpy.device.BaseDevice], Awaitable[Any]],
        name: str,
    ) -> None:
        """Run an operation on a device in place of the one that is still running."""
        if (previous_task := self._device_init_tasks.get(device.ieee)) is not None:
            previous_task.cancel()

        async def run_operation() -> None:
            # The cancelled operation may still have to finish tearing down entities
            async with self._device_locks[device.ieee]:
                await operation(device)

        self._device_init_tasks[device.ieee] = init_task = self.async_create_task(
            run_operation(),
            name=f"{name}_{str(device.ieee)}:0x{device.nwk:04x}",
            eager_start=True,
        )

        def _remove_init_task(task: asyncio.Task) -> None:
            # Only remove the entry if it still points at this task; a cancelled
            # task's done-callback must not pop the replacement task's entry.
            if self._device_init_tasks.get(device.ieee) is task:
                del self._device_init_tasks[device.ieee]

        init_task.add_done_callback(_remove_init_task)

    def _is_operation_superseded(self, zha_device: BaseDevice) -> bool:
        """Return whether the running operation on a device must not go on.

        It is cancelled by a removal, a newer operation or the shutdown, but tearing
        down an entity absorbs the cancellation. So this has to be checked after it. A
        listener can also remove the device before the operation is known as running.
        """
        task = asyncio.current_task()
        assert task is not None
        return cancelling(task) or self._devices.get(zha_device.ieee) is not zha_device

    async def _async_device_reinterviewed(
        self, new_zigpy_device: zigpy.device.BaseDevice
    ) -> BaseDevice | None:
        """Rebuild a ZHA device after zigpy swapped the underlying device.

        Returns the device, which can be a new object, or None if it isn't finished.
        """
        zha_device = self._devices.get(new_zigpy_device.ieee)
        if zha_device is None:
            _LOGGER.warning(
                "Reinterviewed device %s not found in ZHA",
                new_zigpy_device.ieee,
            )
            return None

        # A re-commissioned GPD is announced like a re-interview
        old_factory = _device_factory(zha_device.device)
        new_factory = _device_factory(new_zigpy_device)

        # Only a `Device` swap requires a new object
        if new_factory is old_factory:
            _LOGGER.debug(
                "Rebuilding device %s:%s after reinterview",
                new_zigpy_device.nwk,
                new_zigpy_device.ieee,
            )
            await zha_device.async_rebuild_from_zigpy_device(new_zigpy_device)
            if self._is_operation_superseded(zha_device):
                return None
        else:
            # A different quirk now matches. Replace the object with one dispatched by
            # `Device.new` against the freshly-resolved registry entry.
            _LOGGER.debug(
                "Replacing device %s:%s after reinterview: resolved quirk changed",
                new_zigpy_device.nwk,
                new_zigpy_device.ieee,
            )
            await zha_device.async_teardown(emit_entity_events=True)
            if self._is_operation_superseded(zha_device):
                return None

            zha_device = Device.new(new_zigpy_device, self)
            self._devices[new_zigpy_device.ieee] = zha_device

            zha_device.available = True
            zha_device.on_network = True

        configure_succeeded = False
        all_succeeded = False
        try:
            await zha_device.async_configure()
            # `async_configure()` reached its own `emit_reconfigure_done()`.
            configure_succeeded = True
            await zha_device.async_initialize()
            all_succeeded = True
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to configure/initialize device %s after reinterview",
                new_zigpy_device.ieee,
                exc_info=True,
            )

        # Refresh group subscriptions so groups drop stale references to
        # torn-down entities and re-subscribe to whatever new entities exist.
        # Run this even on partial rebuild — old subscriptions are always dead.
        for group in self._groups.values():
            group.update_entity_subscriptions()

        if not configure_succeeded:
            # `async_configure()` didn't reach its own emit; emit explicitly so
            # the HA reconfigure dialog unsticks.  Skipped when configure
            # already emitted (avoids a duplicate signal even if `initialize`
            # raised afterwards).
            zha_device.emit_reconfigure_done()

        if not all_succeeded or self._is_operation_superseded(zha_device):
            # Don't emit `DeviceFullInitEvent(CONFIGURED)` — entities are
            # partial after a failed rebuild. A newer operation that is waiting has to
            # finish the rebuild, so keep it marked as unfinished.
            return None

        self._unfinished_rebuilds.discard(new_zigpy_device.ieee)
        self._emit_device_full_init(zha_device, DevicePairingStatus.CONFIGURED)
        return zha_device

    async def async_reinterview_device(self, ieee: EUI64) -> None:
        """Re-interview a device.

        Called by HA when the user triggers a device reconfigure.  If the
        re-interview succeeds, the ``device_reinterviewed`` listener handles
        the full rebuild.  If it fails, zigpy preserves the old device.
        """
        zha_device = self._devices.get(ieee)
        if zha_device is None:
            _LOGGER.warning("Device %s not found for reinterview", ieee)
            return

        if zha_device.is_active_coordinator:
            _LOGGER.debug("Skipping reinterview for active coordinator %s", ieee)
            return

        old_zigpy_device = zha_device.device
        try:
            await old_zigpy_device.reinterview()
        finally:
            # On swap success, zigpy fires `device_reinterviewed` and the
            # resulting rebuild calls `async_configure()` which emits its own
            # reconfigure-done signal.  Only emit here when no swap occurred
            # (no-op, internal failure, or `reinterview()` raising) so the HA
            # frontend unsticks without a duplicate signal.
            if self.application_controller.devices.get(ieee) is old_zigpy_device:
                zha_device.emit_reconfigure_done()

    def device_left(self, device: zigpy.device.ZigbeeDevice) -> None:
        """Handle device leaving the network."""
        zha_device = self._devices.get(device.ieee)
        if zha_device is not None:
            zha_device.on_network = False

        self.async_update_device(device, available=False)
        self.emit(
            ZHA_GW_MSG_DEVICE_LEFT, DeviceLeftEvent(ieee=device.ieee, nwk=device.nwk)
        )

    def group_member_removed(
        self, zigpy_group: zigpy.group.Group, endpoint: zigpy.endpoint.Endpoint
    ) -> None:
        """Handle zigpy group member removed event."""
        # need to handle endpoint correctly on groups
        zha_group = self.get_or_create_group(zigpy_group)
        zha_group.clear_caches()

        for entity in discovery.discover_group_entities(zha_group):
            entity.on_add()

        for group_entity in zha_group.group_entities.values():
            group_entity.on_members_changed()

        zha_group.info("group_member_removed - endpoint: %s", endpoint)
        self._emit_group_gateway_message(zigpy_group, ZHA_GW_MSG_GROUP_MEMBER_REMOVED)

    def group_member_added(
        self, zigpy_group: zigpy.group.Group, endpoint: zigpy.endpoint.Endpoint
    ) -> None:
        """Handle zigpy group member added event."""
        # need to handle endpoint correctly on groups
        zha_group = self.get_or_create_group(zigpy_group)
        zha_group.clear_caches()

        for entity in discovery.discover_group_entities(zha_group):
            entity.on_add()

        for group_entity in zha_group.group_entities.values():
            group_entity.on_members_changed()

        zha_group.info("group_member_added - endpoint: %s", endpoint)
        self._emit_group_gateway_message(zigpy_group, ZHA_GW_MSG_GROUP_MEMBER_ADDED)

    def group_added(self, zigpy_group: zigpy.group.Group) -> None:
        """Handle zigpy group added event."""
        zha_group = self.get_or_create_group(zigpy_group)
        zha_group.info("group_added")
        # need to dispatch for entity creation here
        self._emit_group_gateway_message(zigpy_group, ZHA_GW_MSG_GROUP_ADDED)

    def group_removed(self, zigpy_group: zigpy.group.Group) -> None:
        """Handle zigpy group removed event."""
        self._emit_group_gateway_message(zigpy_group, ZHA_GW_MSG_GROUP_REMOVED)
        zha_group = self._groups.pop(zigpy_group.group_id)
        zha_group.info("group_removed")

    def _emit_group_gateway_message(  # pylint: disable=unused-argument
        self,
        zigpy_group: zigpy.group.Group,
        gateway_message_type: str,
    ) -> None:
        """Send the gateway event for a zigpy group event."""
        zha_group = self._groups.get(zigpy_group.group_id)
        if zha_group is not None:
            self.emit(
                gateway_message_type,
                GroupEvent(
                    event=gateway_message_type,
                    group_info=zha_group.state,
                ),
            )

    def device_removed(self, device: zigpy.device.BaseDevice) -> None:
        """Handle device being removed from the network."""
        _LOGGER.info("Removing device %s - %s", device.ieee, f"0x{device.nwk:04x}")
        if (init_task := self._device_init_tasks.get(device.ieee)) is not None:
            init_task.cancel()
        self._unfinished_rebuilds.discard(device.ieee)
        self._unannounced_joins.discard(device.ieee)

        zha_device = self._devices.pop(device.ieee, None)
        if zha_device is not None:
            device_info = zha_device.extended_device_info
            self.track_task(
                create_eager_task(
                    self._async_remove_device(zha_device),
                    name="Gateway._async_remove_device",
                )
            )
            if device_info is not None:
                self.emit(
                    ZHA_GW_MSG_DEVICE_REMOVED,
                    DeviceRemovedEvent(device_info=device_info),
                )

    async def _async_remove_device(self, zha_device: BaseDevice) -> None:
        """Tear down a removed device, after its cancelled initialization has ended.

        Otherwise the initialization could still create entities after the teardown.
        """
        async with self._device_locks[zha_device.ieee]:
            await zha_device.on_remove()

    def _emit_device_full_init(
        self, zha_device: BaseDevice, pairing_status: DevicePairingStatus
    ) -> None:
        """Announce an initialized device, unless the operation was superseded."""
        if self._is_operation_superseded(zha_device):
            return

        new_join = zha_device.ieee in self._unannounced_joins
        self._unannounced_joins.discard(zha_device.ieee)
        self.emit(
            ZHA_GW_MSG_DEVICE_FULL_INIT,
            DeviceFullInitEvent(
                device_info=ExtendedDeviceInfoWithPairingStatus(
                    pairing_status=pairing_status,
                    **zha_device.extended_device_info.__dict__,
                ),
                new_join=new_join,
            ),
        )

    def get_device(self, ieee: EUI64) -> BaseDevice | None:
        """Return Device for given ieee."""
        return self._devices.get(ieee)

    def get_group(self, group_id_or_name: int | str) -> Group | None:
        """Return Group for given group id or group name."""
        if isinstance(group_id_or_name, str):
            for group in self.groups.values():
                if group.name == group_id_or_name:
                    return group
            return None
        return self.groups.get(group_id_or_name)

    @property
    def state(self) -> State:
        """Return the active coordinator's network state."""
        return self.application_controller.state

    @property
    def devices(self) -> dict[EUI64, BaseDevice]:
        """Return devices."""
        return self._devices

    @property
    def groups(self) -> dict[int, Group]:
        """Return groups."""
        return self._groups

    def get_zigbee_device(self, ieee: EUI64) -> Device:
        """Look up a Zigbee device by IEEE address."""
        device = self._devices[ieee]
        if not isinstance(device, Device):
            raise ZHAException(f"Device {ieee} is not a Zigbee device")
        return device

    def get_or_create_device(self, zigpy_device: zigpy.device.BaseDevice) -> BaseDevice:
        """Get or create a ZHA device."""
        if (zha_device := self._devices.get(zigpy_device.ieee)) is None:
            zha_device = Device.new(zigpy_device, self)
            self._devices[zigpy_device.ieee] = zha_device

        return zha_device

    def get_or_create_group(self, zigpy_group: zigpy.group.Group) -> Group:
        """Get or create a ZHA group."""
        zha_group = self._groups.get(zigpy_group.group_id)
        if zha_group is None:
            zha_group = Group(self, zigpy_group)
            self._groups[zigpy_group.group_id] = zha_group
        return zha_group

    def async_update_device(
        self,
        sender: zigpy.device.ZigbeeDevice,
        available: bool = True,
    ) -> None:
        """Update device that has just become available."""
        if sender.ieee in self.devices:
            device = self.devices[sender.ieee]
            # avoid a race condition during new joins
            if device.status is DeviceStatus.INITIALIZED:
                device.update_available(available)

    async def async_device_initialized(self, device: zigpy.device.BaseDevice) -> None:
        """Handle device joined and basic information discovered (async)."""
        zha_device = self.get_or_create_device(device)
        _LOGGER.debug(
            "device - %s:%s entering async_device_initialized - is_new_join: %s",
            device.nwk,
            device.ieee,
            zha_device.status is not DeviceStatus.INITIALIZED,
        )

        if device.ieee in self._unfinished_rebuilds:
            # The rebuild after a re-interview failed or was cancelled by this join: the
            # ZHA device can still use the old zigpy device and lacks entities
            rebuilt_device = await self._async_device_reinterviewed(device)
            if rebuilt_device is None:
                return
            zha_device = rebuilt_device
            zha_device.on_network = True
        elif zha_device.status is DeviceStatus.INITIALIZED:
            # ZHA already has an initialized device so either the device was assigned a
            # new nwk or device was physically reset and added again without being removed
            _LOGGER.debug(
                "device - %s:%s has been reset and re-added or its nwk address changed",
                device.nwk,
                device.ieee,
            )
            await self._async_device_rejoined(zha_device)
        else:
            _LOGGER.debug(
                "device - %s:%s has joined the ZHA zigbee network",
                device.nwk,
                device.ieee,
            )
            await self._async_device_joined(zha_device)

        self._emit_device_full_init(zha_device, DevicePairingStatus.INITIALIZED)

    async def _async_device_joined(self, zha_device: BaseDevice) -> None:
        self._unannounced_joins.add(zha_device.ieee)
        zha_device.available = True
        zha_device.on_network = True

        async with self.request_priority(t.PacketPriority.HIGH):
            await zha_device.async_configure()
            await zha_device.async_initialize()

        self._emit_device_full_init(zha_device, DevicePairingStatus.CONFIGURED)

    async def _async_device_rejoined(self, zha_device: BaseDevice) -> None:
        _LOGGER.debug(
            "skipping discovery for previously discovered device - %s:%s",
            zha_device.nwk,
            zha_device.ieee,
        )
        # we don't have to do this on a nwk swap
        # but we don't have a way to tell currently
        await zha_device.async_configure()

        self._emit_device_full_init(zha_device, DevicePairingStatus.CONFIGURED)
        # Mark the device as unavailable, `async_initialize` will be called later
        zha_device.available = False
        zha_device.on_network = True

    def _is_groupable_member(self, member: GroupMemberReference) -> bool:
        """Return whether a group member refers to an endpoint that can join a group."""
        device = self.devices.get(member.ieee)

        # Only Zigbee devices can be group members
        if not isinstance(device, Device):
            return False

        # the endpoints with a `Groups` cluster to join, which is also what Home
        # Assistant offers in its "Add group" page (not a coroutine, despite the
        # name)
        return member.endpoint_id in device.async_get_groupable_endpoints()

    def _get_unused_group_id(self) -> int:
        """Return a random group ID that is not in use."""
        # Random rather than filling gaps, so a freed ID is not handed out again: an
        # offline device may still hold it in its `Groups` cluster, and Home Assistant
        # restores a deleted group entity (unique ID derived from the group ID)
        zigpy_groups = self.application_controller.groups

        for _ in range(GROUP_ID_ALLOCATION_ATTEMPTS):
            candidate = random.randint(MIN_ALLOCATED_GROUP_ID, MAX_ALLOCATED_GROUP_ID)

            if candidate not in zigpy_groups and candidate not in RESERVED_GROUP_IDS:
                return candidate

        raise ZHAException("No unused Zigbee group ID is available")

    async def async_create_zigpy_group(
        self,
        name: str,
        members: list[GroupMemberReference] | None,
        group_id: int | None = None,
    ) -> Group:
        """Create a new Zigpy Zigbee group."""
        # zigpy's groups are the source of truth: a group we do not know about yet
        # would be silently reused by `Groups.add_group`
        zigpy_groups = self.application_controller.groups

        if group_id is None:
            group_id = self._get_unused_group_id()
        elif not MIN_GROUP_ID <= group_id <= MAX_GROUP_ID:
            raise ZHAException(
                f"Group ID 0x{group_id:04x} is not a valid Zigbee group ID,"
                f" it must be between 0x{MIN_GROUP_ID:04x} and 0x{MAX_GROUP_ID:04x}"
            )
        elif group_id in zigpy_groups:
            raise ZHAException(
                f"Group ID 0x{group_id:04x} is already used by group"
                f" '{zigpy_groups[group_id].name}'"
            )

        # the name only has to be unique among the groups ZHA presents: it is the
        # group ID that `Groups.add_group` keys on
        if self.get_group(name) is not None:
            raise ZHAException(f"A group named '{name}' already exists")

        if members is not None and (
            ungroupable_members := dict.fromkeys(
                f"{member.ieee} endpoint {member.endpoint_id}"
                for member in members
                if not self._is_groupable_member(member)
            )
        ):
            raise ZHAException(
                f"Cannot add members to group '{name}' that are not groupable device"
                f" endpoints: {', '.join(ungroupable_members)}"
            )

        zigpy_group = zigpy_groups.add_group(group_id, name)

        if members is not None:
            tasks = []
            for member in members:
                _LOGGER.debug(
                    (
                        "Adding member with IEEE: %s and endpoint ID: %s to group:"
                        " %s:0x%04x"
                    ),
                    member.ieee,
                    member.endpoint_id,
                    name,
                    group_id,
                )
                member_device = self.devices[member.ieee]
                assert isinstance(member_device, Device)
                tasks.append(
                    member_device.async_add_endpoint_to_group(
                        member.endpoint_id, group_id
                    )
                )
            await asyncio.gather(*tasks)

        if zigpy_groups.get(group_id) is not zigpy_group:
            # adding the members is awaited, so the group can be removed in the
            # meantime: returning it would leave a group behind that zigpy, and
            # therefore no device, knows anything about
            raise ZHAException(f"Group '{name}' was removed while it was being created")

        return self.get_or_create_group(zigpy_group)

    async def async_remove_device(self, ieee: EUI64) -> None:
        """Remove a device from ZHA."""
        if not (device := self.devices.get(ieee)):
            _LOGGER.debug("Device: %s could not be found", ieee)
            return
        if device.is_active_coordinator:
            _LOGGER.info("Removing the active coordinator (%s) is not allowed", ieee)
            return
        for group_id, group in self.groups.items():
            for member_ieee_endpoint_id in list(group.zigpy_group.members.keys()):
                if member_ieee_endpoint_id[0] == ieee:
                    # Only Zigbee devices can be group members
                    assert isinstance(device, Device)
                    await device.async_remove_from_group(group_id)

        await self.application_controller.remove(ieee)

    async def async_remove_zigpy_group(self, group_id: int) -> None:
        """Remove a Zigbee group from Zigpy."""
        if not (group := self.groups.get(group_id)):
            _LOGGER.debug("Group: 0x%04x could not be found", group_id)
            return
        if group.members:
            tasks = []
            for member in group.members:
                tasks.append(member.async_remove_from_group())
            if tasks:
                await asyncio.gather(*tasks)
        self.application_controller.groups.pop(group_id)

    async def shutdown(self) -> None:
        """Stop ZHA Controller Application."""
        if self.shutting_down:
            _LOGGER.debug("Ignoring duplicate shutdown event")
            return

        self.shutting_down = True

        self.global_updater.stop()

        if self.application_controller is not None:
            self.application_controller.remove_listener(self)
            self.application_controller.groups.remove_listener(self)

        # End all operations on devices first, they would create entities again. No new
        # ones start without the listeners.
        for init_task in list(self._device_init_tasks.values()):
            init_task.cancel()
        for device_lock in list(self._device_locks.values()):
            async with device_lock:
                pass

        for device in self._devices.values():
            # Also when `on_remove` fails, so no availability check outlives the gateway
            device.stop_availability_check()
            try:
                await device.on_remove()
            except Exception:
                _LOGGER.warning(
                    "Failed to remove device %s during shutdown",
                    device,
                    exc_info=True,
                )

        for group in self._groups.values():
            try:
                await group.on_remove()
            except Exception:
                _LOGGER.warning(
                    "Failed to remove group %s during shutdown",
                    group,
                    exc_info=True,
                )

        _LOGGER.debug("Shutting down ZHA ControllerApplication")
        if self.application_controller is not None:
            await self.application_controller.shutdown()
            self.application_controller = None
            # give bellows thread callback a chance to run
            await asyncio.sleep(SHUT_DOWN_DELAY_S)

        await super().shutdown()

        self._devices.clear()
        self._groups.clear()
        self._unfinished_rebuilds.clear()
        self._unannounced_joins.clear()

    def handle_message(  # pylint: disable=unused-argument
        self,
        sender: zigpy.device.ZigbeeDevice,
        profile: int,
        cluster: int,
        src_ep: int,
        dst_ep: int,
        message: bytes,
    ) -> None:
        """Handle message from a device Event handler."""
        if sender.ieee in self.devices and not self.devices[sender.ieee].available:
            self.devices[sender.ieee].on_network = True
            self.async_update_device(sender, available=True)

    async def network_scan(
        self, channels: t.Channels, duration_exp: int
    ) -> AsyncGenerator[t.NetworkBeacon, None]:
        """Scan for 802.15.4 networks, if supported."""
        async for network in self.application_controller.network_scan(
            channels=channels, duration_exp=duration_exp
        ):
            yield network

    async def energy_scan(
        self, channels: t.Channels, duration_exp: int, count: int
    ) -> dict[int, float]:
        """Run an energy detection scan."""
        return await self.application_controller.energy_scan(
            channels=channels, duration_exp=duration_exp, count=count
        )
