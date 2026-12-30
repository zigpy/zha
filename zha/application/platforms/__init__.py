"""Platform module for Zigbee Home Automation."""

from __future__ import annotations

from abc import abstractmethod
import asyncio
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
import dataclasses
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, final

from zigpy.profiles.zha import PROFILE_ID as ZHA_PROFILE_ID
from zigpy.profiles.zll import PROFILE_ID as ZLL_PROFILE_ID
from zigpy.types import ClusterId
from zigpy.types.named import EUI64
from zigpy.typing import UNDEFINED, UndefinedType
import zigpy.zcl
from zigpy.zcl import (
    AttributeReadEvent,
    AttributeReportedEvent,
    AttributeUpdatedEvent,
    AttributeWrittenEvent,
    ReportingConfig,
)
from zigpy.zcl.foundation import ZCLAttributeDef

from zha.application import EntityType, Platform
from zha.application.const import UniqueIdMigration
from zha.const import STATE_CHANGED
from zha.debounce import Debouncer
from zha.event import EventBase
from zha.exceptions import ZHAException
from zha.mixins import LogMixin
from zha.zigbee.store import (
    ENTITY_STATE_NAMESPACE,
    DeviceValueWriter,
    entity_state_key,
    get_device_store,
    get_store_namespace,
)

if TYPE_CHECKING:
    from zigpy.store import (
        StoredValue,
        StoreNamespace,
        StoreValueDeletedEvent,
        StoreValueUpdatedEvent,
    )

    from zha.zigbee.child_device import ChildDevice
    from zha.zigbee.device import BaseDevice, Device
    from zha.zigbee.endpoint import Endpoint
    from zha.zigbee.group import Group


_LOGGER = logging.getLogger(__name__)

DEFAULT_UPDATE_GROUP_FROM_CHILD_DELAY: float = 0.5

# The events carrying a new or refreshed value of a cluster attribute
type AttributeEvent = (
    AttributeReadEvent
    | AttributeReportedEvent
    | AttributeUpdatedEvent
    | AttributeWrittenEvent
)

ENTITY_REGISTRY: dict[ClusterId | int, list[type[ZclPlatformEntity]]] = defaultdict(
    list
)
GROUP_ENTITY_REGISTRY: list[type[GroupEntity]] = []

# `frozenset()` creates a new 216-byte object on every call, entity states share this one
EMPTY_FROZENSET: Final[frozenset[str]] = frozenset()


class PlatformFeatureGroup(StrEnum):
    """Feature groups for platform entities."""

    # OnOff server clusters can be turned into lights, shades, or switches (fallback)
    LIGHT_OR_SWITCH_OR_SHADE = "light_or_switch_or_shade"

    # OnOff client clusters can be turned into manufacturer-specific motion sensors or
    # fall back to generic binary sensors
    BINARY_SENSOR = "binary_sensor"

    # Thermostat entities encompass the functionality of Fan entities
    THERMOSTAT_FAN = "thermostat_fan"

    # Model-specific overrides for HVAC action
    HVAC_ACTION = "hvac_action"

    # Model-specific overrides for VOC level
    VOC_LEVEL = "voc_level"

    # Manufacturer-specific overrides for EM active power polling
    EM_ACTIVE_POWER = "em_active_power"

    # Suppress EM cluster polling for devices known to report reliably
    EM_POLLING = "em_polling"

    # Model-specific overrides for local temperature calibration
    LOCAL_TEMPERATURE_CALIBRATION = "local_temperature_calibration"

    # Prefer OTA client update entities over OTA server update entities
    OTA_UPDATE = "ota_update"

    # IAS WD siren entity selection
    SIREN = "siren"


@dataclass(frozen=True)
class AttrConfig:
    """Per-attribute configuration for cluster setup."""

    read_on_startup: bool
    reporting: ReportingConfig | None = None

    # Whether `reporting` replaces the non-overriding reporting configs other
    # entities declare for the same attribute, instead of being merged with them.
    # By default the tightest config wins, which means a config can only ever make
    # reporting more frequent. Device specific configs (e.g. from quirks) set this to
    # relax ZHA's built-in defaults, such as for devices reporting with a high
    # divisor. Multiple overriding configs are still merged with each other.
    reporting_override: bool = False

    def __post_init__(self) -> None:
        """Validate the configuration."""
        if self.reporting_override and self.reporting is None:
            raise ValueError("reporting_override requires a reporting config")


