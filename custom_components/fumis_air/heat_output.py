"""Calibrated heat-output model for Tulikivi Senso controllers."""

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
import math

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import State
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_FIREBOX_GLASS_AREA,
    CONF_FIREBOX_GLASS_TYPE,
    CONF_ROOM_TEMPERATURE_ENTITY,
    CONF_STONE_THERMAL_LAG,
    FIREBOX_GLASS_DOUBLE,
    FIREBOX_GLASS_DOUBLE_IR,
    FIREBOX_GLASS_SINGLE,
)

STEFAN_BOLTZMANN = 5.670374419e-8
SOOT_FACTOR = 0.85
# Effective steady-state ROBAX glass transfer times typical light-soot derating (0.85).
GLASS_TRANSMISSION_FACTORS: dict[str, float] = {
    FIREBOX_GLASS_SINGLE: 0.41 * SOOT_FACTOR,
    FIREBOX_GLASS_DOUBLE: 0.27 * SOOT_FACTOR,
    FIREBOX_GLASS_DOUBLE_IR: 0.20 * SOOT_FACTOR,
}

CORE_EMA_SECONDS = 300.0
FIREBOX_EMA_SECONDS = 120.0
MAX_EMA_GAP_SECONDS = 1800.0
MAX_SHELL_GAP_SECONDS = 6 * 3600.0

COLD_CALIBRATION_HOURS = 24
COLD_CALIBRATION_WINDOW_SECONDS = COLD_CALIBRATION_HOURS * 3600.0
COLD_CALIBRATION_MAX_SPAN_C = 2.0
COLD_CALIBRATION_FIREBOX_MARGIN_C = 2.0
COLD_CALIBRATION_UPDATE_ALPHA = 0.25

DEADBAND_WITH_ROOM_C = 1.0
DEADBAND_WITHOUT_ROOM_C = 1.5
DEFAULT_ROOM_REFERENCE_C = 20.0
GLASS_EXCESS_THRESHOLD_C = 5.0
OUTPUT_STEP_WATTS = 10


@dataclass(frozen=True, slots=True)
class HeatOutputConfig:
    """Optional Senso heat-output model configuration."""

    room_entity_id: str | None = None
    stone_thermal_lag_hours: float = 0.0
    firebox_glass_area_m2: float = 0.0
    firebox_glass_type: str = FIREBOX_GLASS_DOUBLE


@dataclass(slots=True)
class _ColdBucket:
    """One hour of cold-standby observations for 24 h baseline calibration."""

    hour_index: int
    core_min: float
    core_max: float
    core_sum: float = 0.0
    diff_sum: float = 0.0
    diff_count: int = 0
    count: int = 0


