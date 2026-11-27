"""Validate the bundled YAML model catalogs and their value decoding."""

from collections.abc import Callable, Mapping
from dataclasses import replace
import json
from pathlib import Path
from sys import float_info
from typing import Annotated, Literal, NotRequired, TypedDict

import probatio
import pytest
import yaml

from custom_components.fumis_air import parameters
from custom_components.fumis_air.number import _DEVICE_CLASS_BY_UNIT
from custom_components.fumis_air.parameters import (
    UNRECOGNIZED_STATE,
    ControllerEntityMetadata,
    advertisement_models,
    can_report_unrecognized_state,
    decode_catalog_attributes,
    decode_catalog_value,
    is_profile_cached,
    load_profile,
    models_for_advertisement,
    validated_raw_value,
)
from custom_components.fumis_air.protocol import (
    SERVICE_UUID,
    fan_position_percent,
    fan_register_value,
    fan_setting,
)
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.components.bluetooth.match import ble_device_matches
from homeassistant.components.number.const import (
    DEVICE_CLASS_UNITS as NUMBER_DC_UNITS,
    NumberDeviceClass,
)
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_STATE_CLASSES as SENSOR_DC_STATE_CLASSES,
    DEVICE_CLASS_UNITS as SENSOR_DC_UNITS,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import MAX_LENGTH_STATE_STATE
from tests.homeassistant.support import AIR, SENSO

_GROUPS = ("primary", "config", "diagnostic")
_LIMITED_ENTITIES = {"power_level", "fuel_profile_count"}
_SELECT_DEPENDENCIES = {
    "fuel_type": ("fuel_profile_count",),
    "power_level": ("heat_control_mode",),
    "heat_control_mode": ("power_level", "room_temperature_input_channel"),
}
_ROOM_TEMPERATURE_LIMITS = (
    "minimum_room_temperature_setpoint",
    "maximum_room_temperature_setpoint",
)


def _integer(value: object) -> int:
    if type(value) is not int:
        raise probatio.Invalid("expected an integer")
    return value


def _scale(value: object) -> int | float:
    if (type(value) is int or type(value) is float) and 0 < value <= float_info.max:
        return value
    raise probatio.Invalid("expected a finite positive scale")


_word: Callable[[object], int] = probatio.All(
    _integer, probatio.Range(min=0, max=0xFFFF)
)
_Int = Annotated[int, _integer]
_Word = Annotated[int, _word]
_Shift = Annotated[_Int, probatio.Range(min=0, max=15)]
_Scale = Annotated[int | float, _scale]


class _ModelDefinitionSchema(TypedDict):
    name: str
    profile: str
    advertised_names: list[str]
    languages: Annotated[list[str], probatio.Length(min=1)]


class _ModelIndexSchema(TypedDict):
    profiles: list[_ModelDefinitionSchema]


class _FanSchema(TypedDict):
    automatic_mask: _Word
    position_mask: _Word
    minimum_position: _Word
    maximum_position: _Word
    preserve_position_when_automatic: bool


class _MaintenanceSchema(TypedDict):
    standby_status: _Word
    temperature_minimum_c: _Int
    temperature_limit_c: _Int
    temperature_entities: Annotated[list[str], probatio.Length(min=1)]
    sensor_fault_entity: str


class _ActuatorTestSchema(TypedDict):
    level: _Word
    duration_seconds: Annotated[_Int, probatio.Range(min=1)]
    channel_shift: _Shift


class _ProtocolSchema(TypedDict):
    register_settle_seconds: _Scale
    firmware_registers: Annotated[list[_Word], probatio.Length(min=2, max=2)]
    power_level_count_shift: NotRequired[_Shift]
    air_control: _FanSchema
    maintenance: _MaintenanceSchema
    output_mode: _Word
    actuator_test: _ActuatorTestSchema


class _AttributeSchema(TypedDict):
    key: str
    register: _Word
    signed: NotRequired[bool]
    scale: NotRequired[_Scale]


class _CommandSchema(TypedDict):
    register: _Word | str
    value: _Word | Literal["current"]


class _ValidateSchema(TypedDict, total=False):
    min: _Int
    max: _Int


