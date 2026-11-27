"""Load model catalogs from the bundled YAML profiles."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cache
from operator import itemgetter
from pathlib import Path
from sys import float_info
from typing import Annotated, Literal, NotRequired, TypedDict

import probatio
import yaml

UNRECOGNIZED_STATE = "unrecognized"
# The state text for a bitmask without set flags, unlike None for no reading.
NO_ACTIVE_FLAGS = "None"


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
_Labels = dict[_Int, str]
type _RawMapping = dict[str, object]


class _ValidationBounds(TypedDict, total=False):
    min: _Int
    max: _Int


@dataclass(frozen=True)
class EntityAttributeMetadata:
    """A register-backed value exposed as an entity attribute."""

    key: str
    register: _Word
    signed: bool = False
    scale: _Scale = 1


@dataclass(frozen=True)
class ControllerEntityMetadata:
    """Resolved entity metadata from a controller profile."""

    entity_key: str
    register: int
    write_command: int
    entity_category: Literal["config", "diagnostic"] | None = None
    entity_registry_enabled_default: bool = False
    update_frequency: Literal["slow", "medium", "fast"] = "slow"
    signed: bool = False
    scale: _Scale = 1
    native_unit_of_measurement: str | None = None
    platform: Literal[
        "sensor", "binary_sensor", "number", "switch", "select", "button"
    ] = "sensor"
    validate: _ValidationBounds | None = None
    value_map: _Labels | None = None
    value_map_match: Literal["exact", "upper_bound"] | None = None
    value_mask: _Word | None = None
    bitmask_map: _Labels | None = None
    zero_means: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    suggested_display_precision: _Int | None = None
    installer_only: bool = False
    skip_maintenance_temperature_check: bool = False
    poll_dependencies: tuple[int, ...] = ()
    commands: tuple[tuple[int, int | Literal["current"]], ...] = ()
    disconnect: bool = False
    behavior: Literal["room_temperature", "air_control"] | None = None
    on_mask: _Word | None = None
    require_mask: _Word | None = None
    action: Literal["actuator_test"] | None = None
    attributes: tuple[EntityAttributeMetadata, ...] = ()

    @property
    def raw_limits(self) -> tuple[int, int]:
        """Return the bounds of a numeric setting in register units."""
        limits: _ValidationBounds = self.validate or {}
        return limits["min"], limits["max"]


class FanSettings(TypedDict):
    """Packed mode and position settings for the controller's air regulator."""

    automatic_mask: _Word
    position_mask: _Word
    minimum_position: _Word
    maximum_position: _Word
    preserve_position_when_automatic: bool


class _MaintenanceSettings(TypedDict):
    standby_status: _Word
    temperature_minimum_c: _Int
    temperature_limit_c: _Int
    temperature_entities: Annotated[list[str], probatio.Length(min=1)]
    sensor_fault_entity: str


class _ActuatorTestSettings(TypedDict):
    level: _Word
    duration_seconds: Annotated[_Int, probatio.Range(min=1)]
    channel_shift: _Shift


class _ProtocolSettings(TypedDict):
    firmware_registers: Annotated[list[_Word], probatio.Length(min=2, max=2)]
    power_level_count_shift: NotRequired[_Shift]
    air_control: FanSettings
    maintenance: _MaintenanceSettings
    output_mode: _Word
    actuator_test: _ActuatorTestSettings


@dataclass(frozen=True)
class ControllerProfile:
    """Prepared entities and protocol metadata for one controller model."""

    entities: dict[str, ControllerEntityMetadata]
    protocol: _ProtocolSettings


class _ModelDefinition(TypedDict):
    """Retail model and the profile and Bluetooth names that identify it."""

    name: str
    profile: str
    advertised_names: list[str]


class _ModelIndex(TypedDict):
    profiles: list[_ModelDefinition]


_PROFILE_DIR = Path(__file__).with_name("profiles")
_GROUPS = ("primary", "config", "diagnostic")
_LIMITED_ENTITIES = {"power_level", "fuel_profile_count"}
# Entities that the coordinator reads to offer or write these selects.
_SELECT_DEPENDENCIES = {
    "fuel_type": ("fuel_profile_count",),
    "power_level": ("heat_control_mode",),
    "heat_control_mode": ("power_level", "room_temperature_input_channel"),
}
_ROOM_TEMPERATURE_LIMITS = (
    "minimum_room_temperature_setpoint",
    "maximum_room_temperature_setpoint",
)
_MAPPING: Callable[[object], _RawMapping] = probatio.Schema({str: object})
_MODELS = probatio.TypedDictSchema(_ModelIndex)
_ENTITY = probatio.DataclassSchema(ControllerEntityMetadata)
_PROTOCOL = probatio.TypedDictSchema(_ProtocolSettings)