def _finite_float(value: object) -> float | None:
    """Return a finite float, rejecting booleans and non-numeric values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def heat_output_config(options: Mapping[str, object]) -> HeatOutputConfig:
    """Parse optional Senso heat-output settings from config entry options."""
    raw_entity = options.get(CONF_ROOM_TEMPERATURE_ENTITY)
    room_entity_id = raw_entity if isinstance(raw_entity, str) and raw_entity else None
    lag = _finite_float(options.get(CONF_STONE_THERMAL_LAG))
    area = _finite_float(options.get(CONF_FIREBOX_GLASS_AREA))
    raw_type = options.get(CONF_FIREBOX_GLASS_TYPE)
    glass_type = (
        raw_type
        if isinstance(raw_type, str) and raw_type in GLASS_TRANSMISSION_FACTORS
        else FIREBOX_GLASS_DOUBLE
    )
    return HeatOutputConfig(
        room_entity_id=room_entity_id,
        stone_thermal_lag_hours=max(0.0, lag) if lag is not None else 0.0,
        firebox_glass_area_m2=max(0.0, area) if area is not None else 0.0,
        firebox_glass_type=glass_type,
    )


def room_temperature_c(state: State | None) -> float | None:
    """Convert an external Home Assistant temperature sensor state to °C."""
    if state is None or state.state in {STATE_UNAVAILABLE, STATE_UNKNOWN}:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if unit in {None, UnitOfTemperature.CELSIUS}:
        return value
    if unit in {UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.KELVIN}:
        return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
    return None


def _ema_step(
    previous: float | None, value: float, elapsed: float, tau_seconds: float
) -> float:
    """Advance an exponential moving average, re-seeding after gaps."""
    if previous is None or elapsed <= 0.0 or elapsed > MAX_EMA_GAP_SECONDS:
        return value
    alpha = 1.0 - math.exp(-elapsed / tau_seconds)
    return previous + alpha * (value - previous)


class HeatOutputEstimator:
    """Estimate calibrated Senso heat output with 24 h cold auto-calibration."""

    def __init__(self, config: HeatOutputConfig) -> None:
        """Initialize estimator state from entry options."""
        self.config = config
        self.core_cold: float | None = None
        self.core_bias: float | None = None
        self.room_temp_c: float | None = None
        self._core_ema: float | None = None
        self._firebox_ema: float | None = None
        self._shell_dt: float | None = None
        self._last_sample_time: float | None = None
        self._last_token: object = None
        self._watts: int | None = None
        self._charge_pct: int | None = None
        self._cold_buckets: deque[_ColdBucket] = deque(maxlen=COLD_CALIBRATION_HOURS)
        self._cold_start: float | None = None
        self._last_cal_hour: int | None = None
        self._restored_saved_at: float | None = None

    @property
    def watts(self) -> int | None:
        """Return the latest estimated heat output in watts, or None."""
        return self._watts

    @property
    def charge_pct(self) -> int | None:
        """Return the latest calibrated core heat charge percentage, or None."""
        return self._charge_pct

    def set_room_temperature(self, temp_c: float | None) -> None:
        """Update the latest external room temperature reading in °C."""
        self.room_temp_c = temp_c

    def export_state(self, wall_time: float) -> dict[str, object]:
        """Serialize persisted auto-calibration and shell-lag state."""
        state: dict[str, object] = {}
        if self.core_cold is not None:
            state["core_cold"] = round(self.core_cold, 3)
        if self.core_bias is not None:
            state["core_bias"] = round(self.core_bias, 3)
            state["room_entity_id"] = self.config.room_entity_id
        if self._shell_dt is not None:
            state["shell_dt"] = round(self._shell_dt, 3)
        if state:
            state["saved_at"] = round(wall_time, 1)
        return state

    def restore_state(self, data: object, wall_time: float) -> None:
        """Restore persisted calibration state, preferring the newest snapshot."""
        if not isinstance(data, Mapping):
            return
        saved_at = _finite_float(data.get("saved_at"))
        if saved_at is None or (
            self._restored_saved_at is not None and saved_at <= self._restored_saved_at
        ):
            return
        core_cold = _finite_float(data.get("core_cold"))
        if core_cold is not None and -50.0 <= core_cold <= 100.0:
            self.core_cold = core_cold
        core_bias = _finite_float(data.get("core_bias"))
        if (
            core_bias is not None
            and -30.0 <= core_bias <= 30.0
            and self.config.room_entity_id is not None
            and data.get("room_entity_id") == self.config.room_entity_id
        ):
            self.core_bias = core_bias
        shell_dt = _finite_float(data.get("shell_dt"))
        if (
            shell_dt is not None
            and shell_dt >= 0.0
            and self.config.stone_thermal_lag_hours > 0.0
            and 0.0 <= wall_time - saved_at <= MAX_SHELL_GAP_SECONDS
        ):
            self._shell_dt = shell_dt
        self._restored_saved_at = saved_at
        self._last_token = None

    def update(
        self,
        *,
        token: object,
        now: float,
        available: bool,
        status: int | None,
        core_c: float | None,
        firebox_c: float | None,
        raw_watts: int | None,
        raw_charge_pct: int | None = None,
        ref_power_w: float | None,
        max_core_c: float | None,
    ) -> int | None:
        """Update filters, auto-calibration, heat charge, and output once per token."""
        if token == self._last_token:
            return self._watts
        self._last_token = token
        if not available or core_c is None:
            self._watts = None
            self._charge_pct = None
            return None

        elapsed = (
            0.0 if self._last_sample_time is None else now - self._last_sample_time
        )
        self._last_sample_time = now
        self._core_ema = _ema_step(self._core_ema, core_c, elapsed, CORE_EMA_SECONDS)
        self._firebox_ema = (
            None
            if firebox_c is None or self.config.firebox_glass_area_m2 <= 0.0
            else _ema_step(self._firebox_ema, firebox_c, elapsed, FIREBOX_EMA_SECONDS)
        )
        self._update_cold_calibration(now, status, core_c, firebox_c)

        cal = self._calibrated_core_dt(max_core_c)
        self._charge_pct = self._heat_charge_pct(cal, raw_charge_pct)
        stone_w = self._stone_watts(cal, elapsed, raw_watts, ref_power_w)
        if stone_w is None:
            self._watts = None
            return None
        glass_w = self._glass_watts()
        self._watts = round((stone_w + glass_w) / OUTPUT_STEP_WATTS) * OUTPUT_STEP_WATTS
        return self._watts

    def _update_cold_calibration(
        self,
        now: float,
        status: int | None,
        core_c: float,
        firebox_c: float | None,
    ) -> None:
        """Learn cold baseline when core stays flat in standby for 24 hours."""
        if (
            status != 0
            or firebox_c is None
            or firebox_c > core_c + COLD_CALIBRATION_FIREBOX_MARGIN_C
        ):
            self._cold_buckets.clear()
            self._cold_start = None
            return
        hour_index = int(now // 3600)
        if self._cold_buckets and hour_index - self._cold_buckets[-1].hour_index > 1:
            self._cold_buckets.clear()
            self._cold_start = None
        if not self._cold_buckets or self._cold_buckets[-1].hour_index != hour_index:
            if not self._cold_buckets:
                self._cold_start = now
            self._cold_buckets.append(_ColdBucket(hour_index, core_c, core_c))
        bucket = self._cold_buckets[-1]
        bucket.core_min = min(bucket.core_min, core_c)
        bucket.core_max = max(bucket.core_max, core_c)
        bucket.core_sum += core_c
        bucket.count += 1
        if self.config.room_entity_id is not None and self.room_temp_c is not None:
            bucket.diff_sum += core_c - self.room_temp_c
            bucket.diff_count += 1

        assert self._cold_start is not None
        if (
            now - self._cold_start < COLD_CALIBRATION_WINDOW_SECONDS
            or self._last_cal_hour == hour_index
        ):
            return
        span = max(b.core_max for b in self._cold_buckets) - min(
            b.core_min for b in self._cold_buckets
        )
        if span > COLD_CALIBRATION_MAX_SPAN_C:
            return
        self._last_cal_hour = hour_index
        mean_core = sum(b.core_sum / b.count for b in self._cold_buckets) / len(
            self._cold_buckets
        )
        if self.core_cold is None:
            self.core_cold = mean_core
        else:
            self.core_cold += COLD_CALIBRATION_UPDATE_ALPHA * (
                mean_core - self.core_cold
            )
        bias_buckets = [b for b in self._cold_buckets if b.diff_count]
        if bias_buckets:
            mean_bias = sum(b.diff_sum / b.diff_count for b in bias_buckets) / len(
                bias_buckets
            )
            if self.core_bias is None:
                self.core_bias = mean_bias
            else:
                self.core_bias += COLD_CALIBRATION_UPDATE_ALPHA * (
                    mean_bias - self.core_bias
                )

    def _calibrated_core_dt(
        self, max_core_c: float | None
    ) -> tuple[float, float, float] | None:
        """Return (dt_core, span_c, deadband) when calibrated, or None for fallback."""
        if self.room_temp_c is not None:
            t_base = self.room_temp_c + (self.core_bias or 0.0)
            t_ref = self.room_temp_c
            deadband = DEADBAND_WITH_ROOM_C
        elif self.core_cold is not None:
            t_base = self.core_cold
            t_ref = DEFAULT_ROOM_REFERENCE_C
            deadband = DEADBAND_WITHOUT_ROOM_C
        else:
            return None
        if max_core_c is None or max_core_c <= t_ref:
            return None
        assert self._core_ema is not None
        return (max(0.0, self._core_ema - t_base), max_core_c - t_ref, deadband)

    def _heat_charge_pct(
        self,
        cal: tuple[float, float, float] | None,
        raw_charge_pct: int | None,
    ) -> int | None:
        """Compute calibrated core heat charge %, falling back to raw 10262."""
        if cal is None:
            return None if raw_charge_pct is None else max(0, raw_charge_pct)
        dt_core, span_c, deadband = cal
        if dt_core <= deadband:
            return 0
        return round(100.0 * dt_core / span_c)

    def _stone_watts(
        self,
        cal: tuple[float, float, float] | None,
        elapsed: float,
        raw_watts: int | None,
        ref_power_w: float | None,
    ) -> float | None:
        """Compute calibrated stone-body output, falling back to raw 10264."""
        if cal is None or ref_power_w is None:
            return None if raw_watts is None else float(max(0, raw_watts))
        dt_core, span_c, deadband = cal
        if self.config.stone_thermal_lag_hours > 0.0:
            if self._shell_dt is None or elapsed > MAX_SHELL_GAP_SECONDS:
                self._shell_dt = dt_core
            elif elapsed > 0.0:
                lag_seconds = self.config.stone_thermal_lag_hours * 3600.0
                alpha = 1.0 - math.exp(-elapsed / lag_seconds)
                self._shell_dt += alpha * (dt_core - self._shell_dt)
            dt_stone = self._shell_dt
        else:
            self._shell_dt = None
            dt_stone = dt_core

        if dt_stone <= deadband:
            return 0.0
        return ref_power_w * dt_stone / span_c

    def _glass_watts(self) -> float:
        """Compute excess Stefan-Boltzmann radiant flux through firebox glass."""
        assert self._core_ema is not None
        if (
            self.config.firebox_glass_area_m2 <= 0.0
            or self._firebox_ema is None
            or self._firebox_ema <= self._core_ema + GLASS_EXCESS_THRESHOLD_C
        ):
            return 0.0
        tf_k = self._firebox_ema + 273.15
        tc_k = self._core_ema + 273.15
        return (
            self.config.firebox_glass_area_m2
            * GLASS_TRANSMISSION_FACTORS[self.config.firebox_glass_type]
            * STEFAN_BOLTZMANN
            * (tf_k**4 - tc_k**4)
        )
