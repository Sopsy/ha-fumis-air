"""Controller setting and actuator test selects."""

from __future__ import annotations

from typing import cast

from homeassistant.components.select import SelectEntity

from .identity import CatalogCoordinatorEntity, catalog_platform
from .parameters import decode_catalog_value


class FumisAirSelect(CatalogCoordinatorEntity, SelectEntity):
    """Select a supported controller option."""

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if not self.metadata.poll_dependencies:
            return self.current_option is not None
        if self.metadata.entity_key == "fuel_type":
            return bool(self.options)
        return self.current_option in self.options

    @property
    def options(self) -> list[str]:
        """Return configured options supported by the controller right now."""
        codes = self.owner.supported_select_options(self.metadata, self.coordinator.data)
        return [self.metadata.value_map[code] for code in codes]

    @property
    def current_option(self) -> str | None:
        """Display the mapped option for the current controller value."""
        return cast(str | None, decode_catalog_value(self.metadata, self.register_value))

    async def async_select_option(self, option: str) -> None:
        """Set the selected controller value through the shared write path."""
        await self.owner._async_set_control(self.metadata, option)


async_setup_entry = catalog_platform("select", FumisAirSelect)