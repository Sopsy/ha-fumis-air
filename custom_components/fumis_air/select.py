"""Controller setting and actuator test selects."""

from typing import cast

from homeassistant.components.select import SelectEntity
from homeassistant.const import Platform
from homeassistant.helpers import entity_registry as er

from . import FumisAirConfigEntry
from .const import DOMAIN
from .entity import CatalogCoordinatorEntity, catalog_platform_setup
from .parameters import ControllerEntityMetadata

# Writes serialize on RegisterConnection._lock; actuator_test must let Off interrupt.
PARALLEL_UPDATES = 0


class FumisAirSelect(CatalogCoordinatorEntity, SelectEntity):
    """Select a supported controller option."""

    def __init__(
        self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata
    ) -> None:
        """Initialize supported options before the entity registry reads capabilities."""
        super().__init__(entry, metadata)
        value_map = metadata.value_map
        assert value_map is not None
        self._has_options = not metadata.poll_dependencies
        registry = er.async_get(self.coordinator.hass)
        if (
            metadata.poll_dependencies
            and (
                entity_id := registry.async_get_entity_id(
                    Platform.SELECT, DOMAIN, self._unique_id
                )
            )
            and (reg_entry := registry.async_get(entity_id)) is not None
            and reg_entry.capabilities
            and (stored := reg_entry.capabilities.get("options"))
        ):
            self._attr_options = list(stored)
        else:
            self._attr_options = [value_map[code] for code in sorted(value_map)]

    @property
    def available(self) -> bool:
        """Return whether the controller currently supports this selection."""
        if self.metadata.action == "actuator_test":
            return (
                bool(self.coordinator.active_actuator_channel)
                or self.coordinator.is_standby()
            )
        # An unrecognized value shows as unknown but can still be replaced.
        return (
            super().available and self.register_value is not None and self._has_options
        )

    def _current_state_inputs(self) -> tuple[object, ...]:
        """Track only the active channel and standby for the actuator test."""
        if self.metadata.action == "actuator_test":
            return (
                self.coordinator.active_actuator_channel,
                self.coordinator.is_standby(),
            )
        return super()._current_state_inputs()

    def _update_from_data(self) -> None:
        """Derive the supported options and the current option key."""
        value_map = self.metadata.value_map
        assert value_map is not None
        if self.metadata.action == "actuator_test":
            self._attr_current_option = value_map.get(
                self.coordinator.active_actuator_channel
            )
            return
        if self.metadata.poll_dependencies:
            codes = self.coordinator.supported_select_options(
                self.metadata, self.coordinator.data
            )
            self._has_options = bool(codes)
            # Keep last-known options while unavailable to avoid registry churn.
            if codes and self.register_value is not None:
                self._attr_options = [value_map[code] for code in codes]
        self._attr_current_option = cast(str | None, self.decoded_value)

    async def async_select_option(self, option: str) -> None:
        """Set the selected controller value through the shared write path."""
        await self.coordinator.async_set_control(self.metadata, option)


async_setup_entry = catalog_platform_setup(Platform.SELECT, FumisAirSelect)