def _checked[T](schema: Callable[[object], T], value: object, path: str) -> T:
    try:
        return schema(value)
    except probatio.Invalid as err:
        raise ValueError(f"{path}: {err}") from err


def _read_yaml(filename: str) -> _RawMapping:
    try:
        with (_PROFILE_DIR / filename).open(encoding="utf-8") as profile_file:
            value: object = yaml.safe_load(profile_file)
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as err:
        raise ValueError(f"{filename}: cannot read profile YAML: {err}") from err
    return _checked(_MAPPING, value, filename)


@cache
def _controller_models() -> dict[str, _ModelDefinition]:
    filename = "profiles.yaml"
    index = _checked(_MODELS, _read_yaml(filename), filename)
    return {row["name"]: row for row in index["profiles"]}


@cache
def advertisement_models() -> dict[str | None, list[str]]:
    """Index advertised names, with all models available for unnamed devices."""
    models = _controller_models()
    matches: dict[str | None, list[str]] = {None: list(models)}
    for model, row in models.items():
        for name in row["advertised_names"]:
            matches.setdefault(name, []).append(model)
    return matches


def _read_entity(
    key: str, group: str, row: _RawMapping, path: str
) -> ControllerEntityMetadata:
    item = _checked(
        _ENTITY,
        {
            "entity_key": key,
            "write_command": row["register"],
            "entity_category": None if group == "primary" else group,
            "installer_only": group == "config",
            **row,
        },
        path,
    )
    if group == "config" and "platform" not in row:
        if item.value_map:
            item = replace(item, platform="select")
        else:
            item = replace(
                item,
                platform="number",
                signed=item.signed if "signed" in row else True,
                validate={"min": 0, **(item.validate or {})},
            )
    _validate_entity(item, path)
    return item


def _validate_entity(item: ControllerEntityMetadata, path: str) -> None:
    platform = item.platform
    air_control = item.behavior == "air_control"
    if air_control:
        if platform not in {"sensor", "number", "switch"}:
            raise ValueError(
                f"{path}.behavior: air_control requires a sensor, number, or switch"
            )
        if item.on_mask is not None:
            raise ValueError(
                f"{path}.on_mask: air_control uses the protocol masks instead"
            )
        if item.scale != 1:
            raise ValueError(
                f"{path}.scale: air_control entities use whole percentages"
            )
    if item.behavior == "room_temperature" and platform != "number":
        raise ValueError(f"{path}.behavior: room_temperature requires a number")
    if item.action == "actuator_test" and (
        platform != "select" or 0 not in (item.value_map or {})
    ):
        raise ValueError(
            f"{path}.action: actuator_test requires a select with stop option 0"
        )
    if item.skip_maintenance_temperature_check and (
        platform != "number" or not item.installer_only
    ):
        raise ValueError(
            f"{path}.skip_maintenance_temperature_check: requires an installer number"
        )

    bounds = item.validate or {}
    minimum, maximum = bounds.get("min"), bounds.get("max")
    if minimum is None or maximum is None:
        if platform == "number" or item.entity_key in _LIMITED_ENTITIES:
            raise ValueError(f"{path}.validate: {platform} requires both min and max")
    elif minimum > maximum:
        raise ValueError(f"{path}.validate: min must not exceed max")
    elif platform == "number":
        lower, upper = (-0x8000, 0x7FFF) if item.signed else (0, 0xFFFF)
        if minimum < lower or maximum > upper:
            raise ValueError(
                f"{path}.validate: number bounds must fit a register word ({lower} to {upper})"
            )
        if air_control and (minimum < 0 or maximum > 100):
            raise ValueError(
                f"{path}.validate: air_control numbers must stay within 0..100 percent"
            )
    if platform == "binary_sensor" and not item.bitmask_map:
        raise ValueError(f"{path}.bitmask_map: binary_sensor requires a nonempty map")
    if platform == "select" and not item.value_map:
        raise ValueError(f"{path}.value_map: select requires a nonempty map")
    if platform == "switch" and not air_control and not item.on_mask:
        raise ValueError(f"{path}.on_mask: switch requires a nonzero mask")
    if platform == "button":
        if not item.commands:
            raise ValueError(f"{path}.commands: button requires at least one command")
        for index, (_, value) in enumerate(item.commands):
            if value == "current" and not bounds:
                raise ValueError(
                    f"{path}.commands[{index}].value: 'current' requires validate bounds"
                )


