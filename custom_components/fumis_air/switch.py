"""Controller setting switches for supported fireplace controllers."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import Platform

from .entity import CatalogCoordinatorEntity, catalog_platform_setup
from .protocol import fan_setting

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
            setting = fan_setting(value, self.owner.profile.protocol["air_control"])
            self._attr_is_on = setting[0] if setting is not None else None
            return
        mask = self.metadata.on_mask
        assert mask is not None
        self._attr_is_on = None if value is None else bool(value & mask)

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable the selected mode or user room-temperature control."""
        await self.owner.async_set_control(self.metadata, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable the selected mode or user room-temperature control."""
        await self.owner.async_set_control(self.metadata, False)


async_setup_entry = catalog_platform_setup(Platform.SWITCH, FumisAirSwitch)
