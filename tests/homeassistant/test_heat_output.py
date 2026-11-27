"""Unit tests for the calibrated Tulikivi Senso heat-output model."""

import math

import pytest

from custom_components.fumis_air.const import (
    CONF_FIREBOX_GLASS_AREA,
    CONF_FIREBOX_GLASS_TYPE,
    CONF_ROOM_TEMPERATURE_ENTITY,
    CONF_STONE_THERMAL_LAG,
    FIREBOX_GLASS_DOUBLE_IR,
    FIREBOX_GLASS_SINGLE,
)
from custom_components.fumis_air.heat_output import (
    GLASS_TRANSMISSION_FACTORS,
    STEFAN_BOLTZMANN,
    HeatOutputConfig,
    HeatOutputEstimator,
    heat_output_config,
    room_temperature_c,
)
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import State


def test_heat_output_config_parses_and_clamps() -> None:
    """Validate option parsing, clamping, and invalid-input defaults."""
    assert heat_output_config({}) == HeatOutputConfig()
    assert heat_output_config(
        {
            CONF_ROOM_TEMPERATURE_ENTITY: "sensor.room",
            CONF_STONE_THERMAL_LAG: 2.5,
            CONF_FIREBOX_GLASS_AREA: 0.25,
            CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_DOUBLE_IR,
        }
    ) == HeatOutputConfig(
        room_entity_id="sensor.room",
        stone_thermal_lag_hours=2.5,
        firebox_glass_area_m2=0.25,
        firebox_glass_type=FIREBOX_GLASS_DOUBLE_IR,
    )
    assert (
        heat_output_config(
            {
                CONF_ROOM_TEMPERATURE_ENTITY: "",
                CONF_STONE_THERMAL_LAG: -1.0,
                CONF_FIREBOX_GLASS_AREA: True,
                CONF_FIREBOX_GLASS_TYPE: "triple_pane",
            }
        )
        == HeatOutputConfig()
    )
    assert (
        heat_output_config(
            {
                CONF_STONE_THERMAL_LAG: float("nan"),
                CONF_FIREBOX_GLASS_AREA: float("inf"),
            }
        )
        == HeatOutputConfig()
    )


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (None, None),
        (State("sensor.r", STATE_UNAVAILABLE), None),
        (State("sensor.r", STATE_UNKNOWN), None),
        (State("sensor.r", "bad"), None),
        (State("sensor.r", "nan"), None),
        (State("sensor.r", "22.5"), 22.5),
        (
            State(
                "sensor.r",
                "22.5",
                {ATTR_UNIT_OF_MEASUREMENT: UnitOfTemperature.CELSIUS},
            ),
            22.5,
        ),
        (
            State(
                "sensor.r",
                "71.6",
                {ATTR_UNIT_OF_MEASUREMENT: UnitOfTemperature.FAHRENHEIT},
            ),
            22.0,
        ),
        (
            State(
                "sensor.r",
                "295.15",
                {ATTR_UNIT_OF_MEASUREMENT: UnitOfTemperature.KELVIN},
            ),
            22.0,
        ),
        (State("sensor.r", "50", {ATTR_UNIT_OF_MEASUREMENT: "%"}), None),
    ],
)
def test_room_temperature_c(state: State | None, expected: float | None) -> None:
    """Convert valid HA temperature states to °C and ignore invalid ones."""
    result = room_temperature_c(state)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_pre_calibration_fallback_token_dedup_and_unavailability() -> None:
    """Fall back to registers 10262/10264 until calibrated and deduplicate by token."""
    est = HeatOutputEstimator(HeatOutputConfig())
    assert est.watts is None
    assert est.charge_pct is None

    # Uncalibrated fallback uses raw_watts/raw_charge_pct clamped at 0 and deduplicates by token.
    assert (
        est.update(
            token=1,
            now=0.0,
            available=True,
            status=0,
            core_c=60.0,
            firebox_c=24.0,
            raw_watts=1200,
            raw_charge_pct=42,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        == 1200
    )
    assert est.watts == 1200
    assert est.charge_pct == 42
    assert (
        est.update(
            token=1,
            now=30.0,
            available=True,
            status=0,
            core_c=90.0,
            firebox_c=24.0,
            raw_watts=2000,
            raw_charge_pct=80,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        == 1200
    )
    assert est.charge_pct == 42

    # Negative raw values clamp to 0; missing raw values return None.
    assert (
        est.update(
            token=2,
            now=30.0,
            available=True,
            status=0,
            core_c=60.0,
            firebox_c=24.0,
            raw_watts=-200,
            raw_charge_pct=-3,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        == 0
    )
    assert est.charge_pct == 0
    assert (
        est.update(
            token=3,
            now=60.0,
            available=True,
            status=0,
            core_c=60.0,
            firebox_c=24.0,
            raw_watts=None,
            raw_charge_pct=None,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        is None
    )
    assert est.charge_pct is None

    # Offline or missing core_c clears both watts and charge_pct.
    assert (
        est.update(
            token=4,
            now=90.0,
            available=False,
            status=0,
            core_c=60.0,
            firebox_c=24.0,
            raw_watts=1200,
            raw_charge_pct=42,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        is None
    )
    assert est.charge_pct is None
    assert (
        est.update(
            token=5,
            now=120.0,
            available=True,
            status=0,
            core_c=None,
            firebox_c=24.0,
            raw_watts=1200,
            raw_charge_pct=42,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        is None
    )
    assert est.charge_pct is None


def test_24h_cold_auto_calibration_without_room_sensor() -> None:
    """Learn core_cold after 24 h flat standby, reject non-standby/cooling/gaps."""
    est = HeatOutputEstimator(HeatOutputConfig())
    token = 0

    def sample(
        now: float,
        core: float,
        *,
        status: int = 0,
        firebox: float | None = 24.0,
        raw_watts: int | None = 100,
        ref_power_w: float | None = 2500.0,
        max_core_c: float | None = 120.0,
    ) -> int | None:
        nonlocal token
        token += 1
        return est.update(
            token=token,
            now=now,
            available=True,
            status=status,
            core_c=core,
            firebox_c=firebox,
            raw_watts=raw_watts,
            ref_power_w=ref_power_w,
            max_core_c=max_core_c,
        )

    # Active burn, hot firebox, or missing firebox resets calibration progress.
    sample(0.0, 25.0, status=2, firebox=25.0)
    sample(1800.0, 25.0, status=0, firebox=28.0)
    sample(3600.0, 25.0, status=0, firebox=None)
    assert est.core_cold is None

    # A >1 h gap resets the rolling window.
    sample(7200.0, 25.0, firebox=24.0)
    sample(15_000.0, 25.0, firebox=24.0)
    assert est.core_cold is None

    # Cooling down during hours 0..9 (> 2 °C span), then flat at 25.0 °C for 24 h (hours 10..33).
    base = 20_000.0
    for hour in range(34):
        core = 38.0 - hour if hour < 10 else 25.0
        # Two samples per hour exercises same-hour bucket update.
        sample(base + hour * 3600.0, core, firebox=24.0)
        sample(base + hour * 3600.0 + 1800.0, core, firebox=24.0)
        if hour < 33:
            assert est.core_cold is None

    # Calibrated at 25.0 °C once 24 rolling hourly buckets (hours 10..33) have span <= 2 °C.
    assert est.core_cold == pytest.approx(25.0)
    assert sample(base + 34 * 3600.0, 25.0, firebox=24.0) == 0

    # Subsequent flat hour smoothly updates core_cold with alpha=0.25.
    sample(base + 35 * 3600.0, 26.0, firebox=25.0)
    assert est.core_cold is not None and est.core_cold > 25.0

    # Cold deadband (1.5 °C without room sensor) holds output and charge at 0; hot core computes both.
    t = base + 40 * 3600.0  # > 1800 s gap re-seeds core EMA immediately
    assert sample(t, est.core_cold + 1.0, firebox=24.0) == 0
    assert est.charge_pct == 0
    t += 3600.0
    # core = core_cold + 50 °C -> 2500 * 50 / (120 - 20) = 1250 W and 50% charge.
    assert sample(t, est.core_cold + 50.0, firebox=24.0) == 1250
    assert est.charge_pct == 50

    # Missing ref_power_w falls back to raw_watts while heat_charge still calibrates from max_core_c.
    t += 30.0
    assert sample(t, est.core_cold + 50.0, raw_watts=800, ref_power_w=None) == 800
    assert est.charge_pct == 50
    t += 30.0
    assert sample(t, est.core_cold + 50.0, raw_watts=None, max_core_c=15.0) is None
    assert est.charge_pct is None


def test_external_room_sensor_bias_calibration_and_offline_fallback() -> None:
    """Calibrate core_bias against external room sensor and fall back to core_cold."""
    est = HeatOutputEstimator(HeatOutputConfig(room_entity_id="sensor.room"))
    est.set_room_temperature(22.0)
    token = 0

    def sample(now: float, core: float, *, raw_watts: int = 100) -> int | None:
        nonlocal token
        token += 1
        return est.update(
            token=token,
            now=now,
            available=True,
            status=0,
            core_c=core,
            firebox_c=core - 1.0,
            raw_watts=raw_watts,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )

    # Day 1 (core_bias=None -> 0): core 72, room 22 -> 2500 * 50 / (120 - 22) = 1275.5 -> 1280 W.
    assert sample(0.0, 72.0) == 1280

    # 25 hours flat at core 25 °C, room 22 °C -> learns core_cold=25 and core_bias=3.0.
    base = 10_000.0
    for hour in range(25):
        sample(base + hour * 3600.0, 25.0)
    assert est.core_cold == pytest.approx(25.0)
    assert est.core_bias == pytest.approx(3.0)
    assert sample(base + 25 * 3600.0, 25.0) == 0

    # Next flat hour with core 26, room 22 (diff=4) updates core_bias smoothly via alpha=0.25.
    sample(base + 26 * 3600.0, 26.0)
    assert est.core_bias is not None and est.core_bias > 3.0

    # When room sensor goes unavailable, seamlessly falls back to calibrated core_cold.
    est.set_room_temperature(None)
    t = base + 30 * 3600.0
    assert sample(t, est.core_cold + 0.5) == 0  # type: ignore[operator]
    t += 3600.0
    assert sample(t, est.core_cold + 40.0) == 1000  # type: ignore[operator]


def test_stone_thermal_lag_and_firebox_glass_radiation() -> None:
    """Apply 1st-order outer-shell lag and excess Stefan-Boltzmann glass flux."""
    est = HeatOutputEstimator(
        HeatOutputConfig(
            room_entity_id="sensor.room",
            stone_thermal_lag_hours=2.0,
            firebox_glass_area_m2=0.25,
            firebox_glass_type=FIREBOX_GLASS_SINGLE,
        )
    )
    est.set_room_temperature(20.0)

    # First sample seeds shell_dt from dt_core (50 °C -> 1250 W); firebox <= core + 5 -> 0 glass.
    assert (
        est.update(
            token=1,
            now=0.0,
            available=True,
            status=0,
            core_c=70.0,
            firebox_c=75.0,
            raw_watts=1200,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        == 1250
    )

    # Core jumps to 120 °C and firebox to 600 °C after 1800 s (EMA re-seeds at >1800 s,
    # while shell_dt lags with tau=2 h). Heat charge tracks core directly (100%, no lag/glass).
    watts = est.update(
        token=2,
        now=1801.0,
        available=True,
        status=2,
        core_c=120.0,
        firebox_c=600.0,
        raw_watts=2500,
        raw_charge_pct=100,
        ref_power_w=2500.0,
        max_core_c=120.0,
    )
    expected_dt = 50.0 + (1.0 - math.exp(-1801.0 / 7200.0)) * (100.0 - 50.0)
    expected_stone = 2500.0 * expected_dt / 100.0
    expected_glass = (
        0.25
        * GLASS_TRANSMISSION_FACTORS[FIREBOX_GLASS_SINGLE]
        * STEFAN_BOLTZMANN
        * ((600.0 + 273.15) ** 4 - (120.0 + 273.15) ** 4)
    )
    assert watts == round((expected_stone + expected_glass) / 10) * 10
    assert est.charge_pct == 100

    # After > 6 h gap, shell_dt re-seeds directly to dt_core (0 °C -> 0 W); firebox=None -> 0 glass.
    assert (
        est.update(
            token=3,
            now=1801.0 + 7 * 3600.0,
            available=True,
            status=0,
            core_c=20.0,
            firebox_c=None,
            raw_watts=0,
            ref_power_w=2500.0,
            max_core_c=120.0,
        )
        == 0
    )


def test_export_and_restore_state() -> None:
    """Persist calibration and shell lag, ignore stale/corrupt/mismatched snapshots."""
    est = HeatOutputEstimator(
        HeatOutputConfig(room_entity_id="sensor.room_a", stone_thermal_lag_hours=2.0)
    )
    assert est.export_state(1000.0) == {}

    # Non-mapping or missing saved_at is ignored.
    est.restore_state(None, 1000.0)
    est.restore_state({"core_cold": 25.0}, 1000.0)
    assert est.core_cold is None

    # Valid snapshot restores core_cold, matching core_bias, and fresh shell_dt.
    est.restore_state(
        {
            "core_cold": 24.8,
            "core_bias": 2.3,
            "room_entity_id": "sensor.room_a",
            "shell_dt": 35.0,
            "saved_at": 1000.0,
        },
        wall_time=2000.0,
    )
    assert est.core_cold == 24.8
    assert est.core_bias == 2.3
    assert est.export_state(2000.0) == {
        "core_cold": 24.8,
        "core_bias": 2.3,
        "room_entity_id": "sensor.room_a",
        "shell_dt": 35.0,
        "saved_at": 2000.0,
    }

    # Older or equal saved_at is ignored; newer saved_at updates.
    est.restore_state({"core_cold": 20.0, "saved_at": 900.0}, wall_time=2000.0)
    assert est.core_cold == 24.8
    est.restore_state({"core_cold": 25.2, "saved_at": 1500.0}, wall_time=2000.0)
    assert est.core_cold == 25.2

    # Changed room_entity_id invalidates core_bias; stale shell_dt (> 6 h) and out-of-range
    # values are rejected while keeping valid core_cold.
    other = HeatOutputEstimator(
        HeatOutputConfig(room_entity_id="sensor.room_b", stone_thermal_lag_hours=2.0)
    )
    other.restore_state(
        {
            "core_cold": 24.8,
            "core_bias": 2.3,
            "room_entity_id": "sensor.room_a",
            "shell_dt": 35.0,
            "saved_at": 1000.0,
        },
        wall_time=1000.0 + 7 * 3600.0,
    )
    assert other.core_cold == 24.8
    assert other.core_bias is None
    assert "shell_dt" not in other.export_state(30_000.0)

    # Out-of-range restored values are rejected.
    reject = HeatOutputEstimator(HeatOutputConfig(room_entity_id="sensor.room_a"))
    reject.restore_state(
        {
            "core_cold": 500.0,
            "core_bias": 99.0,
            "room_entity_id": "sensor.room_a",
            "shell_dt": -5.0,
            "saved_at": 1000.0,
        },
        wall_time=1000.0,
    )
    assert reject.core_cold is None
    assert reject.core_bias is None
    assert reject.export_state(1000.0) == {}
