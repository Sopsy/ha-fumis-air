"""Controller overview and selected reading sensors."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components.integration.sensor import IntegrationSensor
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import (
    AddEntitiesCallback,
    async_get_current_platform,
)

from . import FumisAirConfigEntry
from .identity import CatalogCoordinatorEntity, catalog_entities, entity_unique_id
from .parameters import (
    ControllerEntityMetadata,
    decode_catalog_attributes,
    decode_catalog_value,
    validated_raw_value,
)
from .protocol import fan_position_percent


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create all sensor entities in the selected controller profile."""
    sensors = list(catalog_entities(entry, "sensor", FumisAirSensor))
    await async_get_current_platform().async_add_entities(sensors)
    _async_add_total_heat_delivered(sensors, async_add_entities)


def _async_add_total_heat_delivered(
    sensors: list[FumisAirSensor],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the cumulative energy sensor after its source is registered."""
    source = next(
        (sensor for sensor in sensors if sensor.metadata.entity_key == "heat_output"),
        None,
    )
    if source is None or source.entity_id is None:
        return

    async_add_entities(
        [
            TotalHeatDeliveredSensor(
                integration_method="trapezoidal",
                name="Total heat delivered",
                round_digits=3,
                source_entity=source.entity_id,
                unique_id=entity_unique_id(source.owner.config_entry, "total_heat_delivered"),
                device_class=SensorDeviceClass.ENERGY,
                unit_prefix="k",
                unit_time=UnitOfTime.HOURS,
                max_sub_interval=timedelta(minutes=5),
                device=source.device_entry,
            )
        ]
    )


class FumisAirSensor(CatalogCoordinatorEntity, SensorEntity):
    """A register-backed controller sensor."""

    def __init__(self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata) -> None:
        super().__init__(entry, metadata)
        if metadata.device_class:
            self._attr_device_class = SensorDeviceClass(metadata.device_class)
        if metadata.state_class:
            self._attr_state_class = SensorStateClass(metadata.state_class)
        self._attr_native_unit_of_measurement = metadata.native_unit_of_measurement
        self._attr_suggested_display_precision = metadata.suggested_display_precision

    @property
    def extra_state_attributes(self) -> dict[str, int | float] | None:
        """Return additional readings from the same burn slot, if reported."""
        return decode_catalog_attributes(self.metadata, self.coordinator.data)

    @property
    def native_value(self) -> int | float | str | None:
        """Return the raw or scaled controller value."""
        item = self.metadata
        value = self.register_value
        if item.entity_key == "regulator_position":
            return fan_position_percent(
                validated_raw_value(item, value),
                self.owner.profile.protocol["air_control"],
            )
        return decode_catalog_value(item, value)

    @property
    def available(self) -> bool:
        """Hide missing or rejected controller readings."""
        return super().available and self.native_value is not None


class TotalHeatDeliveredSensor(IntegrationSensor):
    """Integrate Senso heat output into cumulative delivered energy."""

    @property
    def icon(self) -> str:
        """Return the heat-energy icon instead of the Integral default."""
        return "mdi:fire"
