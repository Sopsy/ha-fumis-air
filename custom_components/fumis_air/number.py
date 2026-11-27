"""Temperature and appliance setting controls for supported controllers."""

from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfTemperature

from . import FumisAirConfigEntry
from .identity import CatalogCoordinatorEntity, catalog_platform
from .parameters import ControllerEntityMetadata, validated_raw_value
from .protocol import fan_position_percent, fan_setting


class FumisAirNumber(CatalogCoordinatorEntity, NumberEntity):
    """A numeric controller setting with live or configured bounds."""

    _attr_mode = NumberMode.BOX

    def __init__(self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata) -> None:
        super().__init__(entry, metadata)
        self._attr_native_step = metadata.scale
        self._attr_native_unit_of_measurement = metadata.native_unit_of_measurement
        if metadata.zero_means is not None:
            self._attr_extra_state_attributes = {"zero_means": metadata.zero_means}
        self._attr_device_class = (
            NumberDeviceClass.TEMPERATURE
            if metadata.native_unit_of_measurement == UnitOfTemperature.CELSIUS
            else None
        )

    def _room_limits(self) -> tuple[int, int] | None:
        if self.metadata.behavior == "room_temperature":
            return self.owner.room_temperature_range(self.metadata, self.coordinator.data)
        return None

    @property
    def native_min_value(self) -> float | int:
        limits = self._room_limits() or self.metadata.raw_limits
        return limits[0] * self.metadata.scale

    @property
    def native_max_value(self) -> float | int:
        limits = self._room_limits() or self.metadata.raw_limits
        return limits[1] * self.metadata.scale

    @property
    def native_value(self) -> float | None:
        """Return the controller value only when it is within its entity limits."""
        item = self.metadata
        value = self.register_value
        if item.behavior != "air_control":
            if (raw := validated_raw_value(item, value)) is None:
                return None
            if item.behavior == "room_temperature":
                limits = self._room_limits()
                if limits is None or not limits[0] <= raw <= limits[1]:
                    return None
            return float(raw * item.scale)

        air_control = self.owner.profile.protocol["air_control"]
        setting = fan_setting(value, air_control)
        if setting is None:
            return None
        automatic, position = setting
        if automatic and (position == 0 or not air_control["preserve_position_when_automatic"]):
            return float(item.raw_limits[0])
        return float(fan_position_percent(position, air_control))

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    async def async_set_native_value(self, value: float) -> None:
        """Write the setting and request a controller refresh."""
        await self.owner._async_set_control(self.metadata, value)


async_setup_entry = catalog_platform("number", FumisAirNumber)
