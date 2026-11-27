"""Shared setup and metadata for Fumis AIR entities."""

from collections.abc import Callable, Coroutine, Iterator
from typing import TYPE_CHECKING

from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
)
from .coordinator import FumisAirCoordinator, RegisterSubscription
from .identity import entity_unique_id
from .parameters import (
    ControllerEntityMetadata,
    decode_catalog_value,
    validated_raw_value,
)

if TYPE_CHECKING:
    from . import FumisAirConfigEntry


class FumisAirCoordinatorEntity(CoordinatorEntity[FumisAirCoordinator]):
    """Shared identity, rename opt-in, and tier-aware update handling."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: FumisAirConfigEntry,
        entity_key: str,
        subscription: RegisterSubscription,
    ) -> None:
        """Bind shared entity identity and register subscription."""
        coordinator = entry.runtime_data
        super().__init__(coordinator, context=subscription)
        self._entity_key = entity_key
        self._update_frequency = subscription.frequency
        self._unique_id = entity_unique_id(entry, entity_key)
        self._attr_translation_key = entity_key
        self._attr_unique_id = self._unique_id
        self._attr_device_info = coordinator.device_info

    @property
    def suggested_object_id(self) -> str:
        """Use the stable catalog key rather than translated display text."""
        return self._entity_key

    def _extra_subscriptions(self) -> tuple[RegisterSubscription, ...]:
        """Return any additional register subscriptions beyond the primary tier."""
        return ()

    async def async_added_to_hass(self) -> None:
        """Register any extra tier subscriptions alongside the primary one."""
        await super().async_added_to_hass()
        for subscription in self._extra_subscriptions():
            self.async_on_remove(
                self.coordinator.async_add_listener(
                    self._handle_coordinator_update, context=subscription
                )
            )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity_id changes alongside async_added_to_hass."""
        super().async_entity_id_changed(old_entity_id)

    async def async_update(self) -> None:
        """Mark this entity's polling tiers due before requesting a refresh."""
        if not self.enabled:
            return
        self.coordinator.async_mark_tier_due(self._update_frequency)
        for subscription in self._extra_subscriptions():
            self.coordinator.async_mark_tier_due(subscription.frequency)
        await self.coordinator.async_request_refresh()


class CatalogCoordinatorEntity(FumisAirCoordinatorEntity):
    """Apply shared identity and catalog metadata to a register entity."""

    _state_inputs: tuple[object, ...] | None = None

    def __init__(
        self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata
    ) -> None:
        """Subscribe to the registers that provide the entity's state."""
        self.metadata = metadata
        self._registers = (
            metadata.register,
            *(attribute.register for attribute in metadata.attributes),
            *metadata.poll_dependencies,
        )
        self._single_register = (
            self._registers[0] if len(self._registers) == 1 else None
        )
        super().__init__(
            entry,
            metadata.entity_key,
            RegisterSubscription(metadata.update_frequency, self._registers),
        )
        self._attr_entity_category = (
            EntityCategory(metadata.entity_category)
            if metadata.entity_category
            else None
        )
        self._attr_entity_registry_enabled_default = (
            metadata.entity_registry_enabled_default
        )

    async def async_added_to_hass(self) -> None:
        """Derive the initial state before Home Assistant first writes it."""
        await super().async_added_to_hass()
        self._state_inputs = self._current_state_inputs()
        self._update_from_data()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity_id changes for subclasses of async_added_to_hass."""
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Derive and write the state only when one of its inputs has changed."""
        inputs = self._current_state_inputs()
        if inputs == self._state_inputs:
            return
        self._state_inputs = inputs
        self._update_from_data()
        super()._handle_coordinator_update()

    def _current_state_inputs(self) -> tuple[object, ...]:
        """Return the live values that the state and availability derive from."""
        data = self.coordinator.data
        if (register := self._single_register) is not None:
            return (self.coordinator.last_update_success, data.get(register))
        return (
            self.coordinator.last_update_success,
            *(data.get(register) for register in self._registers),
        )

    def _update_from_data(self) -> None:
        """Cache the state values derived from the latest poll data."""

    @property
    def register_value(self) -> int | None:
        """Return this entity's latest register value."""
        return self.coordinator.data.get(self.metadata.register)

    @property
    def validated_value(self) -> int | None:
        """Return the unscaled value after the catalog's mask, sign and range checks."""
        return validated_raw_value(self.metadata, self.register_value)

    @property
    def decoded_value(self) -> int | float | str | None:
        """Return the mapped or scaled catalog reading."""
        return decode_catalog_value(self.metadata, self.register_value)


def visible_catalog_entities(
    entry: FumisAirConfigEntry,
) -> Iterator[ControllerEntityMetadata]:
    """Yield the catalog entities visible under the entry's current options."""
    show_installer = entry.options.get(CONF_ADVANCED_CONTROLLER_ACCESS) in {
        ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    }
    for item in entry.runtime_data.catalog.values():
        if not item.installer_only or show_installer:
            yield item


def catalog_entities[EntityT: CatalogCoordinatorEntity](
    entry: FumisAirConfigEntry,
    platform: Platform,
    entity_type: type[EntityT],
) -> Iterator[EntityT]:
    """Create the visible profile entities for one platform."""
    for item in visible_catalog_entities(entry):
        if item.platform == platform:
            yield entity_type(entry, item)


def catalog_platform_setup(
    platform: Platform, entity_type: type[CatalogCoordinatorEntity]
) -> Callable[
    [HomeAssistant, FumisAirConfigEntry, AddConfigEntryEntitiesCallback],
    Coroutine[None, None, None],
]:
    """Build the setup entrypoint for platforms that add only catalog entities."""

    async def async_setup_entry(
        hass: HomeAssistant,
        entry: FumisAirConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        async_add_entities(catalog_entities(entry, platform, entity_type))

    return async_setup_entry
