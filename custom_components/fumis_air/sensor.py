"""Controller overview and selected reading sensors."""

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
import math
from time import monotonic, time
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, Platform, UnitOfEnergy, UnitOfPower
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from . import FumisAirConfigEntry
from .coordinator import RegisterSubscription
from .entity import (
    CatalogCoordinatorEntity,
    FumisAirCoordinatorEntity,
    catalog_entities,
)
from .heat_output import (
    HeatOutputEstimator,
    heat_output_config,
    room_temperature_c,
)
from .parameters import (
    UNRECOGNIZED_STATE,
    ControllerEntityMetadata,
    can_report_unrecognized_state,
    decode_catalog_attributes,
    scale_value,
    validated_raw_value,
)
from .protocol import fan_position_percent

PARALLEL_UPDATES = 0
_TRAPEZOIDAL_WATTS_SECONDS_PER_KWH = 7_200_000.0


@dataclass(frozen=True, slots=True)
class _SensoHeatRegisters:
    """Register metadata needed by the calibrated Senso heat model."""

    status: ControllerEntityMetadata
    core: ControllerEntityMetadata
    firebox: ControllerEntityMetadata
    raw_heat_charge: ControllerEntityMetadata
    raw_heat_output: ControllerEntityMetadata
    ref_power: ControllerEntityMetadata
    max_core: ControllerEntityMetadata


@dataclass
class _HeatCalibrationStoredData(ExtraStoredData):
    """Calibration state persisted by the derived heat-output sensor."""

    calibration: dict[str, object]

    def as_dict(self) -> dict[str, Any]:
        """Serialize calibration state for RestoreEntity."""
        return {"calibration": self.calibration}


@dataclass
class _TotalHeatStoredData(SensorExtraStoredData):
    """Cumulative energy total plus shared calibration state."""

    calibration: dict[str, object]

    def as_dict(self) -> dict[str, Any]:
        """Serialize native energy state alongside calibration data."""
        return {**super().as_dict(), "calibration": self.calibration}


