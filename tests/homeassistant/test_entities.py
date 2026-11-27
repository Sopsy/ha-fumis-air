"""Test catalog entities against Home Assistant."""

import ast
import asyncio
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from custom_components.fumis_air import (
    PLATFORMS,
    binary_sensor as binary_sensor_module,
    ble as ble_module,
    button as button_module,
    number as number_module,
    parameters as parameters_module,
    sensor as sensor_module,
    switch as switch_module,
)
from custom_components.fumis_air.ble import RegisterConnection
from custom_components.fumis_air.const import (
    ADVANCED_CONTROLLER_ACCESS_HIDDEN,
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    CONF_FIREBOX_GLASS_AREA,
    CONF_FIREBOX_GLASS_TYPE,
    CONF_ROOM_TEMPERATURE_ENTITY,
    CONF_STONE_THERMAL_LAG,
    DOMAIN,
    FIREBOX_GLASS_DOUBLE,
    FIREBOX_GLASS_DOUBLE_IR,
    FIREBOX_GLASS_SINGLE,
)
from custom_components.fumis_air.coordinator import FumisAirCoordinator
from custom_components.fumis_air.heat_output import (
    HeatOutputConfig,
    HeatOutputEstimator,
)
from custom_components.fumis_air.identity import device_info
from custom_components.fumis_air.parameters import (
    UNRECOGNIZED_STATE,
    advertisement_models,
    can_report_unrecognized_state,
    load_profile,
)
from custom_components.fumis_air.select import FumisAirSelect
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorExtraStoredData
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
    MAX_LENGTH_STATE_STATE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity as entity_helper,
    entity_registry as er,
    icon,
    restore_state,
    translation,
)
from homeassistant.helpers.entity_component import async_update_entity
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from tests.homeassistant.conftest import async_load_registries
from tests.homeassistant.support import ADDRESS, AIR, SENSO, make_entry

pytestmark = pytest.mark.asyncio


@dataclass
class LoadedCatalog:
    """Publish readings and look up entities registered by the real HA platforms."""

    owner: FumisAirCoordinator
    registry: er.EntityRegistry

    def publish(self, **values: int) -> None:
        """Replace the coordinator's data with the supplied catalog words."""
        self.owner.async_set_updated_data(
            {self.owner.catalog[key].register: value for key, value in values.items()}
        )

    def entity_id(self, platform: str, key: str) -> str | None:
        """Look up a catalog key by its stable unique ID, including disabled entries."""
        return self.registry.async_get_entity_id(platform, DOMAIN, f"{ADDRESS}_{key}")

    def state(self, platform: str, key: str) -> State:
        """Read the current HA state, not a snapshot from an earlier update."""
        entity_id = self.entity_id(platform, key)
        assert entity_id is not None, (platform, key)
        state = self.owner.hass.states.get(entity_id)
        assert state is not None, entity_id
        return state


@asynccontextmanager
async def _setup_catalog(
    hass: HomeAssistant,
    model: str,
    *,
    access: str | None = None,
    options: dict[str, object] | None = None,
    enabled: tuple[str, ...] = (),
    disabled: tuple[str, ...] = (),
) -> AsyncIterator[LoadedCatalog]:
    """Load the real entity platforms without running controller discovery."""
    entry = make_entry(
        model=model, access=access, options=options, state=ConfigEntryState.LOADED
    )
    await hass.config_entries.async_add(entry)
    registry = await async_load_registries(hass)
    await restore_state.async_load(hass, load_empty=True)
    profile = load_profile(model)
    owner = entry.runtime_data = FumisAirCoordinator(hass, entry, profile)
    owner.device_info = device_info(entry, None)
    owner.update_interval = None
    for key in (*enabled, *disabled):
        platform = (
            profile.entities[key].platform
            if key in profile.entities
            else Platform.SENSOR
        )
        registry.async_get_or_create(
            platform,
            DOMAIN,
            f"{ADDRESS}_{key}",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.USER if key in disabled else None,
        )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    try:
        yield LoadedCatalog(owner, registry)
    finally:
        assert await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


@pytest_asyncio.fixture
async def senso(hass: HomeAssistant) -> AsyncIterator[LoadedCatalog]:
    """Register the default Senso entities for one test."""
    async with _setup_catalog(hass, SENSO) as catalog:
        yield catalog


async def test_all_catalog_names_states_and_icons_are_valid(
    hass: HomeAssistant,
) -> None:
    """Every entity and option is translated and every icon targets a real entity."""
    strings = await translation.async_get_translations(hass, "en", "entity", {DOMAIN})
    icons = (await icon.async_get_icons(hass, "entity", {DOMAIN}))[DOMAIN]
    models = advertisement_models()
    known_entities: set[tuple[str, str]] = {
        ("sensor", "heat_charge"),
        ("sensor", "heat_output"),
        ("sensor", "total_heat_delivered"),
    }
    known_states: dict[tuple[str, str], set[str]] = {}
    known_attributes: dict[tuple[str, str], set[str]] = {}
    for model in models[None]:
        profile = load_profile(model)
        for item in profile.entities.values():
            pair = (item.platform, item.entity_key)
            known_entities.add(pair)
            key = f"component.{DOMAIN}.entity.{item.platform}.{item.entity_key}"
            assert strings[f"{key}.name"]
            if item.platform == "binary_sensor":
                assert strings[f"{key}.state_attributes.active_errors.name"]
                known_attributes.setdefault(pair, set()).add("active_errors")
            if item.zero_means is not None:
                assert strings[f"{key}.state_attributes.zero_means.name"]
                assert strings[
                    f"{key}.state_attributes.zero_means.state.{item.zero_means}"
                ]
                known_attributes.setdefault(pair, set()).add("zero_means")
            for attribute in item.attributes:
                assert strings[f"{key}.state_attributes.{attribute.key}.name"]
                known_attributes.setdefault(pair, set()).add(attribute.key)
            if item.value_map is None:
                continue
            for option in item.value_map.values():
                assert strings[f"{key}.state.{option}"]
                known_states.setdefault(pair, set()).add(option)
            if can_report_unrecognized_state(item):
                assert strings[f"{key}.state.{UNRECOGNIZED_STATE}"]
                known_states.setdefault(pair, set()).add(UNRECOGNIZED_STATE)
            else:
                assert f"{key}.state.{UNRECOGNIZED_STATE}" not in strings
    en_doc = json.loads(
        (
            Path(parameters_module.__file__).with_name("translations") / "en.json"
        ).read_text(encoding="utf-8")
    )
    translated_entities = {
        (platform, entity_key)
        for platform, mapping in en_doc["entity"].items()
        for entity_key in mapping
    }
    assert translated_entities == known_entities
    for platform, mapping in en_doc["entity"].items():
        for entity_key, entry in mapping.items():
            pair = (platform, entity_key)
            assert set(entry.get("state", ())) == known_states.get(pair, set())
            assert set(entry.get("state_attributes", ())) == known_attributes.get(
                pair, set()
            )
    icon_entities = {
        (platform, entity_key)
        for platform, mapping in icons.items()
        for entity_key in mapping
    }
    assert icon_entities <= known_entities

    # Every code-referenced exception, issue, selector, and flow key must match en.json.
    src_dir = Path(parameters_module.__file__).parent
    exception_keys: set[str] = set()
    issue_keys: set[str] = set()
    selector_keys: set[str] = set()
    const_map = {
        "CONF_ADVANCED_CONTROLLER_ACCESS": CONF_ADVANCED_CONTROLLER_ACCESS,
        "CONF_FIREBOX_GLASS_TYPE": CONF_FIREBOX_GLASS_TYPE,
    }
    for path in sorted(src_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else None
            )
            if func == "invalid_control" and node.args:
                arg0 = node.args[0]
                assert isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)
                exception_keys.add(arg0.value)
            kw = {item.arg: item.value for item in node.keywords if item.arg}
            if (tk := kw.get("translation_key")) is None:
                continue
            if func == "async_create_issue":
                assert isinstance(tk, ast.Constant) and isinstance(tk.value, str)
                issue_keys.add(tk.value)
            elif func == "SelectSelectorConfig":
                if isinstance(tk, ast.Name):
                    selector_keys.add(const_map[tk.id])
                else:
                    assert isinstance(tk, ast.Constant) and isinstance(tk.value, str)
                    selector_keys.add(tk.value)
            elif func in {
                "ConfigEntryError",
                "ConfigEntryNotReady",
                "HomeAssistantError",
                "UpdateFailed",
                "failure_type",
            }:
                if isinstance(tk, ast.Constant) and isinstance(tk.value, str):
                    exception_keys.add(tk.value)
                else:
                    exception_keys.update({"read_failed", "pairing_required"})
    assert set(en_doc["exceptions"]) == exception_keys
    assert set(en_doc["issues"]) == issue_keys == {"pairing_required"}
    assert set(en_doc["selector"]) == selector_keys
    assert set(en_doc["selector"][CONF_ADVANCED_CONTROLLER_ACCESS]["options"]) == {
        ADVANCED_CONTROLLER_ACCESS_HIDDEN,
        ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    }
    assert set(en_doc["selector"][CONF_FIREBOX_GLASS_TYPE]["options"]) == {
        FIREBOX_GLASS_SINGLE,
        FIREBOX_GLASS_DOUBLE,
        FIREBOX_GLASS_DOUBLE_IR,
    }
    assert set(en_doc["options"]["step"]) == {"init"}
    expected_options = {
        CONF_ADVANCED_CONTROLLER_ACCESS,
        CONF_ROOM_TEMPERATURE_ENTITY,
        CONF_STONE_THERMAL_LAG,
        CONF_FIREBOX_GLASS_AREA,
        CONF_FIREBOX_GLASS_TYPE,
    }
    assert set(en_doc["options"]["step"]["init"]["data"]) == expected_options
    assert (
        set(en_doc["options"]["step"]["init"]["data_description"]) == expected_options
    )
    assert set(en_doc["config"]["step"]) == {
        "user",
        "confirm",
        "select_model",
        "reconfigure",
    }
    assert set(en_doc["config"]["error"]) == {
        "cannot_connect",
        "device_not_found",
        "invalid_controller_status",
        "pairing_required",
    }
    assert set(en_doc["config"]["abort"]) == {
        "already_configured",
        "no_devices_found",
        "not_supported",
    }