class _RawEntitySchema(TypedDict, total=False):
    register: _Word | str
    write_command: _Word | str
    entity_registry_enabled_default: bool
    update_frequency: Literal["slow", "medium", "fast"]
    signed: bool
    scale: _Scale
    native_unit_of_measurement: str | None
    platform: Literal["sensor", "binary_sensor", "number", "switch", "select", "button"]
    validate: _ValidateSchema
    value_map: dict[_Int, str]
    value_map_match: Literal["exact", "upper_bound"]
    value_mask: _Word
    bitmask_map: dict[_Int, str] | str
    zero_means: str
    device_class: str
    state_class: str
    suggested_display_precision: _Int
    installer_only: bool
    skip_maintenance_temperature_check: bool
    poll_dependencies: list[_Word | str]
    refresh_registers: list[_Word | str]
    refresh_tier: Literal["slow", "medium", "fast"]
    commands: list[_CommandSchema]
    disconnect: bool
    behavior: Literal["room_temperature", "air_control"]
    on_mask: _Word
    require_register: _Word | str
    require_mask: _Word
    action: Literal["actuator_test"]
    attributes: list[_AttributeSchema]


_MODELS_SCHEMA = probatio.TypedDictSchema(_ModelIndexSchema)
_ENTITY_SCHEMA = probatio.TypedDictSchema(_RawEntitySchema)
_PROTOCOL_SCHEMA = probatio.TypedDictSchema(_ProtocolSchema)


def _validate_entity_invariants(item: ControllerEntityMetadata) -> None:
    """Assert cross-field invariants on a loaded catalog entity."""
    platform = item.platform
    air_control = item.behavior == "air_control"
    if air_control:
        assert platform in {"sensor", "number", "switch"}
        assert item.on_mask is None
        assert item.scale == 1
    if item.behavior == "room_temperature":
        assert platform == "number"
    if item.action == "actuator_test":
        assert platform == "select" and 0 in (item.value_map or {})
    if item.skip_maintenance_temperature_check:
        assert platform == "number" and item.installer_only
    if item.native_unit_of_measurement is not None:
        assert platform in {"sensor", "number"}
    if platform == "number" or item.entity_key in _LIMITED_ENTITIES:
        assert item.min_value is not None and item.max_value is not None
    if item.min_value is not None and item.max_value is not None:
        assert item.min_value <= item.max_value
        if platform == "number":
            lower, upper = (-0x8000, 0x7FFF) if item.signed else (0, 0xFFFF)
            assert lower <= item.min_value and item.max_value <= upper
            if air_control:
                assert item.min_value >= 0 and item.max_value <= 100
    if platform == "binary_sensor":
        assert item.bitmask_map
    if platform == "select":
        assert item.value_map
    if platform == "switch" and not air_control:
        assert item.on_mask
    if platform == "button":
        assert item.commands
        for _, value in item.commands:
            if value == "current":
                assert item.has_limits
    if item.require_mask is not None:
        assert item.require_register is not None
    else:
        assert item.require_register is None
    if item.refresh_registers or item.refresh_tier is not None:
        assert platform in {"number", "select", "switch", "button"}


def _validate_profile_dependencies(
    entities: Mapping[str, ControllerEntityMetadata],
) -> None:
    """Assert every special control's referenced catalog entities exist."""
    heat_mode = entities.get("heat_control_mode")
    for key, item in entities.items():
        required: list[str] = []
        if item.platform == "select":
            required.extend(_SELECT_DEPENDENCIES.get(key, ()))
        if item.behavior == "room_temperature":
            required.extend(_ROOM_TEMPERATURE_LIMITS)
            if heat_mode is not None and heat_mode.register in item.poll_dependencies:
                required.append("room_temperature_input_channel")
        if item.action == "actuator_test":
            required.extend(("motor_error", "control_error"))
            required.extend(
                f"input_{channel}_configuration"
                for channel in item.value_map or {}
                if f"io_{channel}_mode" in entities
            )
        for name in required:
            dependency = entities[name]
            assert dependency.require_mask in (None, item.require_mask)


