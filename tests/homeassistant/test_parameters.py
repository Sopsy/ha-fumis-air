"""Test the bundled model catalogs and their value decoding."""

from collections.abc import Iterator
from dataclasses import replace
import json
from pathlib import Path
import re

import pytest
import yaml

from custom_components.fumis_air import parameters
from custom_components.fumis_air.parameters import (
    UNRECOGNIZED_STATE,
    advertisement_models,
    can_report_unrecognized_state,
    decode_catalog_attributes,
    decode_catalog_value,
    load_profile,
    validated_raw_value,
)
from custom_components.fumis_air.protocol import (
    SERVICE_UUID,
    fan_position_percent,
    fan_register_value,
    fan_setting,
)
from tests.homeassistant.support import AIR, SENSO

SAMPLE = "Sample controller"


@pytest.fixture
def profile_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Isolate files and loader caches from the bundled profiles."""
    monkeypatch.setattr(parameters, "_PROFILE_DIR", tmp_path)
    caches = (
        parameters._controller_models,  # noqa: SLF001
        parameters._load_profile,  # noqa: SLF001
        advertisement_models,
    )
    for loader in caches:
        loader.cache_clear()
    yield tmp_path
    for loader in caches:
        loader.cache_clear()


@pytest.fixture
def sample_profile(profile_dir: Path) -> Path:
    """Provide the override path for a controller with valid common defaults."""
    (profile_dir / "profiles.yaml").write_text(
        f"profiles: [{{name: {SAMPLE}, profile: sample.yaml, advertised_names: []}}]",
        encoding="utf-8",
    )
    (profile_dir / "common.yaml").write_text(
        """
_maps:
  faults: {1: Overheating}
  template: &template {scale: 0.5}
primary:
  status: {register: 10, value_map: {0: standby}}
  sensor_error: {register: 11}
  temperature: {register: 12, validate: {min: 0, max: 100}, <<: *template}
protocol:
  firmware_registers: [100, 101]
  air_control:
    automatic_mask: 256
    position_mask: 255
    minimum_position: 20
    maximum_position: 100
    preserve_position_when_automatic: true
  maintenance:
    standby_status: 0
    temperature_minimum_c: 0
    temperature_limit_c: 50
    temperature_entities: [temperature]
    sensor_fault_entity: sensor_error
  output_mode: 10
  actuator_test: {level: 500, duration_seconds: 2, channel_shift: 12}
