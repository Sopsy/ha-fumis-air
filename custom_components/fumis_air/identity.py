"""Shared Home Assistant device and entity metadata helpers."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, cast

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import Undefined
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .const import (
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    DOMAIN,
)
from .parameters import ControllerEntityMetadata

if TYPE_CHECKING:
    from . import FumisAirConfigEntry


def device_info(entry: FumisAirConfigEntry, firmware_version: str | None) -> DeviceInfo:
    """Build the device metadata shared by all entities for this entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.unique_id)},
        name=entry.title,
        manufacturer="ATech elektronika d.o.o.",
        model=entry.data["model"],
        sw_version=firmware_version if firmware_version is not None else Undefined,
    )


def entity_unique_id(entry: FumisAirConfigEntry, entity_key: str) -> str:
    """Build a stable entity ID from the entry's Bluetooth address."""
    return f"{DOMAIN}_{cast(str, entry.unique_id).lower()}_{entity_key}"


class CatalogCoordinatorEntity(
    CoordinatorEntity[DataUpdateCoordinator[dict[int, int]]]
):
    """Apply shared identity and catalog metadata to a register entity."""

    _attr_has_entity_name = True

    def __init__(self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata) -> None:
        owner = entry.runtime_data
        coordinator = owner.coordinators[metadata.update_frequency]
        registers = (
            metadata.register,
            *(attribute.register for attribute in metadata.attributes),
            *metadata.poll_dependencies,
        )
        super().__init__(coordinator, context=registers)
        self.owner = owner
        self.metadata = metadata
        self._attr_name = metadata.name
        self._attr_icon = metadata.icon
        self._attr_entity_category = (
            EntityCategory(metadata.entity_category) if metadata.entity_category else None
        )
        self._attr_unique_id = entity_unique_id(entry, metadata.entity_key)
        self._attr_device_info = owner.device_info
        self._attr_entity_registry_enabled_default = metadata.entity_registry_enabled_default

    @property
    def suggested_object_id(self) -> str:
        """Use the catalog key rather than the display text in the entity ID."""
        return self.metadata.entity_key

    @property
    def register_value(self) -> int | None:
        """Return this entity's latest register value."""
        return self.coordinator.data.get(self.metadata.register)


def catalog_entities[EntityT: CatalogCoordinatorEntity](
    entry: FumisAirConfigEntry,
    platform: str,
    entity_type: type[EntityT],
) -> Iterator[EntityT]:
    """Create the visible profile entities for one platform."""
    is_visible = entry.options.get(CONF_ADVANCED_CONTROLLER_ACCESS) in {
        ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    }
    for item in entry.runtime_data.catalog.values():
        if item.platform == platform and (not item.installer_only or is_visible):
            yield entity_type(entry, item)


def catalog_platform(platform: str, entity_type: type[CatalogCoordinatorEntity]):
    """Build a Home Assistant setup hook for a catalog-only platform."""

    async def async_setup_entry(
        hass: HomeAssistant,
        entry: FumisAirConfigEntry,
        async_add_entities: AddEntitiesCallback,
    ) -> None:
        async_add_entities(catalog_entities(entry, platform, entity_type))

    return async_setup_entry