def _validate_protocol(
    protocol: _ProtocolSettings,
    entities: Mapping[str, ControllerEntityMetadata],
    path: str,
) -> None:
    fan = protocol["air_control"]
    automatic_mask, position_mask = fan["automatic_mask"], fan["position_mask"]
    minimum, maximum = fan["minimum_position"], fan["maximum_position"]
    if minimum >= maximum:
        raise ValueError(
            f"{path}.air_control.maximum_position: must exceed minimum_position"
        )
    if not automatic_mask or automatic_mask & position_mask:
        raise ValueError(
            f"{path}.air_control.automatic_mask: must be nonzero and disjoint from position_mask"
        )
    if any(position & ~position_mask for position in range(minimum, maximum + 1)):
        raise ValueError(
            f"{path}.air_control.position_mask: cannot encode every position in {minimum}..{maximum}"
        )
    maintenance = protocol["maintenance"]
    if maintenance["temperature_minimum_c"] > maintenance["temperature_limit_c"]:
        raise ValueError(
            f"{path}.maintenance.temperature_limit_c: must not be below temperature_minimum_c"
        )
    if (name := maintenance["sensor_fault_entity"]) not in entities:
        raise ValueError(
            f"{path}.maintenance.sensor_fault_entity: unknown entity {name!r}"
        )
    for index, name in enumerate(maintenance["temperature_entities"]):
        if name not in entities:
            raise ValueError(
                f"{path}.maintenance.temperature_entities[{index}]: unknown entity {name!r}"
            )
    safety_entities = (
        "status",
        maintenance["sensor_fault_entity"],
        *maintenance["temperature_entities"],
    )
    for name in safety_entities:
        # Setup removes an entity whose feature bits the controller lacks.
        if entities[name].require_mask is not None:
            raise ValueError(
                f"{path}.maintenance: {name!r} is read by safety checks and cannot have a require_mask"
            )
    power_level = entities.get("power_level")
    if (
        power_level is not None
        and power_level.platform == "select"
        and "power_level_count_shift" not in protocol
    ):
        raise ValueError(
            f"{path}.power_level_count_shift: required by the power_level select"
        )


def _validate_entity_dependencies(
    entities: Mapping[str, ControllerEntityMetadata], path: str
) -> None:
    """Require the entities that special controls read by their catalog key."""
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
            if (dependency := entities.get(name)) is None:
                raise ValueError(f"{path}: {key}: requires the {name!r} entity")
            # Setup removes an entity whose feature bits the controller lacks.
            if dependency.require_mask not in (None, item.require_mask):
                raise ValueError(
                    f"{path}: {key}: the required {name!r} entity needs the same require_mask"
                )


def _entity_links(
    rows: dict[str, tuple[str, _RawMapping]], maps: _RawMapping
) -> Callable[[object], _RawMapping]:
    """Bind references to the merged catalog before validating entity metadata."""

    def resolve_register(value: object) -> int:
        seen: list[str] = []
        while isinstance(value, str):
            key = value.removeprefix("@")
            if key in seen:
                cycle = " -> ".join((*seen, key))
                raise probatio.Invalid(f"circular register reference {cycle}")
            if key not in rows:
                raise probatio.Invalid(f"unknown register reference {value!r}")
            seen.append(key)
            value = rows[key][1].get("register")
        return _word(value)

    def resolve_bitmask(value: object) -> object:
        if not isinstance(value, str):
            return value
        key = value.removeprefix("@")
        if key not in maps:
            raise probatio.Invalid(f"unknown label-map reference {value!r}")
        labels = maps[key]
        if not isinstance(labels, dict):
            raise probatio.Invalid(f"_maps.{key}: expected a mapping")
        return labels

    command = probatio.All(
        {
            probatio.Required("register"): resolve_register,
            probatio.Required("value"): probatio.Any(_word, "current"),
        },
        itemgetter("register", "value"),
    )
    as_tuple = probatio.Coerce(tuple)
    return probatio.Schema(
        {
            probatio.Forbidden("entity_key"): object,
            probatio.Required("register"): resolve_register,
            "write_command": resolve_register,
            "bitmask_map": resolve_bitmask,
            "poll_dependencies": probatio.All([resolve_register], as_tuple),
            "commands": probatio.All([command], as_tuple),
            "attributes": probatio.All([object], as_tuple),
        },
        extra=probatio.ALLOW_EXTRA,
    )


