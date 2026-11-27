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

    def _room_limits(self) -> tuple[int, int] | None:
        if self.metadata.behavior == "room_temperature":
            return self.owner.room_temperature_range(
                self.metadata, self.coordinator.data
            )
        return None

    def _scaled_bound(self, index: int) -> float | int:
        limits = self._room_limits() or self.metadata.raw_limits
        return scale_value(limits[index], self.metadata.scale)

    @property
    def native_min_value(self) -> float | int:
        """Return the scaled lower bound."""
        return self._scaled_bound(0)

    @property
    def native_max_value(self) -> float | int:
        """Return the scaled upper bound."""
        return self._scaled_bound(1)

    @property
    def native_value(self) -> float | None:
        """Return the controller value only when it is within its entity limits."""
        if self.metadata.behavior == "air_control":
            return self._air_control_value()
        if (raw := self.validated_value) is None:
            return None
        if self.metadata.behavior == "room_temperature":
            limits = self._room_limits()
            if limits is None or not limits[0] <= raw <= limits[1]:
                return None
        return float(scale_value(raw, self.metadata.scale))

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
        """Return whether a valid value is available for this setting."""
        return super().available and self.native_value is not None

    async def async_set_native_value(self, value: float) -> None:
        """Write the setting and request a controller refresh."""
        await self.owner.async_set_control(self.metadata, value)


async_setup_entry = catalog_platform_setup(Platform.NUMBER, FumisAirNumber)
