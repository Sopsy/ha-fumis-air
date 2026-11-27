"""Test registry migration and catalog entities against Home Assistant."""

from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import chain
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from custom_components.fumis_air import (
    PLATFORMS,
    async_migrate_entry,
    coordinator as coordinator_module,
)
from custom_components.fumis_air.const import (
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)
from custom_components.fumis_air.coordinator import FumisAirCoordinator
from custom_components.fumis_air.identity import device_info
from custom_components.fumis_air.parameters import (
    UNRECOGNIZED_STATE,
    advertisement_models,
    can_report_unrecognized_state,
    load_profile,
)
from custom_components.fumis_air.select import FumisAirSelect
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
    UnitOfEnergy,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    icon,
    restore_state,
    translation,
)
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from tests.homeassistant.support import ADDRESS, AIR, SENSO, make_entry

pytestmark = pytest.mark.asyncio


async def _load_registries(hass: HomeAssistant) -> er.EntityRegistry:
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    return er.async_get(hass)


@dataclass
class LoadedCatalog:
    """Publish readings and look up entities registered by the real HA platforms."""

    owner: FumisAirCoordinator
    registry: er.EntityRegistry

    def publish(self, **values: int) -> None:
        """Replace each poll group's data with the supplied words it subscribes to."""
        words = {
            self.owner.catalog[key].register: value for key, value in values.items()
        }
        for group in self.owner.coordinators.values():
            registers = chain.from_iterable(group.async_contexts())
            group.async_set_updated_data(
                {reg: words[reg] for reg in registers if reg in words}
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
    enabled: tuple[str, ...] = (),
    disabled: tuple[str, ...] = (),
) -> AsyncIterator[LoadedCatalog]:
    """Load the real entity platforms without running controller discovery."""
    entry = make_entry(model=model, access=access, state=ConfigEntryState.LOADED)
    await hass.config_entries.async_add(entry)
    registry = await _load_registries(hass)
    await restore_state.async_load(hass, load_empty=True)
    profile = await hass.async_add_executor_job(load_profile, model)
    owner = entry.runtime_data = FumisAirCoordinator(hass, entry, profile)
    owner.device_info = device_info(entry, None)
    for coordinator in owner.coordinators.values():
        coordinator.update_interval = None
    for key in (*enabled, *disabled):
        registry.async_get_or_create(
            profile.entities[key].platform,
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


async def test_migration_preserves_registered_entities(hass: HomeAssistant) -> None:
    """Migrate only this entry's unique IDs, without changing its entities."""
    entry = make_entry(version=1)
    other_entry = make_entry("aa:bb:cc:dd:ee:00", version=1)
    await hass.config_entries.async_add(entry)
    await hass.config_entries.async_add(other_entry)
    registry = await _load_registries(hass)
    legacy_unique_id = f"{DOMAIN}_{ADDRESS}_status"
    sensor = registry.async_get_or_create(
        "sensor", DOMAIN, legacy_unique_id, config_entry=entry
    )
    sensor = registry.async_update_entity(
        sensor.entity_id,
        new_entity_id="sensor.fireplace_status",
        name="Fireplace status",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    total = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}_{ADDRESS}_total_heat_delivered", config_entry=entry
    )
    current = registry.async_get_or_create(
        "sensor", DOMAIN, f"{ADDRESS}_heat_output", config_entry=entry
    )
    other = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_{other_entry.unique_id}_status",
        config_entry=other_entry,
    )

    await async_migrate_entry(hass, entry)
    assert entry.version == CONFIG_ENTRY_VERSION
    assert other_entry.version == 1
    await async_migrate_entry(hass, entry)

    migrated = registry.async_get("sensor.fireplace_status")
    assert migrated is not None
    assert migrated.unique_id == f"{ADDRESS}_status"
    assert migrated.id == sensor.id
    assert migrated.name == "Fireplace status"
    assert migrated.disabled_by is er.RegistryEntryDisabler.USER
    assert registry.async_get_entity_id("sensor", DOMAIN, legacy_unique_id) is None
    assert (
        registry.async_get_entity_id(
            "sensor", DOMAIN, f"{ADDRESS}_total_heat_delivered"
        )
        == total.entity_id
    )
    assert registry.async_get(current.entity_id) == current
    assert registry.async_get(other.entity_id) == other


