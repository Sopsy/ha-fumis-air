"""Temperature and appliance setting controls for supported controllers."""

import math

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import (
    Platform,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.helpers import entity_registry as er

from . import FumisAirConfigEntry
from .const import DOMAIN
from .entity import CatalogCoordinatorEntity, catalog_platform_setup
from .parameters import ControllerEntityMetadata, scale_value, validated_raw_value
from .protocol import fan_position_percent, fan_setting

PARALLEL_UPDATES = 1

_DEVICE_CLASS_BY_UNIT: dict[str, NumberDeviceClass] = {
    UnitOfPower.KILO_WATT: NumberDeviceClass.POWER,
    UnitOfPressure.PA: NumberDeviceClass.PRESSURE,
    UnitOfTemperature.CELSIUS: NumberDeviceClass.TEMPERATURE,
    UnitOfTime.SECONDS: NumberDeviceClass.DURATION,
    UnitOfTime.MINUTES: NumberDeviceClass.DURATION,
    UnitOfTime.HOURS: NumberDeviceClass.DURATION,
}


class FumisAirNumber(CatalogCoordinatorEntity, NumberEntity):
    """A numeric controller setting with live or configured bounds."""

    _attr_mode = NumberMode.BOX
    _writable = False

    def __init__(
        self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata
    ) -> None:
        """Initialize the setting's step size, units, and display metadata."""
        super().__init__(entry, metadata)
        self._attr_native_unit_of_measurement = metadata.native_unit_of_measurement
        self._attr_native_step = metadata.scale
        self._attr_native_min_value, self._attr_native_max_value = (
            scale_value(limit, metadata.scale) for limit in metadata.raw_limits
        )
        if metadata.behavior == "room_temperature":
            self._seed_stored_limits()
        if metadata.zero_means is not None:
            self._attr_extra_state_attributes = {"zero_means": metadata.zero_means}
        self._attr_device_class = (
            NumberDeviceClass(metadata.device_class)
            if metadata.device_class
            else _DEVICE_CLASS_BY_UNIT.get(metadata.native_unit_of_measurement or "")
        )

    def _seed_stored_limits(self) -> None:
        """Keep previous native bounds across reloads when units match."""
        registry = er.async_get(self.coordinator.hass)
        if (
            (
                entity_id := registry.async_get_entity_id(
                    Platform.NUMBER, DOMAIN, self._unique_id
                )
            )
            and (reg_entry := registry.async_get(entity_id)) is not None
            and reg_entry.unit_of_measurement == self._attr_native_unit_of_measurement
            and reg_entry.capabilities
            and isinstance(
                stored_min := reg_entry.capabilities.get("min"), (int, float)
            )
            and isinstance(
                stored_max := reg_entry.capabilities.get("max"), (int, float)
            )
            and stored_min < stored_max
        ):
            self._attr_native_min_value = stored_min
            self._attr_native_max_value = stored_max

    def _update_from_data(self) -> None:
        """Derive the bounds, value, and whether a new value can be written."""
        metadata = self.metadata
        raw_word = self.register_value
        self._writable = raw_word is not None
        if metadata.behavior == "air_control":
            self._attr_native_value = self._air_control_value(raw_word)
            return
        raw = validated_raw_value(metadata, raw_word)
        if metadata.behavior == "room_temperature":
            live_limits = self.coordinator.room_temperature_range(
                metadata, self.coordinator.data
            )
            # Writes require the controller's live temperature limits; keep the
            # last-known bounds while unavailable to avoid registry churn.
            self._writable = self._writable and live_limits is not None
            if live_limits is not None:
                self._attr_native_min_value, self._attr_native_max_value = (
                    scale_value(limit, metadata.scale) for limit in live_limits
                )
                if raw is not None and not live_limits[0] <= raw <= live_limits[1]:
                    raw = None
        # A value outside the limits shows as unknown but can still be corrected.
        self._attr_native_value = (
            None if raw is None else float(scale_value(raw, metadata.scale))
        )

    def _air_control_value(self, raw_word: int | None) -> float | None:
        air_control = self.coordinator.profile.protocol["air_control"]
        setting = fan_setting(raw_word, air_control)
        if setting is None:
            return None
        automatic, position = setting
        if automatic and (
            position == 0 or not air_control["preserve_position_when_automatic"]
        ):
            return float(self.metadata.raw_limits[0])
        percent = fan_position_percent(position, air_control)
        return None if percent is None else float(percent)

    @property
    def available(self) -> bool:
        """Return whether the controller reported enough to accept a new value."""
        return super().available and self._writable

    async def async_set_native_value(self, value: float) -> None:
        """Write the setting and request a controller refresh."""
        if (
            self.unit_of_measurement != self.native_unit_of_measurement
            and math.isfinite(steps := value / self.metadata.scale)
        ):
            value = float(scale_value(round(steps), self.metadata.scale))
        await self.coordinator.async_set_control(self.metadata, value)


async_setup_entry = catalog_platform_setup(Platform.NUMBER, FumisAirNumber)
