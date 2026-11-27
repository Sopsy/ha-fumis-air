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

    def _update_from_data(self) -> None:
        """Decode whether any fault bit is set and label each active fault."""
        value = self.register_value
        labels = self.metadata.bitmask_map
        assert labels is not None
        self._attr_is_on = None if value is None else bool(value)
        self._attr_extra_state_attributes = {
            "active_errors": bitmask_labels(labels, value)
        }


async_setup_entry = catalog_platform_setup(Platform.BINARY_SENSOR, FumisAirBinarySensor)