def _senso_heat_registers(
    catalog: Mapping[str, ControllerEntityMetadata],
) -> _SensoHeatRegisters | None:
    """Return Senso heat-model register metadata when supported by the profile."""
    if (raw_heat := catalog.get("controller_heat_output")) is None:
        return None
    return _SensoHeatRegisters(
        status=catalog["status"],
        core=catalog["core_temperature"],
        firebox=catalog["firebox_temperature"],
        raw_heat_charge=catalog["controller_heat_charge"],
        raw_heat_output=raw_heat,
        ref_power=catalog["heat_output_reference"],
        max_core=catalog["maximum_core_temperature"],
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create all sensor entities in the selected controller profile."""
    entities: list[SensorEntity] = list(
        catalog_entities(entry, Platform.SENSOR, FumisAirSensor)
    )
    if (registers := _senso_heat_registers(entry.runtime_data.catalog)) is not None:
        estimator = HeatOutputEstimator(heat_output_config(entry.options))
        entities.extend(
            (
                HeatChargeSensor(entry, registers, estimator),
                HeatOutputSensor(entry, registers, estimator),
                TotalHeatDeliveredSensor(entry, registers, estimator),
            )
        )
    async_add_entities(entities)


class FumisAirSensor(CatalogCoordinatorEntity, SensorEntity):
    """A register-backed controller sensor."""

    def __init__(
        self, entry: FumisAirConfigEntry, metadata: ControllerEntityMetadata
    ) -> None:
        """Initialize display metadata and options for enum sensors."""
        super().__init__(entry, metadata)
        self._attr_native_unit_of_measurement = metadata.native_unit_of_measurement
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
                self.validated_value, self.coordinator.profile.protocol["air_control"]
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


class _SensoHeatEntity(FumisAirCoordinatorEntity, SensorEntity, RestoreEntity):
    """Shared register subscriptions, room-temp tracking, and calibration restore."""

    def __init__(
        self,
        entry: FumisAirConfigEntry,
        entity_key: str,
        registers: _SensoHeatRegisters,
        estimator: HeatOutputEstimator,
    ) -> None:
        """Subscribe to medium core ticks plus supporting medium and slow registers."""
        super().__init__(
            entry,
            entity_key,
            RegisterSubscription(
                registers.core.update_frequency,
                (registers.core.register,),
                always_notify=True,
            ),
        )
        self._registers = registers
        self._estimator = estimator
        self._extra_subs = (
            RegisterSubscription(
                registers.raw_heat_output.update_frequency,
                (
                    registers.firebox.register,
                    registers.status.register,
                    registers.raw_heat_charge.register,
                    registers.raw_heat_output.register,
                ),
            ),
            RegisterSubscription(
                registers.ref_power.update_frequency,
                (registers.ref_power.register, registers.max_core.register),
            ),
        )

    def _extra_subscriptions(self) -> tuple[RegisterSubscription, ...]:
        """Poll supporting medium and slow heat-model registers."""
        return self._extra_subs

    async def async_added_to_hass(self) -> None:
        """Restore persisted state before subscribing to live updates."""
        await self._async_restore_state()
        await super().async_added_to_hass()
        if (room_id := self._estimator.config.room_entity_id) is not None:
            self._estimator.set_room_temperature(
                room_temperature_c(self.hass.states.get(room_id))
            )
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, (room_id,), self._handle_room_temp_change
                )
            )
        self._seed_initial_state()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity_id changes alongside async_added_to_hass."""
        super().async_entity_id_changed(old_entity_id)

    async def _async_restore_state(self) -> None:
        """Restore persisted entity and calibration data."""

    def _seed_initial_state(self) -> None:
        """Populate initial cached state from already-polled coordinator data."""

    def _restore_calibration(self, extra: ExtraStoredData | None) -> None:
        """Feed restored calibration fields into the shared estimator."""
        if extra is not None:
            self._estimator.restore_state(extra.as_dict().get("calibration"), time())

    @callback
    def _handle_room_temp_change(self, event: Event[EventStateChangedData]) -> None:
        """Recalculate heat output when the external room sensor updates."""
        self._estimator.set_room_temperature(
            room_temperature_c(event.data["new_state"])
        )
        self._handle_coordinator_update()

    def _update_estimator(self) -> int | None:
        """Advance the shared heat estimator once per poll or room change."""
        data = self.coordinator.data
        regs = self._registers
        core = validated_raw_value(regs.core, data.get(regs.core.register))
        firebox = validated_raw_value(regs.firebox, data.get(regs.firebox.register))
        status = validated_raw_value(regs.status, data.get(regs.status.register))
        raw_charge = validated_raw_value(
            regs.raw_heat_charge, data.get(regs.raw_heat_charge.register)
        )
        raw_heat = validated_raw_value(
            regs.raw_heat_output, data.get(regs.raw_heat_output.register)
        )
        ref_power = validated_raw_value(
            regs.ref_power, data.get(regs.ref_power.register)
        )
        max_core = validated_raw_value(regs.max_core, data.get(regs.max_core.register))
        return self._estimator.update(
            token=(self.coordinator.update_count, self._estimator.room_temp_c),
            now=monotonic(),
            available=self.coordinator.last_update_success,
            status=status,
            core_c=None if core is None else float(core),
            firebox_c=None if firebox is None else float(firebox),
            raw_watts=(
                None
                if raw_heat is None
                else int(scale_value(raw_heat, regs.raw_heat_output.scale))
            ),
            raw_charge_pct=raw_charge,
            ref_power_w=(
                None
                if ref_power is None
                else float(scale_value(ref_power, regs.ref_power.scale)) * 1000.0
            ),
            max_core_c=None if max_core is None else float(max_core),
        )


class _DerivedSensoSensor(_SensoHeatEntity):
    """Derived Senso sensor backed by the shared calibrated estimator."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(
        self,
        entry: FumisAirConfigEntry,
        entity_key: str,
        registers: _SensoHeatRegisters,
        estimator: HeatOutputEstimator,
        read_value: Callable[[HeatOutputEstimator], int | None],
    ) -> None:
        """Bind a derived Senso sensor to the shared estimator."""
        super().__init__(entry, entity_key, registers, estimator)
        self._read_value = read_value
        self._last_state: tuple[bool, int | None] | None = None

    @property
    def available(self) -> bool:
        """Hide the sensor until valid readings are available."""
        return super().available and self._attr_native_value is not None

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """Persist auto-calibrated baseline and shell lag across restarts."""
        if calibration := self._estimator.export_state(time()):
            return _HeatCalibrationStoredData(calibration)
        return None

    async def _async_restore_state(self) -> None:
        """Restore calibration without restoring a stale live reading."""
        self._restore_calibration(await self.async_get_last_extra_data())

    def _seed_initial_state(self) -> None:
        """Compute initial reading if coordinator data is already present."""
        self._update_estimator()
        value = self._read_value(self._estimator)
        self._attr_native_value = value
        self._last_state = (self.available, value)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write state only when availability or derived value changes."""
        self._update_estimator()
        value = self._read_value(self._estimator)
        self._attr_native_value = value
        state = (self.available, value)
        if state == self._last_state:
            return
        self._last_state = state
        super()._handle_coordinator_update()


class HeatChargeSensor(_DerivedSensoSensor):
    """Calibrated Senso core heat charge percentage."""

    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(
        self,
        entry: FumisAirConfigEntry,
        registers: _SensoHeatRegisters,
        estimator: HeatOutputEstimator,
    ) -> None:
        """Bind the derived primary heat-charge sensor to the shared estimator."""
        super().__init__(
            entry, "heat_charge", registers, estimator, lambda est: est.charge_pct
        )


class HeatOutputSensor(_DerivedSensoSensor):
    """Calibrated Senso heat output from core temperature and optional glass area."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(
        self,
        entry: FumisAirConfigEntry,
        registers: _SensoHeatRegisters,
        estimator: HeatOutputEstimator,
    ) -> None:
        """Bind the derived primary heat-output sensor to the shared estimator."""
        super().__init__(
            entry, "heat_output", registers, estimator, lambda est: est.watts
        )


class TotalHeatDeliveredSensor(_SensoHeatEntity, RestoreSensor):
    """Integrate calibrated Senso heat output into cumulative delivered energy."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        entry: FumisAirConfigEntry,
        registers: _SensoHeatRegisters,
        estimator: HeatOutputEstimator,
    ) -> None:
        """Bind cumulative heat integration to the shared calibrated estimator."""
        super().__init__(entry, "total_heat_delivered", registers, estimator)
        self._total: float | None = None
        self._last_sample: tuple[float, int] | None = None
        self._last_state: tuple[bool, float | None] | None = None

    @property
    def native_value(self) -> float | None:
        """Return cumulative delivered energy rounded to Wh precision."""
        return None if self._total is None else round(self._total, 3)

    @property
    def available(self) -> bool:
        """Hide the total until a valid heat-output reading is available."""
        return super().available and self._last_sample is not None

    @property
    def extra_restore_state_data(self) -> SensorExtraStoredData:
        """Persist both cumulative delivered energy and shared calibration state."""
        return _TotalHeatStoredData(
            self.native_value,
            self.native_unit_of_measurement,
            self._estimator.export_state(time()),
        )

    async def _async_restore_state(self) -> None:
        """Restore the previous cumulative total and shared calibration."""
        extra = await self.async_get_last_extra_data()
        self._restore_calibration(extra)
        if (
            extra is not None
            and (last_data := SensorExtraStoredData.from_dict(extra.as_dict()))
            is not None
            and isinstance(raw_total := last_data.native_value, (int, float, str))
            and not isinstance(raw_total, bool)
        ):
            with suppress(ValueError):
                restored = float(raw_total)
                if math.isfinite(restored) and restored >= 0:
                    self._total = restored

    def _seed_initial_state(self) -> None:
        """Record the initial integration point once added to Home Assistant."""
        self._record_sample()
        self._last_state = (self.available, self.native_value)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Integrate the latest heat-output sample and write only on state change."""
        self._record_sample()
        state = (self.available, self.native_value)
        if state == self._last_state:
            return
        self._last_state = state
        super()._handle_coordinator_update()

    def _record_sample(self) -> None:
        watts = self._update_estimator()
        if watts is None:
            self._last_sample = None
            return
        now = monotonic()
        if self._last_sample is not None:
            prev_time, prev_watts = self._last_sample
            elapsed = now - prev_time
            if elapsed > 0 and (prev_watts or watts):
                area_kwh = (
                    (prev_watts + watts) * elapsed / _TRAPEZOIDAL_WATTS_SECONDS_PER_KWH
                )
                self._total = (self._total or 0.0) + area_kwh
        elif self._total is None:
            self._total = 0.0
        self._last_sample = (now, watts)
