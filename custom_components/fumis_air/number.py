"""Temperature and appliance setting controls for supported controllers."""

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import (
    Platform,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)

from . import FumisAirConfigEntry
from .entity import CatalogCoordinatorEntity, catalog_platform_setup
from .parameters import ControllerEntityMetadata, scale_value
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
        self._attr_native_step = metadata.scale
        if metadata.zero_means is not None:
            self._attr_extra_state_attributes = {"zero_means": metadata.zero_means}
        self._attr_device_class = (
            NumberDeviceClass(metadata.device_class)
            if metadata.device_class
            else _DEVICE_CLASS_BY_UNIT.get(metadata.native_unit_of_measurement or "")
        )

    def _update_from_data(self) -> None:
        """Derive the bounds, value, and whether a new value can be written."""
        metadata = self.metadata
        limits = metadata.raw_limits
        if metadata.behavior == "air_control":
            # Changing the position rewrites the live setting, so it must be valid.
            self._attr_native_value = self._air_control_value()
            self._writable = self._attr_native_value is not None
        else:
            raw = self.validated_value
            self._writable = self.register_value is not None
            if metadata.behavior == "room_temperature":
                live_limits = self.owner.room_temperature_range(
                    metadata, self.coordinator.data
                )
                # Writes require the controller's live temperature limits.
                self._writable = self._writable and live_limits is not None
                limits = live_limits or limits
                if raw is not None and not limits[0] <= raw <= limits[1]:
                    raw = None
            # A value outside the limits shows as unknown but can still be corrected.
            self._attr_native_value = (
                None if raw is None else float(scale_value(raw, metadata.scale))
            )
        self._attr_native_min_value, self._attr_native_max_value = (
            scale_value(limit, metadata.scale) for limit in limits
        )

    def _air_control_value(self) -> float | None:
        air_control = self.owner.profile.protocol["air_control"]
        setting = fan_setting(self.register_value, air_control)
        if setting is None:
            return None
        automatic, position = setting
        if automatic and (
            position == 0 or not air_control["preserve_position_when_automatic"]
        ):
            return float(self.metadata.raw_limits[0])
        percent = fan_position_percent(position, air_control)
        assert percent is not None
        return float(percent)

    @property
    def available(self) -> bool:
        """Return whether the controller reported enough to accept a new value."""
        return super().available and self._writable

    async def async_set_native_value(self, value: float) -> None:
        """Write the setting and request a controller refresh."""
        await self.owner.async_set_control(self.metadata, value)


async_setup_entry = catalog_platform_setup(Platform.NUMBER, FumisAirNumber)
