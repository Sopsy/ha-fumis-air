"""Controller setting and actuator test selects."""

from typing import cast

from homeassistant.components.select import SelectEntity
from homeassistant.const import Platform

from .entity import CatalogCoordinatorEntity, catalog_platform_setup

PARALLEL_UPDATES = 1


class FumisAirSelect(CatalogCoordinatorEntity, SelectEntity):
    """Select a supported controller option."""

    @property
    def available(self) -> bool:
        """Return whether the controller currently supports this selection."""
        if self.metadata.action == "actuator_test":
            return bool(self.owner.active_actuator_channel) or self.owner.is_standby()
        if not super().available:
            return False
        if self.metadata.poll_dependencies:
            return self.register_value is not None and bool(self.options)
        return self.current_option is not None

    @property
    def options(self) -> list[str]:
        """Return configured options supported by the controller right now."""
        value_map = self.metadata.value_map
        assert value_map is not None
        codes = self.owner.supported_select_options(
            self.metadata, self.coordinator.data
        )
        return [value_map[code] for code in codes]

    @property
    def current_option(self) -> str | None:
        """Return the stable option key for the current controller value."""
        if self.metadata.action == "actuator_test":
            return (self.metadata.value_map or {}).get(
                self.owner.active_actuator_channel
            )
        return cast(str | None, self.decoded_value)

    async def async_select_option(self, option: str) -> None:
        """Set the selected controller value through the shared write path."""
        await self.owner.async_set_control(self.metadata, option)


async_setup_entry = catalog_platform_setup(Platform.SELECT, FumisAirSelect)