@pytest.mark.parametrize("model", [SENSO, AIR])
@pytest.mark.parametrize("access", [None, ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY])
async def test_platforms_register_visible_catalog_in_order(
    hass: HomeAssistant, model: str, access: str | None
) -> None:
    """Preserve per-platform registration order, unique IDs, and enabled defaults."""
    async with _setup_catalog(hass, model, access=access) as catalog:
        show_installer = access is not None
        assert (
            catalog.entity_id("button", "reset_event_records") is not None
        ) == show_installer
        if model == AIR:
            flue = catalog.registry.async_get(
                catalog.entity_id("sensor", "flue_gas_temperature") or ""
            )
            assert flue is not None and flue.disabled_by is None
        for platform in PLATFORMS:
            expected = [
                (f"{ADDRESS}_{item.entity_key}", item.entity_registry_enabled_default)
                for item in catalog.owner.catalog.values()
                if item.platform == platform
                and (not item.installer_only or show_installer)
            ]
            if (
                platform == Platform.SENSOR
                and "controller_heat_output" in catalog.owner.catalog
            ):
                expected.extend(
                    (
                        (f"{ADDRESS}_heat_charge", True),
                        (f"{ADDRESS}_heat_output", True),
                        (f"{ADDRESS}_total_heat_delivered", True),
                    )
                )
            registered = [
                (entity.unique_id, entity.disabled_by is None)
                for entity in catalog.registry.entities.values()
                if entity.domain == platform
            ]
            assert registered == expected