async def test_migration_rejects_newer_entries(hass: HomeAssistant) -> None:
    """Don't change an entry written by a newer integration release."""
    entry = make_entry(version=CONFIG_ENTRY_VERSION + 1)
    await hass.config_entries.async_add(entry)

    with pytest.raises(ConfigEntryError) as err:
        await async_migrate_entry(hass, entry)
    assert err.value.translation_key == "newer_config_entry_version"
    assert entry.version == CONFIG_ENTRY_VERSION + 1


async def test_all_catalog_names_states_and_icons_are_valid(
    hass: HomeAssistant,
) -> None:
    """Every entity and option is translated and every icon targets a real entity."""
    strings = await translation.async_get_translations(hass, "en", "entity", {DOMAIN})
    icons = (await icon.async_get_icons(hass, "entity", {DOMAIN}))[DOMAIN]
    models = await hass.async_add_executor_job(advertisement_models)
    known_entities: set[tuple[str, str]] = {("sensor", "total_heat_delivered")}
    for model in models[None]:
        profile = await hass.async_add_executor_job(load_profile, model)
        for item in profile.entities.values():
            known_entities.add((item.platform, item.entity_key))
            key = f"component.{DOMAIN}.entity.{item.platform}.{item.entity_key}"
            assert strings[f"{key}.name"]
            if item.platform == "binary_sensor":
                assert strings[f"{key}.state_attributes.active_errors.name"]
            if item.zero_means is not None:
                assert strings[f"{key}.state_attributes.zero_means.name"]
                assert strings[
                    f"{key}.state_attributes.zero_means.state.{item.zero_means}"
                ]
            for attribute in item.attributes:
                assert strings[f"{key}.state_attributes.{attribute.key}.name"]
            if item.value_map is None:
                continue
            for option in item.value_map.values():
                assert strings[f"{key}.state.{option}"]
            if can_report_unrecognized_state(item):
                assert strings[f"{key}.state.{UNRECOGNIZED_STATE}"]
            else:
                assert f"{key}.state.{UNRECOGNIZED_STATE}" not in strings
    icon_entities = {
        (platform, entity_key)
        for platform, mapping in icons.items()
        for entity_key in mapping
    }
    assert icon_entities <= known_entities


@pytest.mark.parametrize("access", [None, ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY])
async def test_platforms_register_visible_catalog_in_order(
    hass: HomeAssistant, access: str | None
) -> None:
    """Preserve per-platform registration order, unique IDs, and enabled defaults."""
    async with _setup_catalog(hass, SENSO, access=access) as catalog:
        show_installer = access is not None
        assert (
            catalog.entity_id("button", "reset_event_records") is not None
        ) == show_installer
        for platform in PLATFORMS:
            expected = [
                (f"{ADDRESS}_{item.entity_key}", item.entity_registry_enabled_default)
                for item in catalog.owner.catalog.values()
                if item.platform == platform
                and (not item.installer_only or show_installer)
            ]
            if platform == Platform.SENSOR:
                expected.append((f"{ADDRESS}_total_heat_delivered", True))
            registered = [
                (entity.unique_id, entity.disabled_by is None)
                for entity in catalog.registry.entities.values()
                if entity.domain == platform
            ]
            assert registered == expected


async def test_enum_state_and_sensor_metadata(
    hass: HomeAssistant, senso: LoadedCatalog
) -> None:
    """Expose stable state keys and the expected sensor metadata."""
    senso.publish(status=0xFFFF, heat_output=12)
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
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, ADDRESS)}

    senso.publish(status=0, draft=-12, heat_output=12)
    draft = senso.state("sensor", "draft")
    assert draft.attributes["device_class"] == SensorDeviceClass.PRESSURE
    assert draft.attributes["unit_of_measurement"] == UnitOfPressure.PA

    total = senso.state("sensor", "total_heat_delivered")
    assert total.attributes["unit_of_measurement"] == UnitOfEnergy.KILO_WATT_HOUR
    assert "icon" not in total.attributes

    icons = (await icon.async_get_icons(hass, "entity", {DOMAIN}))[DOMAIN]
    assert icons["sensor"]["status"]["default"] == "mdi:information-outline"
    assert icons["sensor"]["total_heat_delivered"]["default"] == "mdi:fire"
    assert icons["sensor"]["burn_history_1"]["default"] == "mdi:history"
    assert icons["select"]["heat_control_mode"]["default"] == "mdi:tune-variant"


