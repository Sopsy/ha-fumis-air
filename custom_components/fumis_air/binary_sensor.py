"""Fault binary sensors for supported controllers."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import Platform

from .entity import CatalogCoordinatorEntity, catalog_platform_setup
from .parameters import bitmask_labels

PARALLEL_UPDATES = 0


class FumisAirBinarySensor(CatalogCoordinatorEntity, BinarySensorEntity):
    """Expose active faults from a controller error register."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def available(self) -> bool:
        """Return whether a fault word was received."""
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether any fault bit is set."""
        value = self.register_value
        return None if value is None else bool(value)

    @property
    def extra_state_attributes(self) -> dict[str, list[str]]:
        """Expose the active human-readable faults behind each error mask."""
        labels = self.metadata.bitmask_map
        assert labels is not None
        return {"active_errors": bitmask_labels(labels, self.register_value)}


async_setup_entry = catalog_platform_setup(Platform.BINARY_SENSOR, FumisAirBinarySensor)