def test_bundled_profiles_satisfy_schema_and_invariants() -> None:
    """Validate every bundled YAML profile file against strict schemas and HA units."""
    profile_dir = Path(parameters.__file__).with_name("profiles")
    loader = parameters._YamlLoader  # noqa: SLF001
    index = _MODELS_SCHEMA(
        yaml.load(
            (profile_dir / "profiles.yaml").read_text(encoding="utf-8"), Loader=loader
        )
    )
    base_doc = yaml.load(
        (profile_dir / "common.yaml").read_text(encoding="utf-8"), Loader=loader
    )
    validated_files: set[str] = set()

    for model_row in index["profiles"]:
        filename = model_row["profile"]
        if filename not in validated_files:
            validated_files.add(filename)
            override_doc = yaml.load(
                (profile_dir / filename).read_text(encoding="utf-8"), Loader=loader
            )
            seen_keys: set[str] = set()
            for group in _GROUPS:
                merged = dict(base_doc.get(group, {}))
                for key, value in override_doc.get(group, {}).items():
                    prev = merged.get(key)
                    merged[key] = prev | value if isinstance(prev, dict) else value
                assert not seen_keys.intersection(merged)
                seen_keys.update(merged)
                for row in merged.values():
                    _ENTITY_SCHEMA(row)

        profile = load_profile(model_row["name"])
        assert is_profile_cached(model_row["name"])
        proto = _PROTOCOL_SCHEMA(profile.protocol)
        fan = proto["air_control"]
        assert fan["minimum_position"] < fan["maximum_position"]
        assert fan["automatic_mask"] and not (
            fan["automatic_mask"] & fan["position_mask"]
        )
        assert not any(
            pos & ~fan["position_mask"]
            for pos in range(fan["minimum_position"], fan["maximum_position"] + 1)
        )
        maint = proto["maintenance"]
        assert maint["temperature_minimum_c"] <= maint["temperature_limit_c"]
        for name in (
            "status",
            maint["sensor_fault_entity"],
            *maint["temperature_entities"],
        ):
            assert profile.entities[name].require_mask is None
        for name in maint["temperature_entities"]:
            assert not profile.entities[name].has_limits
        assert profile.entities["status"].value_map
        if "power_level" in profile.entities:
            assert "power_level_count_shift" in proto

        for item in profile.entities.values():
            _validate_entity_invariants(item)
            if item.platform == "sensor":
                dc = (
                    SensorDeviceClass.ENUM
                    if item.value_map is not None
                    else (
                        SensorDeviceClass(item.device_class)
                        if item.device_class
                        else None
                    )
                )
                sc = SensorStateClass(item.state_class) if item.state_class else None
                if dc in SENSOR_DC_UNITS:
                    assert item.native_unit_of_measurement in SENSOR_DC_UNITS[dc]
                if dc in SENSOR_DC_STATE_CLASSES and sc is not None:
                    assert sc in SENSOR_DC_STATE_CLASSES[dc]
                if item.bitmask_map is not None:
                    decoded_all = decode_catalog_value(item, 0xFFFF)
                    assert isinstance(decoded_all, str)
                    assert len(decoded_all) <= MAX_LENGTH_STATE_STATE
            elif item.platform == "number":
                dc_num = (
                    NumberDeviceClass(item.device_class)
                    if item.device_class
                    else _DEVICE_CLASS_BY_UNIT.get(
                        item.native_unit_of_measurement or ""
                    )
                )
                if dc_num in NUMBER_DC_UNITS:
                    assert item.native_unit_of_measurement in NUMBER_DC_UNITS[dc_num]

        _validate_profile_dependencies(profile.entities)