""",
        encoding="utf-8",
    )
    return profile_dir / "sample.yaml"


def _reject_profile(sample_profile: Path, document: str | None, problem: str) -> None:
    if document is not None:
        sample_profile.write_text(document, encoding="utf-8")
    with pytest.raises(ValueError, match=rf"^sample\.yaml.*{problem}"):
        load_profile(SAMPLE)


def _reject_field(
    sample_profile: Path, document: dict[str, object], section: str, field: str
) -> None:
    """Match both schema and cross-field diagnostics at the specified location."""
    field = re.escape(field)
    problem = rf"{re.escape(section)}(?:\.{field}:|: .* at '{field}')"
    _reject_profile(sample_profile, yaml.safe_dump(document, sort_keys=False), problem)


@pytest.mark.parametrize(
    ("document", "problem"),
    [
        (None, "cannot read profile YAML"),
        ("[unclosed", "cannot read profile YAML"),
        ("[]", "expected a mapping"),
        ("primary: []", "primary: expected a mapping"),
        ("primary: {bad: []}", r"primary\.bad: expected a mapping"),
        ("primary: {bad: {}}", r"primary\.bad: required key .* 'register'"),
        (
            '_maps: {bad_map: null}\nprimary: {bad: {register: 1, bitmask_map: "@bad_map"}}',
            r"primary\.bad: _maps\.bad_map: expected a mapping at 'bitmask_map'",
        ),
        (
            'primary: {bad: {register: "@loop"}, loop: {register: "@bad"}}',
            r"primary\.bad: circular register reference loop -> bad -> loop at 'register'",
        ),
        ("primary: {status: {value_map: null}}", r"status\.value_map is required"),
        (
            "config: {power_level: {register: 1, value_map: {1: low}}}",
            r"config\.power_level\.validate: select requires both min and max",
        ),
        (
            "config:\n  power_level: {register: 1, value_map: {1: low}, validate: {max: 5, min: 1}}",
            r"protocol\.power_level_count_shift: required",
        ),
        (
            "config: {fuel_type: {register: 1, value_map: {1: wood}}}",
            r"fuel_type: requires the 'fuel_profile_count' entity",
        ),
        (
            "config:\n  target: {register: 1, behavior: room_temperature, validate: {max: 300}}",
            r"target: requires the 'minimum_room_temperature_setpoint' entity",
        ),
        (
            "config: {test: {register: 1, action: actuator_test, value_map: {0: 'off'}}}",
            r"test: requires the 'motor_error' entity",
        ),
        (
            "primary: {status: {require_mask: 1}}",
            r"protocol\.maintenance: 'status' is read by safety checks",
        ),
        (
            "config:\n"
            "  fuel_profile_count: {register: 2, validate: {min: 1, max: 3}, require_mask: 1}\n"
            "  fuel_type: {register: 1, value_map: {1: wood}}",
            r"fuel_type: the required 'fuel_profile_count' entity needs the same require_mask",
        ),
    ],
)
def test_invalid_profile_document(
    sample_profile: Path, document: str | None, problem: str
) -> None:
    """Report malformed documents, merges, and references at load time."""
    _reject_profile(sample_profile, document, problem)


def test_invalid_common_section(sample_profile: Path) -> None:
    """A broken base section identifies the common file, not the model override."""
    sample_profile.with_name("common.yaml").write_text("primary: []", encoding="utf-8")
    sample_profile.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match=r"^common\.yaml: primary: expected a mapping"):
        load_profile(SAMPLE)


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"register": True}, "register"),
        ({"register": 65536}, "register"),
        ({"register": "@missing"}, "register"),
        ({"entity_key": "override"}, "entity_key"),
        ({"write_command": "@missing"}, "write_command"),
        ({"unexpected": 1}, "unexpected"),
        ({"update_frequency": "never"}, "update_frequency"),
        ({"poll_dependencies": ["missing"]}, "poll_dependencies[0]"),
        ({"bitmask_map": "@missing"}, "bitmask_map"),
        ({"bitmask_map": "@template"}, "bitmask_map.scale"),
        ({"validate": {"min": True}}, "validate.min"),
        ({"scale": float("nan")}, "scale"),
        ({"commands": [{"register": 2, "value": True}]}, "commands[0].value"),
        ({"attributes": {}}, "attributes"),
        (
            {"attributes": [{"key": "room", "register": True}]},
            "attributes[0].register",
        ),
        ({"platform": "number", "validate": {"max": 3}}, "validate"),
        ({"validate": {"max": -1}}, "validate"),
        ({"validate": {"max": 32768}}, "validate"),
        ({"platform": "binary_sensor"}, "bitmask_map"),
        ({"platform": "select"}, "value_map"),
        ({"platform": "switch"}, "on_mask"),
        ({"platform": "button", "behavior": "air_control"}, "behavior"),
        ({"platform": "switch", "behavior": "air_control", "on_mask": 1}, "on_mask"),
        ({"behavior": "air_control", "scale": 0.1, "validate": {"max": 100}}, "scale"),
        ({"behavior": "air_control", "validate": {"max": 101}}, "validate"),
        ({"platform": "sensor", "behavior": "room_temperature"}, "behavior"),
        ({"platform": "sensor", "action": "actuator_test"}, "action"),
        ({"platform": "button"}, "commands"),
        (
            {"platform": "button", "commands": [{"register": 2, "value": "current"}]},
            "commands[0].value",
        ),
        (
            {"skip_maintenance_temperature_check": "true"},
            "skip_maintenance_temperature_check",
        ),
        (
            {"platform": "sensor", "skip_maintenance_temperature_check": True},
            "skip_maintenance_temperature_check",
        ),
        (
            {
                "installer_only": False,
                "validate": {"max": 100},
                "skip_maintenance_temperature_check": True,
            },
            "skip_maintenance_temperature_check",
        ),
    ],
    ids=str,
)
def test_invalid_entity_field(
    sample_profile: Path, overrides: dict[str, object], field: str
) -> None:
    """Name the exact field when an entity definition violates its load-time rules."""
    row = {"register": 1, **overrides}
    _reject_field(sample_profile, {"config": {"bad": row}}, "config.bad", field)


@pytest.mark.parametrize(
    ("group", "overrides", "field"),
    [
        ("air_control", {"maximum_position": 20}, "maximum_position"),
        # Both endpoints fit this mask, but not every position between them does.
        (
            "air_control",
            {"minimum_position": 2, "maximum_position": 4, "position_mask": 6},
            "position_mask",
        ),
        ("air_control", {"automatic_mask": 4}, "automatic_mask"),
        ("air_control", {"automatic_mask": 0}, "automatic_mask"),
        (
            "air_control",
            {"preserve_position_when_automatic": 1},
            "preserve_position_when_automatic",
        ),
        (None, {"firmware_registers": [100]}, "firmware_registers"),
        (None, {"firmware_registers": [100, True]}, "firmware_registers[1]"),
        (None, {"power_level_count_shift": -1}, "power_level_count_shift"),
        ("maintenance", {"sensor_fault_entity": "missing"}, "sensor_fault_entity"),
        (
            "maintenance",
            {"temperature_entities": ["missing"]},
            "temperature_entities[0]",
        ),
        ("maintenance", {"temperature_entities": []}, "temperature_entities"),
        ("maintenance", {"temperature_limit_c": -1}, "temperature_limit_c"),
        ("actuator_test", {"duration_seconds": 0}, "duration_seconds"),
    ],
    ids=str,
)
def test_invalid_protocol_profile(
    sample_profile: Path, group: str | None, overrides: dict[str, object], field: str
) -> None:
    """Reject malformed protocol overrides after applying common defaults."""
    if group is not None:
        overrides = {group: overrides}
        field = f"{group}.{field}"
    _reject_field(sample_profile, {"protocol": overrides}, "protocol", field)


@pytest.mark.parametrize(
    ("document", "problem"),
    [
        ("[]", "expected a mapping"),
        ("3: invalid", "expected str at '[3]'"),
        ("profiles: {}", "expected a list at 'profiles'"),
        ("{profiles: [], unexpected: 1}", "not a valid option at 'unexpected'"),
        ("profiles: [{name: true}]", "expected str at 'profiles[0].name'"),
        (
            "profiles: [{name: Example, profile: example.yaml, advertised_names: [true]}]",
            "expected str at 'profiles[0].advertised_names[0]'",
        ),
    ],
)
def test_invalid_model_index(profile_dir: Path, document: str, problem: str) -> None:
    """Validate the model index before caching the advertisement names."""
    (profile_dir / "profiles.yaml").write_text(document, encoding="utf-8")
    with pytest.raises(ValueError, match=rf"^profiles\.yaml: {re.escape(problem)}"):
        advertisement_models()


def test_profile_overrides_and_aliases(sample_profile: Path) -> None:
    """Keep local YAML and section defaults and replace nested entity options."""
    sample_profile.write_text(
        """