async def test_enum_state_and_sensor_metadata(
    hass: HomeAssistant, senso: LoadedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expose stable state keys and keep total_heat_delivered immune to kW display."""
    now = 100.0
    monkeypatch.setattr(sensor_module, "monotonic", lambda: now)

    senso.publish(status=0xFFFF, core_temperature=60, controller_heat_output=12)
    await hass.async_block_till_done()

    status = senso.state("sensor", "status")
    assert status.state == UNRECOGNIZED_STATE
    assert status.attributes["device_class"] == SensorDeviceClass.ENUM
    assert "door_open" in status.attributes["options"]
    assert "icon" not in status.attributes
    registered_status = senso.registry.async_get(status.entity_id)
    assert registered_status is not None
    assert registered_status.translation_key == "status"
    assert registered_status.device_id is not None
    device = dr.async_get(hass).async_get(registered_status.device_id)
    assert device is not None
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, ADDRESS.upper())}

    heat = senso.state("sensor", "heat_output")
    assert heat.attributes["device_class"] == SensorDeviceClass.POWER
    assert heat.attributes["unit_of_measurement"] == UnitOfPower.WATT
    assert float(heat.state) == pytest.approx(1200.0)

    now += 300.0
    senso.publish(status=0, draft=-12, core_temperature=60, controller_heat_output=12)
    draft = senso.state("sensor", "draft")
    assert draft.attributes["device_class"] == SensorDeviceClass.PRESSURE
    assert draft.attributes["unit_of_measurement"] == UnitOfPressure.PA

    total = senso.state("sensor", "total_heat_delivered")
    assert total.attributes["device_class"] == SensorDeviceClass.ENERGY
    assert total.attributes["unit_of_measurement"] == UnitOfEnergy.KILO_WATT_HOUR
    assert float(total.state) == pytest.approx(0.1)
    assert "icon" not in total.attributes

    # Switching heat_output to kW in HA must not corrupt total_heat_delivered.
    heat_id = senso.entity_id("sensor", "heat_output")
    assert heat_id is not None
    senso.registry.async_update_entity_options(
        heat_id, "sensor", {"unit_of_measurement": "kW"}
    )
    now += 300.0
    senso.publish(status=0, draft=-12, core_temperature=60, controller_heat_output=12)
    await hass.async_block_till_done()
    total = senso.state("sensor", "total_heat_delivered")
    assert total.attributes["device_class"] == SensorDeviceClass.ENERGY
    assert total.attributes["unit_of_measurement"] == UnitOfEnergy.KILO_WATT_HOUR
    assert float(total.state) == pytest.approx(0.2)
    assert "icon" not in total.attributes

    icons = (await icon.async_get_icons(hass, "entity", {DOMAIN}))[DOMAIN]
    assert icons["sensor"]["status"]["default"] == "mdi:information-outline"
    assert icons["sensor"]["total_heat_delivered"]["default"] == "mdi:fire"
    assert icons["sensor"]["burn_history_1"]["default"] == "mdi:history"
    assert icons["select"]["heat_control_mode"]["default"] == "mdi:tune-variant"


async def test_total_heat_integrates_restores_and_works_without_heat_output(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Integrate calibrated heat output even when heat_output is disabled."""
    now = 1000.0
    monkeypatch.setattr(sensor_module, "monotonic", lambda: now)
    monkeypatch.setattr(sensor_module, "time", lambda: 5000.0)
    monkeypatch.setattr(
        sensor_module.TotalHeatDeliveredSensor,
        "async_get_last_extra_data",
        AsyncMock(
            return_value=sensor_module._TotalHeatStoredData(  # noqa: SLF001
                12.5, UnitOfEnergy.KILO_WATT_HOUR, {}
            )
        ),
    )
    async with _setup_catalog(hass, SENSO, disabled=("heat_output",)) as catalog:
        assert catalog.entity_id("sensor", "heat_output") is not None
        assert catalog.entity_id("sensor", "total_heat_delivered") is not None
        assert (
            catalog.state("sensor", "total_heat_delivered").state == STATE_UNAVAILABLE
        )

        # First sample starts at restored total (pre-calibration fallback to 10264).
        catalog.publish(core_temperature=60, controller_heat_output=10)
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(12.5)

        # Zero elapsed time adds nothing.
        catalog.publish(core_temperature=60, controller_heat_output=30)
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(12.5)

        # 30 minutes from 3000 W to 1000 W -> average 2 kW * 0.5 h = 1.0 kWh.
        now += 1800.0
        catalog.publish(core_temperature=60, controller_heat_output=10)
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(13.5)

        # Negative and zero readings clamp to zero and skip duplicate state writes.
        writes: list[str] = []
        total_id = catalog.entity_id("sensor", "total_heat_delivered")
        assert total_id is not None

        @callback
        def is_total(data: Mapping[str, object]) -> bool:
            return data["entity_id"] == total_id

        @callback
        def record(event: Event) -> None:
            writes.append(event.event_type)

        now += 300.0
        catalog.publish(
            core_temperature=60, controller_heat_output=0xFFFE
        )  # -200 W clamps to 0 W; +0.042 kWh ramp
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(13.542)
        await hass.async_block_till_done()
        for event_type in (EVENT_STATE_CHANGED, EVENT_STATE_REPORTED):
            hass.bus.async_listen(event_type, record, event_filter=is_total)
        now += 300.0
        catalog.publish(core_temperature=60, controller_heat_output=0)
        now += 300.0
        catalog.publish(core_temperature=60, controller_heat_output=0)
        await hass.async_block_till_done()
        assert writes == []
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(13.542)

        # Outage resets sample timestamp so downtime is not integrated.
        catalog.owner.async_set_update_error(UpdateFailed("offline"))
        assert (
            catalog.state("sensor", "total_heat_delivered").state == STATE_UNAVAILABLE
        )
        now += 3600.0
        catalog.publish(core_temperature=60, controller_heat_output=20)
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(13.542)

        # Missing core or fallback register hides the total again.
        catalog.publish(status=0)
        assert (
            catalog.state("sensor", "total_heat_delivered").state == STATE_UNAVAILABLE
        )


@pytest.mark.parametrize(
    "extra",
    [
        None,
        sensor_module._HeatCalibrationStoredData({}),  # noqa: SLF001
        SensorExtraStoredData("not-a-number", UnitOfEnergy.KILO_WATT_HOUR),
        *(
            sensor_module._TotalHeatStoredData(  # noqa: SLF001
                bad_value, UnitOfEnergy.KILO_WATT_HOUR, {}
            )
            for bad_value in ("not-a-number", float("nan"), -1.0, True, None)
        ),
    ],
)
async def test_total_heat_ignores_invalid_restored_values(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, extra: object
) -> None:
    """Ignore corrupt or non-finite restored values and start cleanly from zero."""
    monkeypatch.setattr(
        sensor_module.TotalHeatDeliveredSensor,
        "async_get_last_extra_data",
        AsyncMock(return_value=extra),
    )
    async with _setup_catalog(hass, SENSO) as catalog:
        catalog.publish(core_temperature=60, controller_heat_output=12)
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(0.0)


async def test_total_heat_restores_before_subscribing_to_coordinator(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restore the saved total before attaching coordinator listeners."""
    profile = load_profile(SENSO).entities
    core_reg = profile["core_temperature"].register
    heat_reg = profile["controller_heat_output"].register

    async def yielding_restore(
        self: sensor_module.TotalHeatDeliveredSensor,
    ) -> sensor_module._TotalHeatStoredData:
        # Simulate a coordinator update arriving while restore awaits; since the
        # listener isn't registered yet, it must not write a bogus 0.0 kWh state.
        self.coordinator.async_set_updated_data({core_reg: 60, heat_reg: 20})
        return sensor_module._TotalHeatStoredData(  # noqa: SLF001
            12.5, UnitOfEnergy.KILO_WATT_HOUR, {}
        )

    monkeypatch.setattr(
        sensor_module.TotalHeatDeliveredSensor,
        "async_get_last_extra_data",
        yielding_restore,
    )
    async with _setup_catalog(hass, SENSO) as catalog:
        assert float(
            catalog.state("sensor", "total_heat_delivered").state
        ) == pytest.approx(12.5)


async def test_senso_heat_output_calibrated_room_sensor_lag_glass_and_restore(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test shared Senso estimator, room sensor updates, persistence, and fast-tier isolation."""
    now = 0.0
    wall = 10_000.0
    monkeypatch.setattr(sensor_module, "monotonic", lambda: now)
    monkeypatch.setattr(sensor_module, "time", lambda: wall)
    hass.states.async_set(
        "sensor.living_room_temp",
        "22.0",
        {"unit_of_measurement": UnitOfTemperature.CELSIUS},
    )
    restored_cal = {
        "core_cold": 25.0,
        "core_bias": 3.0,
        "room_entity_id": "sensor.living_room_temp",
        "shell_dt": 20.0,
        "saved_at": 9_000.0,
    }
    monkeypatch.setattr(
        sensor_module.HeatOutputSensor,
        "async_get_last_extra_data",
        AsyncMock(
            return_value=sensor_module._HeatCalibrationStoredData(  # noqa: SLF001
                restored_cal
            )
        ),
    )
    monkeypatch.setattr(
        sensor_module.TotalHeatDeliveredSensor,
        "async_get_last_extra_data",
        AsyncMock(
            return_value=sensor_module._TotalHeatStoredData(  # noqa: SLF001
                5.0, UnitOfEnergy.KILO_WATT_HOUR, restored_cal
            )
        ),
    )
    async with _setup_catalog(
        hass,
        SENSO,
        options={
            CONF_ROOM_TEMPERATURE_ENTITY: "sensor.living_room_temp",
            CONF_STONE_THERMAL_LAG: 1.0,
            CONF_FIREBOX_GLASS_AREA: 0.25,
            CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_DOUBLE,
        },
        enabled=("controller_heat_charge", "controller_heat_output"),
    ) as catalog:
        # Medium-only always_notify must never promote fast tier to always_notify.
        catalog.owner._ensure_subscriptions()  # noqa: SLF001
        assert catalog.owner._always_tiers == frozenset({"medium"})  # noqa: SLF001

        # Raw diagnostic sensors still expose hardware registers 10262 and 10264.
        catalog.publish(
            status=0,
            core_temperature=25,
            firebox_temperature=24,
            controller_heat_charge=5,
            controller_heat_output=1,
            heat_output_reference=25,
            maximum_core_temperature=120,
        )
        assert float(catalog.state("sensor", "controller_heat_charge").state) == 5.0
        assert float(catalog.state("sensor", "controller_heat_output").state) == 100.0
        # Calibrated heat_charge ignores outer-shell lag (0% at cold core), while
        # heat_output decays smoothly from restored shell_dt=20°C: 2500*20/98 = 510 W.
        assert float(catalog.state("sensor", "heat_charge").state) == 0.0
        assert float(catalog.state("sensor", "heat_output").state) == 510.0

        # Identical state update skips duplicate HA state writes on HeatOutputSensor.
        heat_id = catalog.entity_id("sensor", "heat_output")
        assert heat_id is not None
        writes: list[str] = []

        @callback
        def is_heat(data: Mapping[str, object]) -> bool:
            return data["entity_id"] == heat_id

        @callback
        def record(event: Event) -> None:
            writes.append(event.event_type)

        await hass.async_block_till_done()
        for event_type in (EVENT_STATE_CHANGED, EVENT_STATE_REPORTED):
            hass.bus.async_listen(event_type, record, event_filter=is_heat)
        catalog.publish(
            status=0,
            core_temperature=25,
            firebox_temperature=24,
            controller_heat_charge=5,
            controller_heat_output=1,
            heat_output_reference=25,
            maximum_core_temperature=120,
        )
        await hass.async_block_till_done()
        assert writes == []

        # Room temperature change immediately recalculates heat_charge, heat_output, and total.
        now += 30.0
        hass.states.async_set(
            "sensor.living_room_temp",
            "18.0",
            {"unit_of_measurement": UnitOfTemperature.CELSIUS},
        )
        await hass.async_block_till_done()
        assert len(writes) == 1
        assert float(catalog.state("sensor", "heat_charge").state) == 4.0
        assert float(catalog.state("sensor", "heat_output").state) == 490.0

        # Persisted extra_restore_state_data includes calibration on both entities.
        component = hass.data["entity_components"][Platform.SENSOR]
        heat_entity = component.get_entity(heat_id)
        total_id = catalog.entity_id("sensor", "total_heat_delivered")
        assert total_id is not None
        total_entity = component.get_entity(total_id)
        assert isinstance(heat_entity, sensor_module.HeatOutputSensor)
        assert isinstance(total_entity, sensor_module.TotalHeatDeliveredSensor)
        heat_extra = heat_entity.extra_restore_state_data
        assert heat_extra is not None
        assert heat_extra.as_dict()["calibration"]["core_bias"] == 3.0
        total_extra = total_entity.extra_restore_state_data
        assert total_extra.as_dict()["calibration"]["core_cold"] == 25.0


async def test_heat_output_uncalibrated_extra_data_is_none(
    hass: HomeAssistant, senso: LoadedCatalog
) -> None:
    """Skip persisting extra calibration data until calibration or shell lag exists."""
    heat_id = senso.entity_id("sensor", "heat_output")
    assert heat_id is not None
    heat_entity = hass.data["entity_components"][Platform.SENSOR].get_entity(heat_id)
    assert isinstance(heat_entity, sensor_module.HeatOutputSensor)
    assert heat_entity.extra_restore_state_data is None


async def test_entity_id_rename_in_place_without_reloading(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rename all entities in place, including heat_output, without reloading."""
    for entity_cls in (
        sensor_module.FumisAirSensor,
        sensor_module.HeatChargeSensor,
        sensor_module.HeatOutputSensor,
        sensor_module.TotalHeatDeliveredSensor,
        binary_sensor_module.FumisAirBinarySensor,
        button_module.FumisAirButton,
        number_module.FumisAirNumber,
        FumisAirSelect,
        switch_module.FumisAirSwitch,
    ):
        assert not entity_helper._entity_class_requires_readd(entity_cls)  # noqa: SLF001
    async with _setup_catalog(
        hass,
        SENSO,
        access=ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        enabled=("reset_service_timer",),
    ) as catalog:
        schedule_reload = Mock()
        monkeypatch.setattr(
            hass.config_entries, "async_schedule_reload", schedule_reload
        )
        catalog.publish(
            status=0,
            core_temperature=60,
            controller_heat_charge=40,
            controller_heat_output=12,
            reset_service_timer=20,
        )
        await hass.async_block_till_done()

        status_id = catalog.entity_id("sensor", "status")
        button_id = catalog.entity_id("button", "reset_service_timer")
        total_id = catalog.entity_id("sensor", "total_heat_delivered")
        charge_id = catalog.entity_id("sensor", "heat_charge")
        heat_id = catalog.entity_id("sensor", "heat_output")
        assert status_id and button_id and total_id and charge_id and heat_id

        catalog.registry.async_update_entity(
            status_id, new_entity_id="sensor.fireplace_status"
        )
        catalog.registry.async_update_entity(
            button_id, new_entity_id="button.fireplace_reset_service"
        )
        catalog.registry.async_update_entity(
            total_id, new_entity_id="sensor.fireplace_total_heat"
        )
        catalog.registry.async_update_entity(
            charge_id, new_entity_id="sensor.fireplace_heat_charge"
        )
        catalog.registry.async_update_entity(
            heat_id, new_entity_id="sensor.fireplace_heat_output"
        )
        await hass.async_block_till_done()
        assert hass.states.get("sensor.fireplace_status") is not None
        assert hass.states.get("button.fireplace_reset_service") is not None
        assert hass.states.get("sensor.fireplace_total_heat") is not None
        assert hass.states.get("sensor.fireplace_heat_charge") is not None
        assert hass.states.get("sensor.fireplace_heat_output") is not None
        schedule_reload.assert_not_called()


async def test_unchanged_inputs_skip_state_writes(
    hass: HomeAssistant, senso: LoadedCatalog
) -> None:
    """Write a state only when its own readings or availability change."""
    entity_id = senso.entity_id("sensor", "status")
    writes: list[str] = []

    @callback
    def is_status(data: Mapping[str, object]) -> bool:
        return data["entity_id"] == entity_id

    @callback
    def record(event: Event) -> None:
        writes.append(event.event_type)

    for event_type in (EVENT_STATE_CHANGED, EVENT_STATE_REPORTED):
        hass.bus.async_listen(event_type, record, event_filter=is_status)
    # Another reading changes, but status does not.
    senso.publish(status=0, draft=-12)
    senso.publish(status=0, draft=-13)
    await hass.async_block_till_done()
    assert writes == [EVENT_STATE_CHANGED]

    senso.owner.async_set_update_error(UpdateFailedUnreachable("Bluetooth link lost"))
    senso.owner.async_set_update_error(UpdateFailedUnreachable("Bluetooth link lost"))
    await hass.async_block_till_done()
    assert writes == [EVENT_STATE_CHANGED] * 2
    assert senso.state("sensor", "status").state == STATE_UNAVAILABLE


async def test_maintenance_state_leaves_readings_unwritten(
    hass: HomeAssistant, senso: LoadedCatalog
) -> None:
    """Only maintenance actions follow standby and a running actuator test."""
    entity_id = senso.entity_id("sensor", "draft")
    writes: list[str] = []

    @callback
    def is_draft(data: Mapping[str, object]) -> bool:
        return data["entity_id"] == entity_id

    @callback
    def record(event: Event) -> None:
        writes.append(event.event_type)

    senso.publish(status=0, draft=-12)
    await hass.async_block_till_done()
    for event_type in (EVENT_STATE_CHANGED, EVENT_STATE_REPORTED):
        hass.bus.async_listen(event_type, record, event_filter=is_draft)
    senso.publish(status=2, draft=-12)
    senso.owner._actuator_test.active_channel = 1  # noqa: SLF001
    senso.owner.async_update_listeners()
    await hass.async_block_till_done()
    assert writes == []


async def test_unrecognized_setting_can_be_replaced(hass: HomeAssistant) -> None:
    """Keep a select with an unknown stored code available for a valid choice."""
    async with _setup_catalog(hass, SENSO, enabled=("controller_language",)) as catalog:
        catalog.publish(controller_language=0x7FFF)
        assert catalog.state("select", "controller_language").state == STATE_UNKNOWN
        catalog.publish()
        assert catalog.state("select", "controller_language").state == STATE_UNAVAILABLE


async def test_presets_keep_their_rounding(senso: LoadedCatalog) -> None:
    """Keep the controller's rounded preset selection after translating labels."""
    senso.publish(display_brightness=40)
    setting = senso.state("select", "display_brightness")
    assert setting.state == "medium"
    assert "medium" in setting.attributes["options"]


async def test_select_rejects_invalid_option(senso: LoadedCatalog) -> None:
    """Report the unknown option in the validation error."""
    owner = senso.owner
    setting = FumisAirSelect(owner.config_entry, owner.catalog["fuel_type"])

    with pytest.raises(ServiceValidationError) as raised:
        await setting.async_select_option("not_an_option")

    error = raised.value
    assert error.translation_domain == DOMAIN
    assert error.translation_key == "unsupported_option"
    assert error.translation_placeholders == {"option": "not_an_option"}


async def test_airmaster_state_depends_on_controller_mode(hass: HomeAssistant) -> None:
    """Expose only currently supported power levels and the AirMaster air setting."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    async with _setup_catalog(
        hass,
        AIR,
        access=ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
        enabled=(
            "active_room_temperature_setpoint",
            "draft_compensation_reference",
            "draft_compensation_update_interval",
            "heat_control_mode",
            "overheating_trigger_margin",
            "power_level",
            "supply_voltage",
        ),
    ) as catalog:
        assert catalog.entity_id("sensor", "total_heat_delivered") is None
        catalog.publish(
            active_room_temperature_setpoint=200,
            draft_compensation_reference=120,
            draft_compensation_update_interval=0,
            heat_control_mode=0x0300,
            manual_air_intake=0x100 | 50,
            overheating_trigger_margin=40,
            power_level=2,
            supply_voltage=240,
        )
        assert float(catalog.state("number", "manual_air_intake").state) == 0
        assert catalog.state("switch", "automatic_air_intake").state == STATE_ON
        setting = catalog.state("number", "draft_compensation_update_interval")
        assert setting.attributes["zero_means"] == "off"
        margin = catalog.state("number", "overheating_trigger_margin")
        assert margin.attributes["device_class"] == NumberDeviceClass.TEMPERATURE_DELTA
        assert margin.attributes["unit_of_measurement"] == UnitOfTemperature.CELSIUS
        assert float(margin.state) == pytest.approx(40.0)
        active_setpoint = catalog.state("sensor", "active_room_temperature_setpoint")
        assert (
            active_setpoint.attributes["device_class"] == SensorDeviceClass.TEMPERATURE
        )
        assert (
            active_setpoint.attributes["unit_of_measurement"]
            == UnitOfTemperature.FAHRENHEIT
        )
        assert float(active_setpoint.state) == pytest.approx(68.0)
        draft_ref = catalog.state("number", "draft_compensation_reference")
        assert draft_ref.attributes["device_class"] == NumberDeviceClass.PRESSURE
        assert float(draft_ref.state) == pytest.approx(12.0)
        assert (
            catalog.state("sensor", "supply_voltage").attributes["device_class"]
            == SensorDeviceClass.VOLTAGE
        )
        power = catalog.state("select", "power_level")
        assert power.state == "power_level_2"
        assert list(power.attributes["options"]) == [
            "power_level_1",
            "power_level_2",
            "power_level_3",
        ]
        catalog.publish(heat_control_mode=0x0310, power_level=2)
        assert catalog.state("select", "power_level").state == STATE_UNAVAILABLE
        mode = catalog.state("select", "heat_control_mode")
        assert mode.state == STATE_UNKNOWN
        assert list(mode.attributes["options"]) == ["fixed_power"]


async def test_senso_automatic_air_preserves_position(senso: LoadedCatalog) -> None:
    """Report the last manual position in automatic mode and keep bad words writable."""
    senso.publish(manual_air_intake=0x100 | 60, regulator_position=60)
    assert float(senso.state("number", "manual_air_intake").state) == 50
    assert float(senso.state("sensor", "regulator_position").state) == 50

    senso.publish(manual_air_intake=0x100)
    assert float(senso.state("number", "manual_air_intake").state) == 0

    # Extra high bits and out-of-range position keep the switch usable and the number
    # writable (state unknown) so a bad register word can be overwritten to recover.
    senso.publish(manual_air_intake=0x200, regulator_position=0)
    assert senso.state("switch", "automatic_air_intake").state == STATE_OFF
    assert senso.state("number", "manual_air_intake").state == STATE_UNKNOWN
    assert senso.state("sensor", "regulator_position").state == STATE_UNAVAILABLE

    senso.publish()
    assert senso.state("switch", "automatic_air_intake").state == STATE_UNAVAILABLE
    assert senso.state("number", "manual_air_intake").state == STATE_UNAVAILABLE


async def test_room_temperature_control_and_live_limits(hass: HomeAssistant) -> None:
    """Use the controller's switch mask and live setpoint bounds when available."""
    async with _setup_catalog(
        hass, SENSO, enabled=("room_temperature_control", "room_temperature_setpoint")
    ) as catalog:
        catalog.publish(
            room_temperature_control=1,
            room_temperature_setpoint=215,
            minimum_room_temperature_setpoint=160,
            maximum_room_temperature_setpoint=240,
        )
        assert catalog.state("switch", "room_temperature_control").state == STATE_OFF
        setpoint = catalog.state("number", "room_temperature_setpoint")
        assert float(setpoint.state) == pytest.approx(21.5)
        assert (setpoint.attributes["min"], setpoint.attributes["max"]) == (16, 24)

        catalog.publish(
            room_temperature_control=3,
            room_temperature_setpoint=240,
            minimum_room_temperature_setpoint=160,
            maximum_room_temperature_setpoint=230,
        )
        assert catalog.state("switch", "room_temperature_control").state == STATE_ON
        setpoint = catalog.state("number", "room_temperature_setpoint")
        assert setpoint.state == STATE_UNKNOWN
        assert (setpoint.attributes["min"], setpoint.attributes["max"]) == (16, 23)

        catalog.publish(room_temperature_setpoint=220)
        assert (
            catalog.state("switch", "room_temperature_control").state
            == STATE_UNAVAILABLE
        )
        setpoint = catalog.state("number", "room_temperature_setpoint")
        assert setpoint.state == STATE_UNAVAILABLE
        # Keep the last-known live bounds while unavailable to avoid registry churn.
        assert (setpoint.attributes["min"], setpoint.attributes["max"]) == (16, 23)


async def test_capabilities_preserved_across_reload(
    hass: HomeAssistant,
) -> None:
    """Preserve stored fuel_type options and setpoint limits across reload."""
    entry = make_entry(model=SENSO, state=ConfigEntryState.LOADED)
    await hass.config_entries.async_add(entry)
    registry = await async_load_registries(hass)
    await restore_state.async_load(hass, load_empty=True)
    profile = load_profile(SENSO)
    owner = entry.runtime_data = FumisAirCoordinator(hass, entry, profile)
    owner.device_info = device_info(entry, None)
    owner.update_interval = None
    registry.async_get_or_create(
        Platform.NUMBER,
        DOMAIN,
        f"{ADDRESS}_room_temperature_setpoint",
        config_entry=entry,
        disabled_by=None,
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    owner.async_set_updated_data(
        {
            profile.entities["fuel_type"].register: 2,
            profile.entities["fuel_profile_count"].register: 3,
            profile.entities["room_temperature_setpoint"].register: 200,
            profile.entities["minimum_room_temperature_setpoint"].register: 160,
            profile.entities["maximum_room_temperature_setpoint"].register: 240,
        }
    )
    await hass.async_block_till_done()
    fuel_id = registry.async_get_entity_id(
        Platform.SELECT, DOMAIN, f"{ADDRESS}_fuel_type"
    )
    setpoint_id = registry.async_get_entity_id(
        Platform.NUMBER, DOMAIN, f"{ADDRESS}_room_temperature_setpoint"
    )
    assert fuel_id and setpoint_id
    assert registry.async_get(fuel_id).capabilities == {  # type: ignore[union-attr]
        "options": ["soft_wood", "hard_wood", "pellets"]
    }
    assert registry.async_get(setpoint_id).capabilities["min"] == 16  # type: ignore[union-attr,index]
    assert registry.async_get(setpoint_id).capabilities["max"] == 24  # type: ignore[union-attr,index]

    # Unload and re-forward platforms with empty coordinator.data: capabilities stay intact.
    assert await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    owner = entry.runtime_data = FumisAirCoordinator(hass, entry, profile)
    owner.device_info = device_info(entry, None)
    owner.update_interval = None
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    assert registry.async_get(fuel_id).capabilities == {  # type: ignore[union-attr]
        "options": ["soft_wood", "hard_wood", "pellets"]
    }
    assert registry.async_get(setpoint_id).capabilities["min"] == 16  # type: ignore[union-attr,index]
    assert registry.async_get(setpoint_id).capabilities["max"] == 24  # type: ignore[union-attr,index]
    assert hass.states.get(fuel_id).state == STATE_UNAVAILABLE  # type: ignore[union-attr]
    assert hass.states.get(setpoint_id).state == STATE_UNAVAILABLE  # type: ignore[union-attr]
    assert await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def test_airmaster_mode_toggle_keeps_capabilities_stable(
    hass: HomeAssistant,
) -> None:
    """Toggling AirMaster heat_control_mode must not rewrite unavailable entity capabilities."""
    async with _setup_catalog(
        hass,
        AIR,
        enabled=("heat_control_mode", "power_level", "room_temperature_target"),
    ) as catalog:
        catalog.publish(
            heat_control_mode=0x0300,
            power_level=2,
            room_temperature_input_channel=1,
            room_temperature_target=210,
            minimum_room_temperature_setpoint=160,
            maximum_room_temperature_setpoint=260,
        )
        await hass.async_block_till_done()
        power_id = catalog.entity_id("select", "power_level")
        target_id = catalog.entity_id("number", "room_temperature_target")
        assert power_id and target_id
        power_caps = dict(catalog.registry.async_get(power_id).capabilities or {})  # type: ignore[union-attr]
        assert power_caps == {
            "options": ["power_level_1", "power_level_2", "power_level_3"]
        }

        catalog.publish(
            heat_control_mode=0x0310,
            power_level=2,
            room_temperature_input_channel=1,
            room_temperature_target=210,
            minimum_room_temperature_setpoint=160,
            maximum_room_temperature_setpoint=260,
        )
        await hass.async_block_till_done()
        assert catalog.state("select", "power_level").state == STATE_UNAVAILABLE
        assert catalog.registry.async_get(power_id).capabilities == power_caps  # type: ignore[union-attr]
        target_caps = dict(catalog.registry.async_get(target_id).capabilities or {})  # type: ignore[union-attr]
        assert (target_caps["min"], target_caps["max"]) == (16, 26)

        catalog.publish(
            heat_control_mode=0x0300,
            power_level=2,
            room_temperature_input_channel=1,
            room_temperature_target=210,
            minimum_room_temperature_setpoint=160,
            maximum_room_temperature_setpoint=260,
        )
        await hass.async_block_till_done()
        assert (
            catalog.state("number", "room_temperature_target").state
            == STATE_UNAVAILABLE
        )
        assert catalog.registry.async_get(target_id).capabilities == target_caps  # type: ignore[union-attr]


async def test_fault_word_sets_and_clears_active_errors(senso: LoadedCatalog) -> None:
    """Distinguish an active mask, a cleared mask, and a missing reading."""
    for word, state, errors in (
        (0x1001, STATE_ON, ["Firebox sensor open", "Unknown bit 12"]),
        (0, STATE_OFF, []),
    ):
        senso.publish(sensor_error=word)
        fault = senso.state("binary_sensor", "sensor_error")
        assert fault.state == state
        assert fault.attributes["active_errors"] == errors

    senso.publish()
    assert senso.state("binary_sensor", "sensor_error").state == STATE_UNAVAILABLE


async def test_fuel_selection_needs_reported_profiles(senso: LoadedCatalog) -> None:
    """Keep an unknown selection distinct from missing profiles or a failed poll."""
    senso.publish(fuel_type=2, fuel_profile_count=3)
    fuel = senso.state("select", "fuel_type")
    assert fuel.state == "hard_wood"
    assert fuel.attributes["options"] == ["soft_wood", "hard_wood", "pellets"]

    senso.publish(fuel_type=0, fuel_profile_count=2)
    assert senso.state("select", "fuel_type").state == STATE_UNKNOWN

    senso.owner.async_set_update_error(UpdateFailed("Controller offline"))
    assert senso.state("select", "fuel_type").state == STATE_UNAVAILABLE

    senso.publish(fuel_type=1)
    assert senso.state("select", "fuel_type").state == STATE_UNAVAILABLE


async def test_service_timer_button_requires_standby_and_write_access(
    hass: HomeAssistant,
) -> None:
    """Do not offer invalid maintenance actions or permit writes in view-only mode."""
    async with _setup_catalog(
        hass,
        SENSO,
        access=ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        enabled=("reset_event_records", "reset_service_timer", "actuator_test"),
    ) as catalog:
        for status, countdown in ((1, 20), (0, 0)):
            catalog.publish(status=status, reset_service_timer=countdown)
            assert (
                catalog.state("button", "reset_service_timer").state
                == STATE_UNAVAILABLE
            )

        catalog.publish(status=0, reset_service_timer=20)
        button = catalog.state("button", "reset_service_timer")
        assert button.state != STATE_UNAVAILABLE
        assert catalog.state("select", "actuator_test").state == "off"
        catalog.owner._actuator_test.active_channel = 1  # noqa: SLF001
        catalog.owner.async_update_listeners()
        assert catalog.state("select", "actuator_test").state == "motor_1"
        catalog.owner._actuator_test.active_channel = 0  # noqa: SLF001
        # Fast status updates immediately mark slow maintenance buttons unavailable.
        catalog.publish(status=2, reset_service_timer=20)
        assert catalog.state("button", "reset_service_timer").state == STATE_UNAVAILABLE
        assert catalog.state("select", "actuator_test").state == STATE_UNAVAILABLE

        # Going offline while already unavailable outside standby writes no state.
        button_writes: list[str] = []

        @callback
        def is_button(data: Mapping[str, object]) -> bool:
            return data["entity_id"] == button.entity_id

        @callback
        def record_button(event: Event) -> None:
            button_writes.append(event.event_type)

        await hass.async_block_till_done()
        unsub_writes = [
            hass.bus.async_listen(event_type, record_button, event_filter=is_button)
            for event_type in (EVENT_STATE_CHANGED, EVENT_STATE_REPORTED)
        ]
        catalog.owner.async_set_update_error(UpdateFailedUnreachable("offline"))
        await hass.async_block_till_done()
        for unsub in unsub_writes:
            unsub()
        assert button_writes == []

        catalog.publish(status=0, reset_service_timer=20)
        with pytest.raises(ServiceValidationError) as raised:
            await hass.services.async_call(
                Platform.BUTTON,
                "press",
                target={"entity_id": button.entity_id},
                blocking=True,
            )
        assert raised.value.translation_key == "write_access_disabled"


async def test_manual_air_duration_device_class(hass: HomeAssistant) -> None:
    """Expose the manual-air timer as a duration in its native seconds."""
    async with _setup_catalog(
        hass,
        SENSO,
        access=ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        enabled=("manual_air_duration",),
    ) as catalog:
        catalog.publish(manual_air_duration=120)
        timer = catalog.state("number", "manual_air_duration")
        assert float(timer.state) == 120
        assert timer.attributes["device_class"] == NumberDeviceClass.DURATION
        assert timer.attributes["unit_of_measurement"] == UnitOfTime.SECONDS


async def test_control_actions_forward_values(
    hass: HomeAssistant, senso: LoadedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dispatch HA actions with the selected catalog entity and requested value."""
    senso.publish(manual_air_intake=60, fuel_type=1, fuel_profile_count=2)
    set_control = AsyncMock()
    monkeypatch.setattr(senso.owner, "async_set_control", set_control)

    for platform, key, action, data, value in (
        ("number", "manual_air_intake", "set_value", {"value": 75}, 75.0),
        ("select", "fuel_type", "select_option", {"option": "hard_wood"}, "hard_wood"),
        ("switch", "automatic_air_intake", "turn_on", {}, True),
        ("switch", "automatic_air_intake", "turn_off", {}, False),
    ):
        await hass.services.async_call(
            platform,
            action,
            data,
            target={"entity_id": senso.state(platform, key).entity_id},
            blocking=True,
        )
        set_control.assert_awaited_once_with(senso.owner.catalog[key], value)
        set_control.reset_mock()


def _patch_write_io(
    owner: FumisAirCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    *,
    words: dict[int, int] | None = None,
    write: object = None,
    read: object = None,
) -> None:
    """Stub BLE I/O on a real RegisterConnection so lock behavior stays live."""
    client = Mock(is_connected=True)
    client.disconnect = AsyncMock()
    owner.connection = RegisterConnection(
        AsyncMock(return_value=client), settle_seconds=0
    )

    async def default_write(
        _: Mock, address: bytes, value: bytes, **__: object
    ) -> None:
        assert words is not None
        words[int.from_bytes(address[:2])] = int.from_bytes(value[:2])

    async def default_read(
        _: Mock, registers: Iterable[int], **__: object
    ) -> dict[int, int]:
        assert words is not None
        return {address: words[address] for address in registers}

    monkeypatch.setattr(ble_module, "write_encoded_register", write or default_write)
    monkeypatch.setattr(ble_module, "read_registers", read or default_read)
    monkeypatch.setattr(owner, "async_request_refresh", AsyncMock())


async def test_write_shows_the_read_back_state_when_the_action_returns(
    hass: HomeAssistant, senso: LoadedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write the new state before the frontend's optimistic state times out."""
    owner = senso.owner
    register = owner.catalog["beeper_volume"].register
    senso.publish(beeper_volume=25)
    assert senso.state("select", "beeper_volume").state == "low"
    words = {register: 25}
    _patch_write_io(owner, monkeypatch, words=words)

    await hass.services.async_call(
        Platform.SELECT,
        "select_option",
        {"option": "high"},
        target={"entity_id": senso.state("select", "beeper_volume").entity_id},
        blocking=True,
    )
    assert words == {register: 75}
    assert senso.state("select", "beeper_volume").state == "high"


async def test_converted_number_service_snaps_to_native_step(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accept Fahrenheit room-temperature writes while keeping strict metric steps."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    async with _setup_catalog(
        hass, SENSO, enabled=("room_temperature_setpoint",)
    ) as catalog:
        owner = catalog.owner
        setpoint_reg = owner.catalog["room_temperature_setpoint"].register
        min_reg = owner.catalog["minimum_room_temperature_setpoint"].register
        max_reg = owner.catalog["maximum_room_temperature_setpoint"].register
        words = {setpoint_reg: 200, min_reg: 160, max_reg: 240}
        catalog.publish(
            room_temperature_setpoint=200,
            minimum_room_temperature_setpoint=160,
            maximum_room_temperature_setpoint=240,
        )
        _patch_write_io(owner, monkeypatch, words=words)

        entity_id = catalog.state("number", "room_temperature_setpoint").entity_id
        for fahrenheit, expected_raw in ((70.0, 211), (60.8, 160), (62.42, 169)):
            await hass.services.async_call(
                Platform.NUMBER,
                "set_value",
                {"value": fahrenheit},
                target={"entity_id": entity_id},
                blocking=True,
            )
            assert words[setpoint_reg] == expected_raw


async def test_metric_number_service_keeps_strict_step_validation(
    hass: HomeAssistant,
) -> None:
    """Keep exact native-step rejection when no unit conversion occurs."""
    async with _setup_catalog(
        hass, SENSO, enabled=("room_temperature_setpoint",)
    ) as catalog:
        catalog.publish(
            room_temperature_setpoint=200,
            minimum_room_temperature_setpoint=160,
            maximum_room_temperature_setpoint=240,
        )
        entity_id = catalog.state("number", "room_temperature_setpoint").entity_id
        with pytest.raises(ServiceValidationError) as raised:
            await hass.services.async_call(
                Platform.NUMBER,
                "set_value",
                {"value": 21.15},
                target={"entity_id": entity_id},
                blocking=True,
            )
        assert raised.value.translation_key == "number_step_mismatch"


async def test_actuator_select_service_allows_early_off_and_rejects_overlap(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Let select.select_option stop a running test early instead of queueing behind it."""
    async with _setup_catalog(
        hass,
        SENSO,
        access=ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
        enabled=("actuator_test",),
    ) as catalog:
        owner = catalog.owner
        catalog.publish(status=0)
        started = asyncio.Event()
        writes: list[tuple[int, int]] = []

        async def read(
            _: Mock, registers: Iterable[int], **__: object
        ) -> dict[int, int]:
            return dict.fromkeys(registers, 0)

        async def write(_: Mock, address: bytes, value: bytes, **__: object) -> None:
            pair = (int.from_bytes(address[:2]), int.from_bytes(value[:2]))
            writes.append(pair)
            if pair[1] != 0:
                started.set()

        _patch_write_io(owner, monkeypatch, write=write, read=read)

        entity_id = catalog.state("select", "actuator_test").entity_id
        run_test = asyncio.create_task(
            hass.services.async_call(
                Platform.SELECT,
                "select_option",
                {"option": "motor_1"},
                target={"entity_id": entity_id},
                blocking=True,
            )
        )
        async with asyncio.timeout(2):
            await started.wait()
            with pytest.raises(ServiceValidationError) as raised:
                await hass.services.async_call(
                    Platform.SELECT,
                    "select_option",
                    {"option": "motor_2"},
                    target={"entity_id": entity_id},
                    blocking=True,
                )
            assert raised.value.translation_key == "actuator_test_running"
            await hass.services.async_call(
                Platform.SELECT,
                "select_option",
                {"option": "off"},
                target={"entity_id": entity_id},
                blocking=True,
            )
            await run_test
        assert writes == [(11268, 0x11F4), (11268, 0)]


async def test_update_entity_refreshes_medium_and_slow_tiers(
    hass: HomeAssistant, senso: LoadedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual entity updates must poll the entity's own tier, not just fast."""
    owner = senso.owner
    monkeypatch.setattr(owner._debounced_refresh, "cooldown", 0)  # noqa: SLF001
    words = {
        owner.catalog["status"].register: 0,
        owner.catalog["core_temperature"].register: 42,
        owner.catalog["controller_heat_output"].register: 15,
        owner.catalog["heat_output_reference"].register: 25,
        owner.catalog["maximum_core_temperature"].register: 120,
        owner.catalog["burn_history_1"].register: 90,
    }
    polled_registers: list[tuple[int, ...]] = []

    async def read_batches(
        batches: Iterable[tuple[tuple[int, ...], bytes]],
        *,
        out: dict[int, int] | None = None,
        **__: object,
    ) -> dict[int, int]:
        result = {} if out is None else out
        regs: list[int] = []
        for batch, _ in batches:
            regs.extend(batch)
            for register in batch:
                result[register] = words.get(register, 0)
        polled_registers.append(tuple(regs))
        return result

    monkeypatch.setattr(owner.connection, "async_read_batches", read_batches)
    await owner.async_refresh()
    polled_registers.clear()

    # Medium sensor (core_temperature) polls medium; derived heat sensors poll medium + slow.
    words[owner.catalog["core_temperature"].register] = 55
    core_id = senso.entity_id("sensor", "core_temperature")
    assert core_id is not None
    await async_update_entity(hass, core_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert owner.catalog["core_temperature"].register in polled_registers[-1]
    assert float(senso.state("sensor", "core_temperature").state) == 55

    polled_registers.clear()
    total_id = senso.entity_id("sensor", "total_heat_delivered")
    assert total_id is not None
    await async_update_entity(hass, total_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert owner.catalog["controller_heat_output"].register in polled_registers[-1]
    assert owner.catalog["heat_output_reference"].register in polled_registers[-1]

    # Slow sensor (burn_history_1) polls slow.
    polled_registers.clear()
    words[owner.catalog["burn_history_1"].register] = 105
    burn_id = senso.entity_id("sensor", "burn_history_1")
    assert burn_id is not None
    await async_update_entity(hass, burn_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert owner.catalog["burn_history_1"].register in polled_registers[-1]
    assert float(senso.state("sensor", "burn_history_1").state) == 105


async def test_update_entity_on_slow_button_also_polls_status_tier(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Updating a slow maintenance button refreshes both its register and fast status."""
    async with _setup_catalog(
        hass,
        SENSO,
        access=ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
        enabled=("reset_service_timer",),
    ) as catalog:
        owner = catalog.owner
        monkeypatch.setattr(owner._debounced_refresh, "cooldown", 0)  # noqa: SLF001
        polled: list[tuple[int, ...]] = []
        status_reg = owner.catalog["status"].register
        timer_reg = owner.catalog["reset_service_timer"].register

        async def read_batches(
            batches: Iterable[tuple[tuple[int, ...], bytes]],
            *,
            out: dict[int, int] | None = None,
            **__: object,
        ) -> dict[int, int]:
            result = {} if out is None else out
            regs: list[int] = []
            for batch, _ in batches:
                regs.extend(batch)
                for reg in batch:
                    result[reg] = 20 if reg == timer_reg else 0
            polled.append(tuple(regs))
            return result

        monkeypatch.setattr(owner.connection, "async_read_batches", read_batches)
        await owner.async_refresh()
        polled.clear()

        button_id = catalog.entity_id("button", "reset_service_timer")
        assert button_id is not None
        await async_update_entity(hass, button_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert status_reg in polled[-1]
        assert timer_reg in polled[-1]


async def test_disabled_entity_async_update_does_not_mark_tiers_due(
    hass: HomeAssistant, senso: LoadedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignore manual async_update calls on disabled entities without dirtying tiers."""
    owner = senso.owner
    for tier in ("fast", "medium", "slow"):
        owner._next_poll[tier] = 9999.0  # noqa: SLF001
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)

    disabled_sensor = sensor_module.FumisAirSensor(
        owner.config_entry, owner.catalog["burn_history_2"]
    )
    disabled_sensor.registry_entry = senso.registry.async_get(
        senso.entity_id("sensor", "burn_history_2") or ""
    )
    assert not disabled_sensor.enabled
    await disabled_sensor.async_update()

    registers = sensor_module._senso_heat_registers(owner.catalog)  # noqa: SLF001
    assert registers is not None
    disabled_total = sensor_module.TotalHeatDeliveredSensor(
        owner.config_entry, registers, HeatOutputEstimator(HeatOutputConfig())
    )
    total_entry = senso.registry.async_get(
        senso.entity_id("sensor", "total_heat_delivered") or ""
    )
    assert total_entry is not None
    disabled_total.registry_entry = senso.registry.async_update_entity(
        total_entry.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    assert not disabled_total.enabled
    await disabled_total.async_update()

    refresh.assert_not_awaited()
    assert owner._next_poll["medium"] == 9999.0  # noqa: SLF001
    assert owner._next_poll["slow"] == 9999.0  # noqa: SLF001


async def test_display_bitmask_sensors_stay_within_ha_state_limit(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Full 16-bit display masks must fit inside HA's 255-character state limit."""
    caplog.set_level(logging.ERROR, logger="homeassistant.core")
    async with _setup_catalog(
        hass,
        SENSO,
        enabled=("available_display_mask", "display_sensor_mask"),
    ) as catalog:
        catalog.publish(available_display_mask=0xFFFF, display_sensor_mask=0xFFFF)
        for key in ("available_display_mask", "display_sensor_mask"):
            state = catalog.state("sensor", key).state
            assert state != STATE_UNKNOWN
            assert len(state) <= MAX_LENGTH_STATE_STATE
            assert "Unknown bits 10, 11, 12, 13, 14, 15" in state
    assert not caplog.records