def test_advertisement_models_and_caching() -> None:
    """Index all models for unnamed, exact, and prefixed names, with per-model languages."""
    advertisement_models.cache_clear()
    parameters._controller_models.cache_clear()  # noqa: SLF001
    parameters._BASE_PROFILE_CACHE.clear()  # noqa: SLF001
    parameters._PROFILE_CACHE.clear()  # noqa: SLF001
    assert not is_profile_cached(AIR)
    models = [AIR, "Austroflamm Air+Control", "Barbas Opti-Air", SENSO]
    assert advertisement_models() == {
        None: models,
        "AirMaster": models,
        "Fumis AIR": models[:2],
        "Air+": models[1:2],
        "Senso": [SENSO],
    }
    assert models_for_advertisement(None) == models
    assert models_for_advertisement("Senso") == [SENSO]
    assert models_for_advertisement("Senso 1") == [SENSO]
    assert models_for_advertisement("Air+Control") == ["Austroflamm Air+Control"]
    assert models_for_advertisement("AirMaster-1234") == models
    assert models_for_advertisement("Fumis AIR 01") == models[:2]
    assert models_for_advertisement("Unknown") == []

    assert not is_profile_cached(AIR)
    air_profile = load_profile(AIR)
    assert is_profile_cached(AIR)
    # Models sharing airmaster.yaml reuse the parsed YAML cache without disk I/O,
    # while supplying their own controller_language index tables.
    assert is_profile_cached("Barbas Opti-Air")
    barbas_profile = load_profile("Barbas Opti-Air")
    austroflamm_profile = load_profile("Austroflamm Air+Control")
    senso_profile = load_profile(SENSO)
    assert barbas_profile is not air_profile
    assert barbas_profile.protocol is air_profile.protocol
    assert air_profile.entities["controller_language"].value_map == {
        0: "english",
        1: "slovenian",
        2: "german",
        3: "italian",
        4: "french",
        5: "spanish",
        6: "portuguese",
        7: "danish",
        8: "dutch",
        9: "finnish",
        10: "swedish",
    }
    assert austroflamm_profile.entities["controller_language"].value_map == {
        0: "english",
        1: "german",
        2: "italian",
        3: "french",
        4: "spanish",
        5: "dutch",
    }
    assert barbas_profile.entities["controller_language"].value_map == {
        0: "english",
        1: "french",
        2: "dutch",
    }
    assert senso_profile.entities["controller_language"].value_map == {
        0: "english",
        1: "german",
        2: "italian",
        3: "french",
        4: "dutch",
        5: "finnish",
        6: "swedish",
    }


