"""Opt-in maintenance actions for supported controllers."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform

from .entity import CatalogCoordinatorEntity, catalog_platform_setup

PARALLEL_UPDATES = 1


class FumisAirButton(CatalogCoordinatorEntity, ButtonEntity):
    """A maintenance action that requires standby and a cool fireplace."""

    @property
    def available(self) -> bool:
        """Expose the action when the controller is in standby and reports its value."""
        standby = self.owner.profile.protocol["maintenance"]["standby_status"]
        status = self.owner.catalog["status"].register
        return (
            super().available
            and self.coordinator.data.get(status) == standby
            and self.validated_value is not None
        )

    async def async_press(self) -> None:
        """Run the maintenance action through the shared write path."""
        await self.owner.async_set_control(self.metadata)


async_setup_entry = catalog_platform_setup(Platform.BUTTON, FumisAirButton)
