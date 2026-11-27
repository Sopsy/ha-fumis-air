"""Opt-in maintenance actions for supported controllers."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity

from .identity import CatalogCoordinatorEntity, catalog_platform
from .parameters import validated_raw_value


class FumisAirButton(CatalogCoordinatorEntity, ButtonEntity):
    """A maintenance action that requires standby and a cool fireplace."""

    @property
    def available(self) -> bool:
        standby = self.owner.profile.protocol["maintenance"]["standby_status"]
        status = self.owner.catalog["status"].register
        return (
            super().available
            and self.coordinator.data.get(status) == standby
            and validated_raw_value(self.metadata, self.register_value) is not None
        )

    async def async_press(self) -> None:
        await self.owner._async_set_control(self.metadata)


async_setup_entry = catalog_platform("button", FumisAirButton)