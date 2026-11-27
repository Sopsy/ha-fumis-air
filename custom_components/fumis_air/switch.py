"""Controller setting switches for supported fireplace controllers."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import Platform

from .entity import CatalogCoordinatorEntity, catalog_platform_setup

PARALLEL_UPDATES = 1


class FumisAirSwitch(CatalogCoordinatorEntity, SwitchEntity):
    """Expose Senso or air-intake mode controls."""

    @property
    def available(self) -> bool:
        """Return whether a valid switch state was received."""
        return super().available and self.is_on is not None

    def _update_from_data(self) -> None:
        """Decode the switch state reported by the controller."""
        value = self.register_value
        if self.metadata.behavior == "air_control":
            mask = self.coordinator.profile.protocol["air_control"]["automatic_mask"]
        else:
            assert self.metadata.on_mask is not None
            mask = self.metadata.on_mask
        self._attr_is_on = None if value is None else bool(value & mask)

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable the selected mode or user room-temperature control."""
        await self.coordinator.async_set_control(self.metadata, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable the selected mode or user room-temperature control."""
        await self.coordinator.async_set_control(self.metadata, False)


async_setup_entry = catalog_platform_setup(Platform.SWITCH, FumisAirSwitch)
