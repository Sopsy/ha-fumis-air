"""Controller overview and selected reading sensors."""

from contextlib import suppress
from datetime import timedelta

from homeassistant.components.integration.sensor import IntegrationSensor
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import Platform, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)

from . import FumisAirConfigEntry
from .entity import CatalogCoordinatorEntity, catalog_entities
from .identity import entity_unique_id
from .parameters import (
    UNRECOGNIZED_STATE,
    ControllerEntityMetadata,
    can_report_unrecognized_state,
    decode_catalog_attributes,
)
from .protocol import fan_position_percent

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create all sensor entities in the selected controller profile."""
    platform = async_get_current_platform()
    sensors = list(catalog_entities(entry, Platform.SENSOR, FumisAirSensor))
    await platform.async_add_entities(sensors)
    for source in sensors:
        # Home Assistant clears hass when it skips a disabled or rejected entity.
        if source.metadata.entity_key == "heat_output" and source.hass is not None:
            await platform.async_add_entities([TotalHeatDeliveredSensor(source)])
            break


class FumisAirSensor(CatalogCoordinatorEntity, SensorEntity):
    """A register-backed controller sensor."""

    def __init__(
        self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata
    ) -> None:
        """Initialize display metadata and options for enum sensors."""
        super().__init__(entry, metadata)
        if metadata.value_map is not None:
            self._attr_device_class = SensorDeviceClass.ENUM
            options = list(dict.fromkeys(metadata.value_map.values()))
            if can_report_unrecognized_state(metadata):
                options.append(UNRECOGNIZED_STATE)
            self._attr_options = options
        elif metadata.device_class:
            self._attr_device_class = SensorDeviceClass(metadata.device_class)
        if metadata.state_class:
            self._attr_state_class = SensorStateClass(metadata.state_class)
        self._attr_suggested_display_precision = metadata.suggested_display_precision

    def _update_from_data(self) -> None:
        """Decode the reading and any additional readings from the same burn slot."""
        if self.metadata.behavior == "air_control":
            self._attr_native_value = fan_position_percent(
                self.validated_value, self.owner.profile.protocol["air_control"]
            )
        else:
            self._attr_native_value = self.decoded_value
        if self.metadata.attributes:
            self._attr_extra_state_attributes = (
                decode_catalog_attributes(self.metadata, self.coordinator.data) or {}
            )

    @property
    def available(self) -> bool:
        """Hide missing or rejected controller readings."""
        return super().available and self.native_value is not None


class TotalHeatDeliveredSensor(IntegrationSensor):
    """Integrate Senso heat output into cumulative delivered energy."""

    _attr_has_entity_name = True
    _attr_translation_key = "total_heat_delivered"

    def __init__(self, source: FumisAirSensor) -> None:
        """Integrate the registered heat-output sensor and use a translated name."""
        super().__init__(
            integration_method="trapezoidal",
            name=None,
            round_digits=3,
            source_entity=source.entity_id,
            unique_id=entity_unique_id(
                source.owner.config_entry, self._attr_translation_key
            ),
            device_class=SensorDeviceClass.ENERGY,
            unit_prefix="k",
            unit_time=UnitOfTime.HOURS,
            max_sub_interval=timedelta(minutes=5),
            device=source.device_entry,
        )
        # Integral does not accept a display precision and defaults it to round_digits.
        self._attr_suggested_display_precision = 1
        # Use the translated name instead of Integral's default name.
        with suppress(AttributeError):
            del self._attr_name

    @property
    def icon(self) -> None:
        """Use the translated icon instead of Integral's default icon."""
        return None