async def test_total_heat_requires_enabled_heat_output(hass: HomeAssistant) -> None:
    """Do not integrate a heat-output sensor that the user disabled."""
    async with _setup_catalog(hass, SENSO, disabled=("heat_output",)) as catalog:
        assert catalog.entity_id("sensor", "heat_output") is not None
        assert catalog.entity_id("sensor", "total_heat_delivered") is None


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
    # Another reading in the status group changes, but the status does not.
    senso.publish(status=0, draft=-12)
    senso.publish(status=0, draft=-13)
    await hass.async_block_till_done()
    assert writes == [EVENT_STATE_CHANGED]

    owner = senso.owner
    group = owner.coordinators[owner.catalog["status"].update_frequency]
    group.mark_unreachable(UpdateFailedUnreachable("Bluetooth link lost"))
    for _ in range(2):
        group.async_update_listeners()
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
    senso.owner.active_actuator_channel = 1
    senso.owner.coordinators["fast"].async_update_listeners()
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
    # HA's service validates the option first; exercise the integration's own error.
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
        assert (
            catalog.state("number", "draft_compensation_reference").attributes[
                "device_class"
            ]
            == NumberDeviceClass.PRESSURE
        )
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
        # Even without a configured room-temperature input, heat_control_mode stays
        # available so the user can return to fixed_power.
        mode = catalog.state("select", "heat_control_mode")
        assert mode.state == STATE_UNKNOWN
        assert list(mode.attributes["options"]) == ["fixed_power"]


async def test_senso_automatic_air_preserves_position(senso: LoadedCatalog) -> None:
    """Report the last manual position in automatic mode, but reject an invalid word."""
    senso.publish(manual_air_intake=0x100 | 60, regulator_position=60)
    assert float(senso.state("number", "manual_air_intake").state) == 50
    assert float(senso.state("sensor", "regulator_position").state) == 50

    senso.publish(manual_air_intake=0x100)
    assert float(senso.state("number", "manual_air_intake").state) == 0

    senso.publish(manual_air_intake=0x200, regulator_position=0)
    assert senso.state("switch", "automatic_air_intake").state == STATE_UNAVAILABLE
    assert senso.state("number", "manual_air_intake").state == STATE_UNAVAILABLE
    assert senso.state("sensor", "regulator_position").state == STATE_UNAVAILABLE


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
        # A setpoint outside the live limits stays available so it can be corrected.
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
        assert (setpoint.attributes["min"], setpoint.attributes["max"]) == (0, 50)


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

    owner = senso.owner
    fuel_updates = owner.coordinators[owner.catalog["fuel_type"].update_frequency]
    fuel_updates.async_set_update_error(UpdateFailed("Controller offline"))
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
        catalog.owner.active_actuator_channel = 1
        catalog.owner.coordinators["fast"].async_update_listeners()
        assert catalog.state("select", "actuator_test").state == "motor_1"
        catalog.owner.active_actuator_channel = 0
        # Fast status updates immediately mark slow maintenance buttons unavailable.
        catalog.owner.coordinators["fast"].async_set_updated_data(
            {catalog.owner.catalog["status"].register: 2}
        )
        assert catalog.state("button", "reset_service_timer").state == STATE_UNAVAILABLE
        assert catalog.state("select", "actuator_test").state == STATE_UNAVAILABLE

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


async def test_write_shows_the_read_back_state_when_the_action_returns(
    hass: HomeAssistant, senso: LoadedCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write the new state before the frontend's optimistic state times out."""
    owner = senso.owner
    register = owner.catalog["beeper_volume"].register
    senso.publish(beeper_volume=25)
    assert senso.state("select", "beeper_volume").state == "low"
    words = {register: 25}

    @asynccontextmanager
    async def transaction() -> AsyncIterator[Mock]:
        yield Mock()

    async def write(_: Mock, address: bytes, value: bytes) -> None:
        words[int.from_bytes(address[:2])] = int.from_bytes(value[:2])

    async def read(_: Mock, registers: Iterable[int]) -> dict[int, int]:
        return {address: words[address] for address in registers}

    monkeypatch.setattr(owner.connection, "async_transaction", transaction)
    monkeypatch.setattr(coordinator_module, "write_encoded_register", write)
    monkeypatch.setattr(coordinator_module, "read_registers", read)
    for group in owner.coordinators.values():
        monkeypatch.setattr(group, "async_request_refresh", AsyncMock())

    await hass.services.async_call(
        Platform.SELECT,
        "select_option",
        {"option": "high"},
        target={"entity_id": senso.state("select", "beeper_volume").entity_id},
        blocking=True,
    )
    assert words == {register: 75}
    assert senso.state("select", "beeper_volume").state == "high"
