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
        # An unrecognized value shows as unknown but can still be replaced.
        return (
            super().available and self.register_value is not None and bool(self.options)
        )

    def _current_state_inputs(self) -> tuple[object, ...]:
        """Also track the running test and standby for the actuator test."""
        inputs = super()._current_state_inputs()
        if self.metadata.action == "actuator_test":
            return (
                *inputs,
                self.owner.active_actuator_channel,
                self.owner.is_standby(),
            )
        return inputs

    def _update_from_data(self) -> None:
        """Derive the supported options and the current option key."""
        value_map = self.metadata.value_map
        assert value_map is not None
        codes = self.owner.supported_select_options(
            self.metadata, self.coordinator.data
        )
        self._attr_options = [value_map[code] for code in codes]
        if self.metadata.action == "actuator_test":
            self._attr_current_option = value_map.get(
                self.owner.active_actuator_channel
            )
        else:
            self._attr_current_option = cast(str | None, self.decoded_value)

    async def async_select_option(self, option: str) -> None:
        """Set the selected controller value through the shared write path."""
        await self.owner.async_set_control(self.metadata, option)


async_setup_entry = catalog_platform_setup(Platform.SELECT, FumisAirSelect)
