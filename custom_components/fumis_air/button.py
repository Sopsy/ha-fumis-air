"""Opt-in maintenance actions for supported controllers."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform

from .entity import CatalogCoordinatorEntity, catalog_platform_setup

PARALLEL_UPDATES = 1


class FumisAirButton(CatalogCoordinatorEntity, ButtonEntity):
    """A maintenance action that requires standby and a cool fireplace."""

    async def async_added_to_hass(self) -> None:
        """Track the fast status group when this button also polls a slow register."""
        await super().async_added_to_hass()
        status = self.owner.catalog["status"]
        status_group = self.owner.coordinators[status.update_frequency]
        if status_group is not self.coordinator:
            self.async_on_remove(
                status_group.async_add_listener(
                    self._handle_coordinator_update, context=(status.register,)
                )
            )

    def _current_state_inputs(self) -> tuple[object, ...]:
        """Also track standby, which gates every maintenance action."""
        return (*super()._current_state_inputs(), self.owner.is_standby())

    @property
    def available(self) -> bool:
        """Expose the action when the controller is in standby and reports its value."""
        return (
            super().available
            and self.owner.is_standby()
            and (not self.metadata.validate or self.validated_value is not None)
        )

    async def async_press(self) -> None:
        """Run the maintenance action through the shared write path."""
        await self.owner.async_set_control(self.metadata)


async_setup_entry = catalog_platform_setup(Platform.BUTTON, FumisAirButton)