@dataclass(frozen=True)
class ClusterConfig:
    """Per-cluster configuration."""

    # Whether to bind this cluster to the coordinator.
    bind: bool = False

    # Per-attribute configuration keyed by ZCL attribute definition or name.
    attributes: dict[ZCLAttributeDef | str, AttrConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class ClusterMatch:
    """Declares which clusters an entity requires for discovery."""

    server_clusters: frozenset[int] = frozenset()
    client_clusters: frozenset[int] = frozenset()
    optional_server_clusters: frozenset[int] = frozenset()
    optional_client_clusters: frozenset[int] = frozenset()

    # Strict filters: if present, device info must match
    manufacturers: frozenset[str] | None = None
    models: frozenset[str] | None = None
    exposed_features: frozenset[str] | None = None
    not_exposed_features: frozenset[str] | None = None

    # `None` matches any profile.
    profile_ids: frozenset[int] | None = frozenset({ZHA_PROFILE_ID, ZLL_PROFILE_ID})

    # Profile and device type filters
    profile_device_types: frozenset[tuple[int, int]] | None = None
    not_profile_device_types: frozenset[tuple[int, int]] | None = None

    # For a given feature, only entities with the highest priority will be considered
    feature_priority: tuple[PlatformFeatureGroup, int] | None = None

    # By default ClusterMatch skips clusters whose ep_attribute was renamed by
    # a quirk (so a Switch entity doesn't auto-attach to a Tuya-renamed OnOff
    # cluster). Bind-only virtual entities can opt back in via this flag, since
    # they don't care about cluster semantics — only that the cluster_id is
    # what they target.
    match_renamed_clusters: bool = False

    def __post_init__(self) -> None:
        """Validate the ClusterMatch."""
        if self.profile_device_types is not None and self.profile_ids is not None:
            profile_device_type_profiles = {p for p, _ in self.profile_device_types}

            if not profile_device_type_profiles <= self.profile_ids:
                raise ValueError(
                    "profile_device_types contain profiles not in profile_ids: "
                    f"{profile_device_type_profiles - self.profile_ids}"
                )


def register_entity[T: type[ZclPlatformEntity]](
    cluster_id: ClusterId | int,
) -> Callable[[T], T]:
    """Register an entity class for discovery."""

    def inner(cls: T) -> T:
        ENTITY_REGISTRY[cluster_id].append(cls)
        return cls

    return inner


def register_group_entity(cls: type[GroupEntity]) -> type[GroupEntity]:
    """Register a group entity class for discovery."""
    GROUP_ENTITY_REGISTRY.append(cls)
    return cls


class EntityCategory(StrEnum):
    """Category of an entity."""

    # Config: An entity which allows changing the configuration of a device.
    CONFIG = "config"

    # Diagnostic: An entity exposing some configuration parameter,
    # or diagnostics of a device.
    DIAGNOSTIC = "diagnostic"


@dataclasses.dataclass(frozen=True, kw_only=True)
class BaseEntityState:
    """State for the base entity."""

    fallback_name: str
    unique_id: str
    migrate_unique_ids: frozenset[str]
    platform: str
    class_name: str
    translation_key: str | None
    translation_placeholders: dict[str, str] | None
    device_class: str | None
    state_class: str | None
    entity_category: str | None
    entity_registry_enabled_default: bool
    enabled: bool = True
    primary: bool

    extra_state_attribute_names: frozenset[str]

    # For platform entities
    device_ieee: EUI64 | None
    endpoint_id: int | None
    available: bool | None
    # The id of the child device of `device_ieee` the entity belongs to, if any
    child_device_id: str | None = None

    # For group entities
    group_id: int | None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the extra state attributes as a name to value mapping."""
        return {name: getattr(self, name) for name in self.extra_state_attribute_names}


@dataclasses.dataclass(frozen=True, kw_only=True)
class BaseIdentifiers:
    """Identifiers for the base entity."""

    unique_id: str
    platform: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class PlatformEntityIdentifiers(BaseIdentifiers):
    """Identifiers for the platform entity."""

    device_ieee: EUI64
    endpoint_id: int | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class GroupEntityIdentifiers(BaseIdentifiers):
    """Identifiers for the group entity."""

    group_id: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class EntityStateChangedEvent:
    """Event for when an entity state changes."""

    event_type: Final[str] = "entity"
    event: Final[str] = STATE_CHANGED
    platform: str
    unique_id: str
    device_ieee: EUI64 | None = None
    endpoint_id: int | None = None
    group_id: int | None = None
    state_diff: dict[str, Any]


def compute_state_diff(
    old: BaseEntityState | None, new: BaseEntityState
) -> dict[str, Any]:
    """Return the fields of `new` that differ from `old`."""
    new_values = new.__dict__

    if old is None:
        return dict(new_values)

    old_values = old.__dict__
    return {
        name: value for name, value in new_values.items() if old_values[name] != value
    }


class BaseEntity(LogMixin, EventBase):
    """Base class for entities."""

    PLATFORM: Platform

    async def async_configure_cluster(self, cluster: Any) -> None:
        """Run post-bind cluster-level setup (override in subclasses)."""

    async def async_initialize_cluster(self, cluster: Any) -> None:
        """Run post-initialize cluster-level work (override in subclasses)."""

    _attr_fallback_name: str | None = None
    _attr_icon: str | None = None
    _attr_translation_key: str | None = None
    _attr_translation_placeholders: dict[str, str] | None = None
    _attr_entity_category: EntityCategory | None = None
    _attr_entity_registry_enabled_default: bool = True
    _attr_device_class: str | None = None
    _attr_state_class: str | None = None
    _attr_enabled: bool = True
    _attr_extra_state_attribute_names: set[str] | None = None

    # Explicitly marks the entity as (not) primary, set by entity classes and quirks.
    # It takes precedence over (and is never overwritten by) the weight-based primary
    # entity election, whose result is held by the device.
    _attr_primary: bool | None = None

    # When two entities both want to be primary, the one with the higher weight will be
    # chosen. If there is a tie, both lose.
    _attr_primary_weight: int = 0

    def __init__(self, unique_id: str) -> None:
        """Initialize the platform entity."""
        super().__init__()

        self._unique_id: str = unique_id
        self._migrate_unique_ids: list[str] = []

        self.__previous_state: Any = None
        self._tracked_tasks: list[asyncio.Task] = []
        self._tracked_handles: list[asyncio.Handle] = []
        self._on_remove_callbacks: list[Callable[[], None]] = []

    def is_supported(self) -> bool:
        """Return if the entity is supported for the device."""
        return self._is_supported()

    def _is_supported(self) -> bool:
        """Return if the entity is supported for the device, internal."""
        return True

    def is_supported_in_list(self, entities: Collection[BaseEntity]) -> bool:
        """Return if the entity is supported given all other entities."""
        return True

    def recompute_capabilities(self) -> None:
        """Recompute capabilities and feature flags."""
        pass

    @property
    def enabled(self) -> bool:
        """Return the entity enabled state."""
        return self._attr_enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        """Set the entity enabled state."""
        self._attr_enabled = value

    @property
    def primary(self) -> bool:
        """Return if the entity is the primary device control."""
        return bool(self._attr_primary)

    @property
    def primary_weight(self) -> int:
        """Return the primary weight of the entity."""
        return self._attr_primary_weight

    @property
    def child_device(self) -> ChildDevice | None:
        """Return the child device the entity belongs to, if any."""
        return None

    @property
    def fallback_name(self) -> str | None:
        """Return the entity fallback name for when a translation key is unavailable."""
        return self._attr_fallback_name

    @property
    def icon(self) -> str | None:
        """Return the entity icon."""
        return self._attr_icon

    @property
    def translation_key(self) -> str | None:
        """Return the translation key."""
        if hasattr(self, "_attr_translation_key"):
            return self._attr_translation_key
        return None

    @property
    def translation_placeholders(self) -> dict[str, str] | None:
        """Return the translation placeholders."""
        return self._attr_translation_placeholders

    @property
    def entity_category(self) -> EntityCategory | None:
        """Return the entity category."""
        if hasattr(self, "_attr_entity_category"):
            return self._attr_entity_category
        return None

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return the entity category."""
        return self._attr_entity_registry_enabled_default

    @property
    def device_class(self) -> str | None:
        """Return the device class."""
        return self._attr_device_class

    @property
    def state_class(self) -> str | None:
        """Return the state class."""
        return self._attr_state_class

    @final
    @property
    def unique_id(self) -> str:
        """Return the unique id."""
        return self._unique_id

    @final
    @property
    def migrate_unique_ids(self) -> frozenset[str]:
        """Return the previous unique ids to migrate from, if any."""
        return frozenset(self._migrate_unique_ids) or EMPTY_FROZENSET

    @cached_property
    def identifiers(self) -> BaseIdentifiers:
        """Return a dict with the information necessary to identify this entity."""
        return BaseIdentifiers(
            unique_id=self.unique_id,
            platform=self.PLATFORM,
        )

    @property
    def state(self) -> BaseEntityState:
        """Return the state of this entity."""
        return BaseEntityState(
            unique_id=self.unique_id,
            migrate_unique_ids=self.migrate_unique_ids,
            platform=self.PLATFORM,
            class_name=self.__class__.__name__,
            fallback_name=self.fallback_name,
            translation_key=self.translation_key,
            translation_placeholders=self.translation_placeholders,
            device_class=self.device_class,
            state_class=self.state_class,
            entity_category=self.entity_category,
            entity_registry_enabled_default=self.entity_registry_enabled_default,
            enabled=self.enabled,
            primary=self.primary,
            extra_state_attribute_names=(
                frozenset(self._attr_extra_state_attribute_names or ())
                or EMPTY_FROZENSET
            ),
            # Set by platform entities
            device_ieee=None,
            endpoint_id=None,
            available=None,
            # Set by group entities
            group_id=None,
        )

    def enable(self) -> None:
        """Enable the entity."""
        self.enabled = True

    def disable(self) -> None:
        """Disable the entity."""
        self.enabled = False

    def on_add(self) -> None:
        """Run when entity is added."""
        pass

    async def on_remove(self) -> None:
        """Cancel tasks and timers this entity owns."""
        while self._on_remove_callbacks:
            callback = self._on_remove_callbacks.pop()
            self.debug("Running remove callback: %s", callback)
            callback()

        for handle in self._tracked_handles:
            self.debug("Cancelling handle: %s", handle)
            handle.cancel()

        tasks = [t for t in self._tracked_tasks if not (t.done() or t.cancelled())]
        for task in tasks:
            self.debug("Cancelling task: %s", task)
            task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.gather(*tasks, return_exceptions=True)

    def maybe_emit_state_changed_event(self) -> None:
        """Send the state of this platform entity."""
        state = self.state
        previous_state = self.__previous_state
        if previous_state != state:
            self.emit(
                STATE_CHANGED,
                EntityStateChangedEvent(
                    **self.identifiers.__dict__,
                    state_diff=compute_state_diff(previous_state, state),
                ),
            )
            self.__previous_state = state

    def subscribe_state(
        self, callback: Callable[[EntityStateChangedEvent], None]
    ) -> Callable[[], None]:
        """Subscribe to state changes, receiving the full state as the first event."""
        self.maybe_emit_state_changed_event()
        unsub = self.on_event(STATE_CHANGED, callback)

        try:
            callback(
                EntityStateChangedEvent(
                    **self.identifiers.__dict__,
                    state_diff=compute_state_diff(None, self.__previous_state),
                )
            )
        except Exception:
            unsub()
            raise

        return unsub

    def log(self, level: int, msg: str, *args: Any, **kwargs: Any) -> None:
        """Log a message."""
        msg = f"%s: {msg}"
        args = (self._unique_id,) + args
        _LOGGER.log(level, msg, *args, **kwargs)


class PlatformEntity(BaseEntity):
    """Class that represents a device-bound entity for a device platform."""

    # suffix to add to the unique_id of the entity. Used for multi
    # entities using the same cluster.
    _unique_id_suffix: str | None = None

    _migrate_platform_unique_ids: tuple[tuple[UniqueIdMigration, str]] | None = None

    # Explicitly assigns the entity to a child device of its device by child device id,
    # or keeps it on the main device with `None`. `UNDEFINED` derives it from the
    # endpoint (see `zha.zigbee.child_device`).
    _attr_child_device_id: str | None | UndefinedType = UNDEFINED

    # Fields of host-side state that no ZCL attribute holds, such as a light's
    # brightness before it was turned off. They are kept in the device's store and
    # restored when the entity is added. By default, field `x` is attribute `_x`.
    _persisted_state_fields: tuple[str, ...] = ()

    def __init__(
        self,
        device: BaseDevice,
        *,
        unique_id: str,
        force_create: bool = False,
        fallback_name: str | None = None,
        translation_key: str | None = None,
        translation_placeholders: Mapping[str, str] | None = None,
        unique_id_suffix: str | None = None,
        entity_type: EntityType | None = None,
        primary: bool | None = None,
        initially_disabled: bool = False,
        child_device_id: str | None | UndefinedType = UNDEFINED,
        **kwargs: Any,
    ):
        """Initialize the platform entity.

        The generic config keywords (`fallback_name`, `translation_key`, `entity_type`,
        etc.) override the class's values when given; the platform subclasses add their
        own keywords. `force_create=True` creates the entity without checking if it is
        supported.
        """
        self._force_create = force_create

        self._apply_entity_config(
            fallback_name=fallback_name,
            translation_key=translation_key,
            translation_placeholders=translation_placeholders,
            unique_id_suffix=unique_id_suffix,
            entity_type=entity_type,
            primary=primary,
            initially_disabled=initially_disabled,
            child_device_id=child_device_id,
        )

        self._unique_id_base = unique_id

        if self._unique_id_suffix is not None:
            unique_id = f"{unique_id}-{self._unique_id_suffix}"

        super().__init__(unique_id=unique_id, **kwargs)

        self._device: BaseDevice = device
        self._child_device: ChildDevice | None = None

        # Persisted state is only saved once it has been loaded, so that the defaults
        # set in `__init__` never overwrite a stored record
        self._persisted_state_loaded: bool = False
        # Fields the store holds for this entity: restored from it, or saved to it.
        # Home Assistant's restored copies of these are older and are ignored.
        self._stored_state_fields: frozenset[str] = frozenset()
        # The fields as they were right after loading
        self._loaded_state: dict[str, Any] | None = None

    def _apply_entity_config(
        self,
        *,
        fallback_name: str | None,
        translation_key: str | None,
        translation_placeholders: Mapping[str, str] | None,
        unique_id_suffix: str | None,
        entity_type: EntityType | None,
        primary: bool | None,
        initially_disabled: bool,
        child_device_id: str | None | UndefinedType = UNDEFINED,
    ) -> None:
        """Apply the generic entity configuration keywords that are given."""
        if initially_disabled:
            self._attr_entity_registry_enabled_default = False

        if fallback_name:
            self._attr_fallback_name = fallback_name

        if translation_key:
            self._attr_translation_key = translation_key

        if translation_placeholders:
            self._attr_translation_placeholders = translation_placeholders

        if unique_id_suffix is not None:
            self._unique_id_suffix = unique_id_suffix

        if entity_type == EntityType.CONFIG:
            self._attr_entity_category = EntityCategory.CONFIG
        elif entity_type == EntityType.DIAGNOSTIC:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        elif entity_type == EntityType.STANDARD:
            self._attr_entity_category = None

        if primary is not None:
            self._attr_primary = primary

        if child_device_id is not UNDEFINED:
            self._attr_child_device_id = child_device_id

    @property
    def device(self) -> BaseDevice:
        """Return the device."""
        return self._device

    @property
    def force_create(self) -> bool:
        """Return if the entity is created without checking if it is supported."""
        return self._force_create

    @property
    def unique_id_base(self) -> str:
        """Return the unique ID the entity was created with, without its suffix."""
        return self._unique_id_base

    @property
    def unique_id_suffix(self) -> str | None:
        """Return the suffix appended to the unique ID base, if any."""
        return self._unique_id_suffix

    @property
    def primary(self) -> bool:
        """Return if the entity is the primary device control."""
        if self._attr_primary is False:
            return False

        # An explicitly primary entity wins the election, unless it conflicts with
        # another one on the same (child) device. Until its device has run the
        # election (when the entity is added), no entity is primary.
        return self._device.is_primary_entity(self)

    @property
    def explicit_child_device_id(self) -> str | None | UndefinedType:
        """Return the explicitly assigned child device id (`None`: main device)."""
        return self._attr_child_device_id

    @property
    def child_device(self) -> ChildDevice | None:
        """Return the child device the entity belongs to, if any."""
        return self._child_device

    @child_device.setter
    def child_device(self, child_device: ChildDevice | None) -> None:
        """Set the child device the entity belongs to (set by its device)."""
        self._child_device = child_device

    @cached_property
    def identifiers(self) -> PlatformEntityIdentifiers:
        """Return a dict with the information necessary to identify this entity."""
        return PlatformEntityIdentifiers(
            unique_id=self.unique_id,
            platform=self.PLATFORM,
            device_ieee=self.device.ieee,
        )

    @property
    def available(self) -> bool:
        """Return true if the device this entity belongs to is available."""
        return self.device.available

    async def async_update(self) -> None:
        """Retrieve latest state.

        Default no-op: subclasses that need polling override this to read their
        own attributes directly from the relevant cluster(s).
        """

    @property
    def state(self) -> BaseEntityState:
        """Return the state of this entity."""
        return dataclasses.replace(
            super().state,
            device_ieee=self._device.ieee,
            available=self.available,
            child_device_id=(
                self._child_device.id if self._child_device is not None else None
            ),
        )

    def on_add(self) -> None:
        """Run when entity is added."""
        super().on_add()
        self._load_persisted_state()

    def maybe_emit_state_changed_event(self) -> None:
        """Send the state of this platform entity."""
        super().maybe_emit_state_changed_event()
        self._save_persisted_state()

    def _persisted_state_namespace(self) -> StoreNamespace | None:
        """Return the store namespace holding restore records, if there is a store."""
        return get_store_namespace(self._device.device, ENTITY_STATE_NAMESPACE)

    def _dump_persisted_state(self) -> dict[str, Any]:
        """Return the persisted fields as a JSON-compatible record."""
        return {
            name: getattr(self, f"_{name}") for name in self._persisted_state_fields
        }

    def _apply_persisted_state(self, record: Mapping[str, Any]) -> frozenset[str]:
        """Apply a stored record and return the names of the fields it restored."""
        restored = set()

        for name in self._persisted_state_fields:
            if name in record:
                setattr(self, f"_{name}", record[name])
                restored.add(name)

        return frozenset(restored)

    def _load_persisted_state(self) -> None:
        """Restore persisted fields from the device's store."""
        if not self._persisted_state_fields or self._persisted_state_loaded:
            return

        self._persisted_state_loaded = True
        namespace = self._persisted_state_namespace()

        if namespace is None:
            return

        key = entity_state_key(self.PLATFORM, self.unique_id)
        self._restore_persisted_record(namespace, key)
        self._loaded_state = self._dump_persisted_state()

    def _restore_persisted_record(self, namespace: StoreNamespace, key: str) -> None:
        """Apply the stored record of this entity, if there is one."""
        if key not in namespace:
            # The record follows the entity when its unique ID changes
            for old_unique_id in sorted(self.migrate_unique_ids):
                old_key = entity_state_key(self.PLATFORM, old_unique_id)

                if old_key in namespace:
                    namespace[key] = namespace[old_key]
                    del namespace[old_key]
                    break
            else:
                return

        record = namespace[key]

        if not isinstance(record, dict):
            self.warning("Ignoring invalid stored state %r", record)
            return

        try:
            self._stored_state_fields = self._apply_persisted_state(record)
        except Exception:  # noqa: BLE001
            self.error("Failed to restore stored state %r", record, exc_info=True)
            return

        if (
            ignored := (set(record) & set(self._persisted_state_fields))
            - self._stored_state_fields
        ):
            self.debug("Ignoring invalid stored %s in %r", sorted(ignored), record)

    def _save_persisted_state(self, *, take_over: Collection[str] = ()) -> None:
        """Store the persisted fields if they changed.

        Only the entity the device has added saves: discovery creates candidate
        copies of live entities, and a removed entity can still finish a command,
        and neither may overwrite the live entity's record. A field is only written
        once it is owned: restored from the record, changed since loading, or named
        in `take_over` because its value came from Home Assistant. Fields still at
        their loaded values are left out, and no record is created for them alone.
        """
        if not self._persisted_state_fields or not self._persisted_state_loaded:
            return

        if (
            self._device.platform_entities.get((self.PLATFORM, self.unique_id))
            is not self
        ):
            return

        namespace = self._persisted_state_namespace()

        if namespace is None:
            return

        key = entity_state_key(self.PLATFORM, self.unique_id)
        state = self._dump_persisted_state()
        loaded = self._loaded_state or {}

        # Fields changed since loading are newer than any copy Home Assistant kept.
        # A field still at its loaded value is not, and is left out of the record, so
        # that HA can still fill it after a restart.
        changed = {name for name in state if state[name] != loaded.get(name)}
        owned = self._stored_state_fields | changed | set(take_over)

        if not owned:
            return

        # Keys this version does not know, e.g. from a newer one, are kept
        stored = namespace.get(key)
        record = dict(stored) if isinstance(stored, dict) else {}
        record.update({name: state[name] for name in owned})

        if record != stored:
            namespace[key] = record

        self._stored_state_fields = frozenset(owned)


class DeviceValueEntity(PlatformEntity):
    """Platform entity showing a device value, kept in the device's store.

    A device value is state that is not a ZCL attribute, such as a Tuya datapoint or
    a setting only the host keeps. The entity is bound to the device only, so it
    needs no endpoint or cluster, and follows the value through the store.
    """

    # Set by the writable platforms: writes the value to the device (see
    # `DeviceValueWriter`). Without one, a written value is only kept in the store.
    _writer: DeviceValueWriter[Any] | None = None

    def __init__(
        self,
        device: BaseDevice,
        *,
        value: StoredValue[Any],
        **kwargs: Any,
    ) -> None:
        """Initialize the device value entity."""
        self._value = value
        super().__init__(device, **kwargs)

    def on_add(self) -> None:
        """Run when entity is added."""
        super().on_add()
        store = get_device_store(self._device.device)

        if store is not None:
            self._on_remove_callbacks.append(
                store.on_change(self._value, self._handle_value_changed)
            )

    def _handle_value_changed(
        self, event: StoreValueUpdatedEvent | StoreValueDeletedEvent
    ) -> None:
        """Handle the value being set or deleted."""
        self.maybe_emit_state_changed_event()

    def _get_value(self) -> Any:
        """Return the value, or `None` if it is absent or cannot be decoded."""
        store = get_device_store(self._device.device)

        if store is None:
            return None

        return store.get(self._value)

    async def _async_write_value(self, value: Any) -> None:
        """Write the value.

        With a writer, the writer sends it to the device and sets it in the store, and
        its errors propagate. Without one, the value is a setting only the host keeps
        and is set in the store here. Either way, the store's change callback updates
        the entity's state.
        """
        if self._writer is not None:
            await self._writer(self._device.device, value)
            return

        store = get_device_store(self._device.device)

        if store is None:
            raise ZHAException(
                f"Cannot write {self._value.key}: the device has no store"
            )

        store[self._value] = value


class ZclPlatformEntity(PlatformEntity):
    """Platform entity backed by ZCL cluster(s) on an endpoint."""

    # Direct cluster matching for discovery
    _cluster_match: ClusterMatch | None = None

    # Per-cluster configuration (keyed by cluster ID)
    _server_cluster_config: Mapping[int, ClusterConfig] = MappingProxyType({})

    _client_cluster_config: Mapping[int, ClusterConfig] = MappingProxyType({})

    # Set by entity classes driven by the clusters their platform's group entity
    # sends commands to. Only these entities can be part of a group.
    _attr_group_member: bool = False

    _device: Device

    def __init__(
        self,
        endpoint: Endpoint,
        device: Device,
        *,
        cluster: zigpy.zcl.Cluster,
        unique_id: str | None = None,
        legacy_discovery_unique_id: str | None = None,
        **kwargs: Any,
    ):
        """Initialize the ZCL platform entity.

        Default-discovery entities pass no config keywords. `unique_id` overrides the
        legacy unique ID base.
        """

        if legacy_discovery_unique_id is None:
            legacy_discovery_unique_id = (
                f"{device.ieee}-{endpoint.id}-{cluster.cluster_id}"
            )

        if unique_id is None:
            unique_id = legacy_discovery_unique_id

        self._endpoint = endpoint
        self._cluster: zigpy.zcl.Cluster = cluster

        super().__init__(
            device,
            unique_id=unique_id,
            **kwargs,
        )

    @property
    def device(self) -> Device:
        """Return the device."""
        return self._device

    @property
    def endpoint(self) -> Endpoint:
        """Return the endpoint."""
        return self._endpoint

    @property
    def cluster(self) -> zigpy.zcl.Cluster:
        """Return the ZCL cluster backing this entity."""
        return self._cluster

    def _listen_to_attribute_events(
        self, cluster: zigpy.zcl.Cluster, handler: Callable[[AttributeEvent], None]
    ) -> None:
        """Call `handler` for the attribute events of a cluster until removal."""
        for event_type in (
            AttributeReadEvent,
            AttributeReportedEvent,
            AttributeUpdatedEvent,
            AttributeWrittenEvent,
        ):
            self._on_remove_callbacks.append(
                cluster.on_event(event_type.event_type, handler)
            )

    @property
    def group_member(self) -> bool:
        """Return if the entity can be part of a group."""
        return self._attr_group_member

    def targets_cluster(
        self,
        cluster_id: int,
        cluster_type: zigpy.zcl.ClusterType | None = None,
    ) -> bool:
        """Return True if this entity targets the given cluster."""
        match = self._cluster_match
        if match is None:
            # Generated quirks-v2 entities have no class-level `_cluster_match`
            # but do have a concrete backing cluster; match against it directly.
            cluster = self.cluster
            if cluster.cluster_id != cluster_id:
                return False
            actual_type = (
                zigpy.zcl.ClusterType.Client
                if cluster.is_client
                else zigpy.zcl.ClusterType.Server
            )
            return cluster_type is None or cluster_type == actual_type

        in_server = (
            cluster_id in match.server_clusters
            or cluster_id in match.optional_server_clusters
        )
        in_client = (
            cluster_id in match.client_clusters
            or cluster_id in match.optional_client_clusters
        )

        if cluster_type == zigpy.zcl.ClusterType.Server:
            return in_server
        if cluster_type == zigpy.zcl.ClusterType.Client:
            return in_client
        return in_server or in_client

    @cached_property
    def identifiers(self) -> PlatformEntityIdentifiers:
        """Return a dict with the information necessary to identify this entity."""
        return PlatformEntityIdentifiers(
            unique_id=self.unique_id,
            platform=self.PLATFORM,
            device_ieee=self.device.ieee,
            endpoint_id=self.endpoint.id,
        )

    @property
    def state(self) -> BaseEntityState:
        """Return the state of this entity."""
        return dataclasses.replace(
            super().state,
            endpoint_id=self._endpoint.id,
        )


class GroupEntity(BaseEntity):
    """A base class for group entities."""

    def __init__(
        self,
        group: Group,
        update_group_from_member_delay: float = DEFAULT_UPDATE_GROUP_FROM_CHILD_DELAY,
    ) -> None:
        """Initialize a group."""
        super().__init__(unique_id=f"{self.PLATFORM}_zha_group_0x{group.group_id:04x}")
        self._attr_fallback_name: str = group.name
        self._group: Group = group
        self._change_listener_debouncer = Debouncer(
            group.gateway,
            _LOGGER,
            cooldown=update_group_from_member_delay,
            immediate=False,
            function=self.update,
        )

    @cached_property
    def identifiers(self) -> GroupEntityIdentifiers:
        """Return a dict with the information necessary to identify this entity."""
        return GroupEntityIdentifiers(
            unique_id=self.unique_id,
            platform=self.PLATFORM,
            group_id=self.group_id,
        )

    @property
    def state(self) -> BaseEntityState:
        """Return the state of this entity."""
        return dataclasses.replace(
            super().state,
            available=self.available,
            group_id=self.group_id,
        )

    @property
    def available(self) -> bool:
        """Return true if all member entities are available."""
        return any(
            platform_entity.available
            for platform_entity in self._group.get_platform_entities(self.PLATFORM)
        )

    @property
    def group_id(self) -> int:
        """Return the group id."""
        return self._group.group_id

    @property
    def group(self) -> Group:
        """Return the group."""
        return self._group

    def debounced_update(self, _: Any | None = None) -> None:
        """Debounce updating group entity from member entity updates."""
        # Delay to ensure that we get updates from all members before updating the group entity
        assert self._change_listener_debouncer
        self.group.gateway.create_task(self._change_listener_debouncer.async_call())

    def on_add(self) -> None:
        """Run when entity is added."""
        super().on_add()
        self._group.register_group_entity(self)

    async def on_remove(self) -> None:
        """Cancel tasks this entity owns."""
        await super().on_remove()
        self._group.unregister_group_entity(self)

        if self._change_listener_debouncer:
            self._change_listener_debouncer.async_cancel()

    @abstractmethod
    def update(self, _: Any | None = None) -> None:
        """Update the state of this group entity."""

    async def async_update(self, _: Any | None = None) -> None:
        """Update the state of this group entity."""
        self.update()

    def on_members_changed(self) -> None:
        """Recompute the state after members were added to or removed from the group.

        Existing group entities are kept rather than replaced by the ones that
        rediscovery creates, so their state has to be recomputed from the new set
        of members.
        """
        self.update()
