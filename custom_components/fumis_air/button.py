"""Opt-in maintenance actions for supported controllers."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform

from .coordinator import RegisterSubscription
from .entity import CatalogCoordinatorEntity, catalog_platform_setup

PARALLEL_UPDATES = 1


class FumisAirButton(CatalogCoordinatorEntity, ButtonEntity):
    """A maintenance action that requires standby and a cool fireplace."""

    def _extra_subscriptions(self) -> tuple[RegisterSubscription, ...]:
        """Track fast status updates when this button also polls a slow register."""
        status = self.coordinator.catalog["status"]
        if status.update_frequency != self.metadata.update_frequency:
            return (RegisterSubscription(status.update_frequency, (status.register,)),)
        return ()

    def _current_state_inputs(self) -> tuple[object, ...]:
        """Track only availability, avoiding redundant state writes."""
        return (self.available,)

    @property
    def available(self) -> bool:
        """Expose the action when the controller is in standby and reports its value."""
        return self.coordinator.is_standby() and (
            not self.metadata.has_limits or self.validated_value is not None
        )

    async def async_press(self) -> None:
        """Run the maintenance action through the shared write path."""
        await self.coordinator.async_set_control(self.metadata)


async_setup_entry = catalog_platform_setup(Platform.BUTTON, FumisAirButton)