_maps:
  local: &local {scale: 0.1, signed: false, validate: {max: 20}}
  faults: {2: Motor fault}
primary:
  temperature: {validate: {max: 50}}
  sensor_error: {register: "@temperature"}
  fault: {register: 13, bitmask_map: "@faults"}
config:
  adjustment: {<<: *local, register: "@source", poll_dependencies: [status, "@source"]}
diagnostic:
  source: {register: "@sensor_error"}
""",
        encoding="utf-8",
    )
    profile = load_profile(SAMPLE)
    temperature = profile.entities["temperature"]
    assert temperature.register == 12
    assert temperature.scale == 0.5
    assert temperature.validate == {"max": 50}
    assert profile.entities["fault"].bitmask_map == {1: "Overheating", 2: "Motor fault"}
    adjustment = profile.entities["adjustment"]
    assert adjustment.register == adjustment.write_command == temperature.register
    assert adjustment.poll_dependencies == (10, 12)
    assert adjustment.raw_limits == (0, 20)
    assert adjustment.scale == 0.1
    assert not adjustment.signed and adjustment.installer_only
    assert profile.entities["source"].entity_category == "diagnostic"
    assert not profile.entities["source"].signed

    sample_profile.unlink()
    sample_profile.with_name("profiles.yaml").unlink()
    assert load_profile(SAMPLE) is profile


def test_advertisement_models() -> None:
    """Index all models for unnamed and shared-name advertisements."""
    models = [AIR, "Austroflamm Air+Control", "Barbas Opti-Air", SENSO]
    assert advertisement_models() == {
        None: models,
        "AirMaster": models,
        "Fumis AIR": models[:2],
        "Air+": models[1:2],
        "Senso": [SENSO],
    }
    assert load_profile(AIR) is load_profile("Barbas Opti-Air")


def test_manifest_bluetooth_matchers() -> None:
    """Keep manifest metadata synchronized with custom-integration and profile rules."""
    manifest_path = Path(parameters.__file__).with_name("manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["categories"] == ["climate.thermostats_heating"]
    assert manifest["connectivity"] == ["bluetooth"]
    assert "quality_scale" not in manifest
    matchers = manifest["bluetooth"]
    assert all(
        matcher["connectable"] is True and matcher["service_uuid"] == SERVICE_UUID
        for matcher in matchers
    )
    assert {matcher["local_name"] for matcher in matchers} == {
        name for name in advertisement_models() if name is not None
    }


@pytest.mark.parametrize(
    ("model", "minimum_position", "preserve_position", "temperature_entities", "shift"),
    [
        (AIR, 0, False, ["flue_gas_temperature"], 8),
        (SENSO, 20, True, ["core_temperature", "firebox_temperature"], None),
    ],
)
def test_profile_protocol(
    model: str,
    minimum_position: int,
    preserve_position: bool,
    temperature_entities: list[str],
    shift: int | None,
) -> None:
    """Merge individual settings and replace model-specific lists and scalars."""
    protocol = load_profile(model).protocol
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
    assert fan_setting(101, fan) is None
    assert fan_setting(512, fan) is None
    assert fan_setting(None, fan) is None
    assert fan_position_percent(None, fan) is None
    assert fan_position_percent(minimum_position - 1, fan) is None
    assert fan_position_percent(101, fan) is None
    assert fan_position_percent(minimum_position, fan) == 0
    assert fan_position_percent(100, fan) == 100
    assert fan_register_value(0, fan) == minimum_position
    assert fan_register_value(100, fan, automatic=True) == 356
    # Round to the nearest position and percentage, so settings read back as set.
    for percent in (1, 33, 99):
        assert fan_position_percent(fan_register_value(percent, fan), fan) == percent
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
    assert air["power_level"].write_command == 11267
    assert air["power_level"].poll_dependencies == (air["heat_control_mode"].register,)
    assert air["reset_service_timer"].commands == ((11020, "current"), (11022, 2))
    assert senso["automatic_air_intake"].write_command == 11265
    assert senso["fuel_type"].poll_dependencies == (
        senso["fuel_profile_count"].register,
    )
    assert senso["reset_service_timer"].commands == ((11025, 1),)
    assert senso["reset_service_timer"].poll_dependencies == ()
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
    assert not air["output_5_level"].signed
    brightness = air["led_display_brightness"]
    assert brightness.platform == "select"
    assert not brightness.installer_only and not brightness.signed
    select = senso["input_1_type"]
    assert select.platform == "select"
    assert select.installer_only and not select.signed

    timer = senso["reset_service_timer"]
    assert timer.validate == {"min": 1}
    assert validated_raw_value(timer, 0) is None
    assert validated_raw_value(timer, 0xFFFF) == 0xFFFF
    setpoint = air["active_room_temperature_setpoint"]
    assert setpoint.validate == {"min": 0, "max": 1000}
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


def test_unavailable_mapped_values() -> None:
    """Distinguish an unavailable reading from an unrecognized state label."""
    senso = load_profile(SENSO).entities
    assert decode_catalog_value(senso["status"], None) is None
    assert decode_catalog_value(senso["controller_language"], 0xFFFF) is None
    brightness = senso["display_brightness"]
    assert decode_catalog_value(replace(brightness, validate=None), 101) is None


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
