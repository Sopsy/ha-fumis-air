"""Fault binary sensors for supported controllers."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)

from .identity import CatalogCoordinatorEntity, catalog_platform
from .parameters import bitmask_labels


class FumisAirBinarySensor(CatalogCoordinatorEntity, BinarySensorEntity):
    """Expose active faults from a controller error register."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def available(self) -> bool:
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        value = self.register_value
        return None if value is None else bool(value)

    @property
    def extra_state_attributes(self) -> dict[str, list[str]]:
        """Expose the active human-readable faults behind each error mask."""
        return {
            "active_errors": bitmask_labels(self.metadata.bitmask_map, self.register_value)
        }


async_setup_entry = catalog_platform("binary_sensor", FumisAirBinarySensor)