@cache
def _load_profile(filename: str) -> ControllerProfile:
    sources = [(name, _read_yaml(name)) for name in ("common.yaml", filename)]
    path = f"{filename} + common.yaml"

    def merged_section(section: str) -> _RawMapping:
        """Overlay each entry one level deep, replacing its nested values."""
        merged, overrides = (
            _checked(_MAPPING, document.get(section, {}), f"{name}: {section}")
            for name, document in sources
        )
        for key, value in overrides.items():
            previous = merged.get(key)
            if isinstance(previous, dict) and isinstance(value, dict):
                value = previous | value
            merged[key] = value
        return merged

    maps = merged_section("_maps")
    rows = {
        key: (group, _checked(_MAPPING, row, f"{path}: {group}.{key}"))
        for group in _GROUPS
        for key, row in sorted(merged_section(group).items())
    }
    links = _entity_links(rows, maps)
    catalog = {}
    status_frequency = rows.get("status", ("", {}))[1].get("update_frequency", "slow")
    for key, (group, row) in rows.items():
        location = f"{path}: {group}.{key}"
        if "register" not in row and (
            row.get("platform") == "button"
            or (row.get("action") == "actuator_test" and "write_command" in row)
        ):
            row = {
                "register": "@status",
                "update_frequency": status_frequency,
                **row,
            }
        resolved = _checked(links, row, location)
        catalog[key] = _read_entity(key, group, resolved, location)
    if (status := catalog.get("status")) is None or not status.value_map:
        raise ValueError(
            f"{path}: status.value_map is required to identify controller states"
        )
    protocol_path = f"{path}: protocol"
    protocol = _checked(_PROTOCOL, merged_section("protocol"), protocol_path)
    _validate_protocol(protocol, catalog, protocol_path)
    _validate_entity_dependencies(catalog, path)
    return ControllerProfile(catalog, protocol)


def load_profile(model: str) -> ControllerProfile:
    """Load the bundled profile for the selected controller model."""
    return _load_profile(_controller_models()[model]["profile"])


def scale_value(value: int, scale: float) -> int | float:
    """Scale a register integer without binary floating-point drift."""
    if isinstance(scale, int):
        return value * scale
    return float(Decimal(value) * Decimal(str(scale)))


def can_report_unrecognized_state(item: ControllerEntityMetadata) -> bool:
    """Return whether a mapped sensor can decode a raw word to UNRECOGNIZED_STATE."""
    options = item.value_map
    if (
        options is None
        or item.platform != "sensor"
        or item.value_map_match == "upper_bound"
    ):
        return False
    mask = item.value_mask
    if mask is not None:
        sub = mask
        while sub:
            if validated_raw_value(item, sub) is not None and sub not in options:
                return True
            sub = (sub - 1) & mask
        return validated_raw_value(item, 0) is not None and 0 not in options
    low, high = (-0x8000, 0x7FFF) if item.signed else (0, 0xFFFF)
    if item.validate:
        low = max(low, item.validate.get("min", low))
        high = min(high, item.validate.get("max", high))
    return (high - low + 1) > len(options) or any(
        value not in options for value in range(low, high + 1)
    )


def decode_catalog_value(
    item: ControllerEntityMetadata, value: int | None
) -> int | float | str | None:
    """Decode a mapped or scaled controller value."""
    value = validated_raw_value(item, value)
    if value is None:
        return None
    if (options := item.value_map) is not None:
        if item.value_map_match == "upper_bound":
            upper_bound = min((key for key in options if value <= key), default=None)
            return None if upper_bound is None else options[upper_bound]
        return options.get(
            value, UNRECOGNIZED_STATE if item.platform == "sensor" else None
        )
    if item.bitmask_map is not None:
        return ", ".join(bitmask_labels(item.bitmask_map, value)) or NO_ACTIVE_FLAGS
    return scale_value(value, item.scale)


def decode_catalog_attributes(
    item: ControllerEntityMetadata,
    values: Mapping[int, int],
) -> dict[str, int | float] | None:
    """Decode present additional readings for a catalog entity."""
    return {
        attribute.key: scale_value(
            _decode_word(values[attribute.register], attribute.signed), attribute.scale
        )
        for attribute in item.attributes
        if attribute.register in values
    } or None


def bitmask_labels(
    labels_by_mask: Mapping[int, str],
    value: int | None,
) -> list[str]:
    """Label set bits in a validated word, including unrecognized flags."""
    if not value:
        return []
    return [label for mask, label in labels_by_mask.items() if value & mask] + [
        f"Unknown bit {bit}"
        for bit in range(16)
        if value & (mask := 1 << bit) and mask not in labels_by_mask
    ]


def validated_raw_value(
    item: ControllerEntityMetadata, value: int | None
) -> int | None:
    """Extract a packed value or decode signedness, then check configured limits."""
    if value is None:
        return None

    mask = item.value_mask
    value = _decode_word(value, item.signed) if mask is None else value & mask
    limits: _ValidationBounds = item.validate or {}
    return (
        value if limits.get("min", value) <= value <= limits.get("max", value) else None
    )


def _decode_word(value: int, signed: bool) -> int:
    return value - 0x10000 if signed and value > 0x7FFF else value