def test_manifest_bluetooth_matchers() -> None:
    """Keep manifest metadata synchronized with custom-integration and profile rules."""
    manifest_path = Path(parameters.__file__).with_name("manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["categories"] == ["climate.thermostats_heating"]
    assert manifest["connectivity"] == ["bluetooth"]
    assert manifest["dependencies"] == ["bluetooth_adapters"]
    assert "quality_scale" not in manifest
    matchers = manifest["bluetooth"]
    assert all(
        matcher["connectable"] is True and matcher["service_uuid"] == SERVICE_UUID
        for matcher in matchers
    )
    assert {matcher["local_name"] for matcher in matchers} == {
        f"{name}*" for name in advertisement_models() if name is not None
    }
    for name, expected in (
        ("Senso", True),
        ("Senso 1", True),
        ("Air+Control", True),
        ("AirMaster-1234", True),
        ("Fumis AIR 01", True),
        ("Unknown", False),
    ):
        info = BluetoothServiceInfoBleak(
            name=name,
            address="AA:BB:CC:DD:EE:FF",
            rssi=-60,
            manufacturer_data={},
            service_data={},
            service_uuids=[SERVICE_UUID],
            source="local",
            device=None,  # type: ignore[arg-type]
            advertisement=None,  # type: ignore[arg-type]
            connectable=True,
            time=0.0,
            tx_power=None,
        )
        assert any(ble_device_matches(matcher, info) for matcher in matchers) is (
            expected
        )


@pytest.mark.parametrize(
    (
        "model",
        "settle_seconds",
        "minimum_position",
        "preserve_position",
        "temperature_entities",
        "shift",
    ),
    [
        (AIR, 0.3, 0, False, ["flue_gas_temperature"], 8),
        (SENSO, 0.15, 20, True, ["core_temperature", "firebox_temperature"], None),
    ],
)
def test_profile_protocol(
    model: str,
    settle_seconds: float,
    minimum_position: int,
    preserve_position: bool,
    temperature_entities: list[str],
    shift: int | None,
) -> None:
    """Merge individual settings and replace model-specific lists and scalars."""
    protocol = load_profile(model).protocol
    assert protocol["register_settle_seconds"] == settle_seconds
    assert protocol["firmware_registers"] == [10501, 10502]
    assert protocol.get("power_level_count_shift") == shift
    fan = protocol["air_control"]
    assert fan == {
        "automatic_mask": 256,
        "position_mask": 255,
        "minimum_position": minimum_position,
        "maximum_position": 100,
        "preserve_position_when_automatic": preserve_position,
    }
    assert fan_setting(256 | minimum_position, fan) == (True, minimum_position)
    assert fan_setting(256, fan) == (True, 0)
    assert fan_setting(101, fan) == (False, 101)
    assert fan_setting(512, fan) == (False, 0)
    assert fan_setting(None, fan) is None
    assert fan_position_percent(None, fan) is None
    assert fan_position_percent(minimum_position - 1, fan) is None
    assert fan_position_percent(101, fan) is None
    assert fan_position_percent(minimum_position, fan) == 0
    assert fan_position_percent(100, fan) == 100
    assert fan_register_value(0, fan) == minimum_position
    assert fan_register_value(100, fan, automatic=True) == 356
    # Every discrete controller position round-trips cleanly, and every requested
    # percentage lands on the nearest representable position (exact when span=100).
    for position in range(minimum_position, 101):
        percent = fan_position_percent(position, fan)
        assert percent is not None
        assert fan_register_value(percent, fan) == position
    for percent in range(101):
        round_tripped = fan_position_percent(fan_register_value(percent, fan), fan)
        assert round_tripped is not None
        assert abs(round_tripped - percent) <= (0 if minimum_position == 0 else 1)
    assert protocol["maintenance"] == {
        "standby_status": 0,
        "temperature_minimum_c": 0,
        "temperature_limit_c": 50,
        "temperature_entities": temperature_entities,
        "sensor_fault_entity": "sensor_error",
    }
    assert protocol["output_mode"] == 10
    assert protocol["actuator_test"] == {
        "level": 500,
        "duration_seconds": 2,
        "channel_shift": 12,
    }


def test_profile_register_references() -> None:
    """Resolve register, command, and poll dependency references in both catalogs."""
    air = load_profile(AIR).entities
    senso = load_profile(SENSO).entities
    assert air["active_power_level"].register == air["power_level"].register
    assert air["active_power_level"].value_mask == 255
    assert air["power_level"].write_command == 11267
    assert air["power_level"].poll_dependencies == (air["heat_control_mode"].register,)
    assert air["reset_service_timer"].commands == ((11020, "current"), (11022, 2))
    assert senso["automatic_air_intake"].write_command == 11265
    assert senso["fuel_type"].poll_dependencies == (
        senso["fuel_profile_count"].register,
    )
    assert senso["reset_service_timer"].commands == ((11025, 1),)
    assert senso["reset_service_timer"].poll_dependencies == ()
    assert senso["room_temperature_setpoint"].require_register == (
        senso["room_temperature_control"].register
    )
    assert senso["room_temperature_setpoint"].require_mask == 1
    assert senso["cumulative_overheating_duration"].state_class == "total_increasing"
    assert air["motor_1_position"].state_class == "measurement"
    assert air["output_5_level"].state_class == "measurement"
    assert air["power_level_count"].refresh_registers == (
        air["heat_control_mode"].register,
        air["power_level"].register,
    )
    for key in (
        "controller_heat_charge",
        "regulator_position",
        "controller_heat_output",
    ):
        assert senso[key].update_frequency == "medium"
    for key in ("reset_event_records", "actuator_test"):
        assert air[key].register == air["status"].register
        assert air[key].update_frequency == "fast"
    assert senso["factory_reset"].register == senso["status"].register
    assert senso["factory_reset"].update_frequency == "fast"


def test_maintenance_temperature_exception_is_senso_heat_output_reference() -> None:
    """Only the Senso reporting setting opts out of the temperature check."""
    assert {
        (model, item.entity_key)
        for model in advertisement_models()[None]
        for item in load_profile(model).entities.values()
        if item.skip_maintenance_temperature_check
    } == {(SENSO, "heat_output_reference")}


def test_numeric_defaults_and_optional_bounds() -> None:
    """Default installer numbers without changing explicit or one-sided limits."""
    air = load_profile(AIR).entities
    senso = load_profile(SENSO).entities
    position = air["primary_air_flap_position_off"]
    assert position.platform == "number"
    assert position.entity_category == "config"
    assert position.installer_only and position.signed
    assert position.raw_limits == (0, 1000)
    assert decode_catalog_value(position, 875) == 87.5
    assert repr(decode_catalog_value(position, 3)) == "0.3"
    assert decode_catalog_value(position, 0xFFFF) is None
    offset = air["primary_motor_end_stop_offset"]
    assert offset.raw_limits == (-1000, 1000)
    assert decode_catalog_value(offset, 0xFFF6) == -1
    assert not senso["manual_air_intake"].signed
    assert not air["motor_1_position"].signed
    assert air["output_5_level"].signed
    assert air["output_6_level"].signed
    assert air["input_1_configuration"].signed
    assert senso["regulator_position"].signed
    draft_ref = air["draft_compensation_reference"]
    assert decode_catalog_value(draft_ref, 120) == 12.0
    assert decode_catalog_value(draft_ref, 301) is None
    for key in (
        "heat_output_reference",
        "maximum_core_temperature",
        "manual_air_duration",
        "room_temperature_setpoint",
    ):
        assert senso[key].platform == "number" and senso[key].signed
    assert air["room_temperature_target"].platform == "number"
    assert air["room_temperature_target"].signed
    brightness = air["led_display_brightness"]
    assert brightness.platform == "select"
    assert not brightness.installer_only and not brightness.signed
    select = senso["input_1_type"]
    assert select.platform == "select"
    assert select.installer_only and not select.signed

    timer = senso["reset_service_timer"]
    assert timer.min_value == 1 and timer.max_value is None
    assert validated_raw_value(timer, 0) is None
    assert validated_raw_value(timer, 0xFFFF) == 0xFFFF
    setpoint = air["active_room_temperature_setpoint"]
    assert setpoint.raw_limits == (0, 1000)
    assert validated_raw_value(setpoint, 0xFFFF) is None
    assert validated_raw_value(setpoint, 1001) is None
    flap_cycle = air["flap_test_cycle_enabled"]
    assert validated_raw_value(flap_cycle, 0xFFFF) is None


@pytest.mark.parametrize(
    ("model", "key", "raw", "label"),
    [
        (AIR, "status", 3, "refill"),
        (SENSO, "status", 3, "embers"),
        (SENSO, "status", 0xFFFF, UNRECOGNIZED_STATE),
        (AIR, "heat_control_mode", 0x801F, "temperature_adjustment"),
        (SENSO, "display_brightness", 40, "medium"),
        (AIR, "display_sensor_mask", 5, "Room temperature, Flue gas temperature"),
        (
            SENSO,
            "display_sensor_mask",
            0x85,
            "Room temperature, Firebox temperature, Heat charge",
        ),
        (AIR, "control_error", 0x8001, "Battery low, Unknown bit 15"),
        (
            SENSO,
            "display_sensor_mask",
            0xFFFF,
            "Room temperature, Water temperature, Firebox temperature, Oven temperature, "
            "Core temperature, Flue draft, Flue oxygen, Heat charge, "
            "Air regulator position, Heat output, Unknown bits 10, 11, 12, 13, 14, 15",
        ),
        (SENSO, "display_sensor_mask", 0, "None"),
    ],
)
def test_mapped_labels(model: str, key: str, raw: int, label: str) -> None:
    """Decode exact, packed, upper-bound, and bitmask labels in each catalog."""
    item = load_profile(model).entities[key]
    assert decode_catalog_value(item, raw) == label


def test_unrecognized_state_reachability() -> None:
    """Detect whether an enum sensor has any valid raw value outside value_map."""
    air = load_profile(AIR).entities
    senso = load_profile(SENSO).entities
    assert can_report_unrecognized_state(air["status"])
    assert not can_report_unrecognized_state(air["active_power_level"])
    assert not can_report_unrecognized_state(senso["heat_control_mode"])
    partial_mask = replace(senso["heat_control_mode"], value_map={0: "fixed_power"})
    assert can_report_unrecognized_state(partial_mask)
    zero_missing = replace(
        senso["heat_control_mode"], value_map={16: "temperature_adjustment"}
    )
    assert can_report_unrecognized_state(zero_missing)
    upper_bound_sensor = replace(senso["display_brightness"], platform="sensor")
    assert not can_report_unrecognized_state(upper_bound_sensor)


def test_unavailable_mapped_values() -> None:
    """Distinguish an unavailable reading from an unrecognized state label."""
    senso = load_profile(SENSO).entities
    assert decode_catalog_value(senso["status"], None) is None
    assert decode_catalog_value(senso["controller_language"], 0xFFFF) is None
    brightness = senso["display_brightness"]
    assert (
        decode_catalog_value(replace(brightness, min_value=None, max_value=None), 101)
        is None
    )


def test_attribute_readings() -> None:
    """Decode only present attributes with their own scale and signedness."""
    item = load_profile(SENSO).entities["burn_history_1"]
    assert item.register == 11521
    assert item.entity_category is None
    assert decode_catalog_attributes(item, {11531: 0xFFF6, 11541: 500}) == {
        "average_room_temperature_c": -1,
        "average_heat_output_kw": 0.5,
    }
    assert decode_catalog_attributes(item, {item.register: 12}) is None
