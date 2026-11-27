"""Shared setup and metadata for Fumis AIR entities."""

from collections.abc import Callable, Coroutine, Iterator

from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import FumisAirConfigEntry
from .const import (
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
)
from .coordinator import PollGroup
from .identity import entity_unique_id
from .parameters import (
    ControllerEntityMetadata,
    decode_catalog_value,
    validated_raw_value,
)


class CatalogCoordinatorEntity(CoordinatorEntity[PollGroup]):
    """Apply shared identity and catalog metadata to a register entity."""

    _attr_has_entity_name = True
    _state_inputs: tuple[object, ...] | None = None

    def __init__(
        self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata
    ) -> None:
        """Subscribe to the registers that provide the entity's state."""
        self.owner = entry.runtime_data
        self.metadata = metadata
        registers = (
            metadata.register,
            *(attribute.register for attribute in metadata.attributes),
            *metadata.poll_dependencies,
        )
        super().__init__(
            self.owner.coordinators[metadata.update_frequency], context=registers
        )
        self._attr_translation_key = metadata.entity_key
        self._attr_entity_category = (
            EntityCategory(metadata.entity_category)
            if metadata.entity_category
            else None
        )
        self._attr_unique_id = entity_unique_id(entry, metadata.entity_key)
        self._attr_device_info = self.owner.device_info
        self._attr_native_unit_of_measurement = metadata.native_unit_of_measurement
        self._attr_entity_registry_enabled_default = (
            metadata.entity_registry_enabled_default
        )
        # The entity registry reads capabilities such as options before adding it,
        # so overrides must not use attributes that a subclass sets after this.
        self._update_from_data()

    @property
    def suggested_object_id(self) -> str:
        """Use the catalog key rather than the display text in the entity ID."""
        return self.metadata.entity_key

    async def async_added_to_hass(self) -> None:
        """Derive the initial state before Home Assistant first writes it."""
        await super().async_added_to_hass()
        self._state_inputs = self._current_state_inputs()
        self._update_from_data()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Derive and write the state only when one of its inputs has changed."""
        # A group notifies every entity when any of its registers changes.
        inputs = self._current_state_inputs()
        if inputs == self._state_inputs:
            return
        self._state_inputs = inputs
        self._update_from_data()
        super()._handle_coordinator_update()

    def _current_state_inputs(self) -> tuple[object, ...]:
        """Return the live values that the state and availability derive from."""
        data = self.coordinator.data
        return (
            self.coordinator.last_update_success,
            *(data.get(register) for register in self.coordinator_context),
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


def catalog_entities[EntityT: CatalogCoordinatorEntity](
    entry: FumisAirConfigEntry,
    platform: Platform,
    entity_type: type[EntityT],
) -> Iterator[EntityT]:
    """Create the visible profile entities for one platform."""
    show_installer = entry.options.get(CONF_ADVANCED_CONTROLLER_ACCESS) in {
        ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    }
    for item in entry.runtime_data.catalog.values():
        if item.platform == platform and (not item.installer_only or show_installer):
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
