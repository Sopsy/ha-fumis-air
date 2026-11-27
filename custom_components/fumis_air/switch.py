"""Controller setting switches for supported fireplace controllers."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity

from .identity import CatalogCoordinatorEntity, catalog_platform
from .protocol import fan_setting


class FumisAirSwitch(CatalogCoordinatorEntity, SwitchEntity):
    """Expose Senso or air-intake mode controls."""

    @property
    def available(self) -> bool:
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        value = self.register_value
        if self.metadata.behavior == "air_control":
            setting = fan_setting(value, self.owner.profile.protocol["air_control"])
            return setting[0] if setting is not None else None
        return None if value is None else bool(value & self.metadata.on_mask)

    async def async_turn_on(self, **kwargs) -> None:
        """Enable the selected mode or user room-temperature control."""
        await self.owner._async_set_control(self.metadata, True)

    async def async_turn_off(self, **kwargs) -> None:
        """Disable the selected mode or user room-temperature control."""
        await self.owner._async_set_control(self.metadata, False)


async_setup_entry = catalog_platform("switch", FumisAirSwitch)