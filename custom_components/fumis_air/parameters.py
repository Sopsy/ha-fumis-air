"""Load model catalogs from the bundled YAML profiles."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, cast

import yaml

_YamlLoader: type[yaml.CSafeLoader | yaml.SafeLoader] = getattr(
    yaml, "CSafeLoader", yaml.SafeLoader
)

UNRECOGNIZED_STATE = "unrecognized"
# The state text for a bitmask without set flags, unlike None for no reading.
NO_ACTIVE_FLAGS = "None"

type _RawMapping = dict[str, Any]
type Frequency = Literal["slow", "medium", "fast"]
type PlatformName = Literal[
    "sensor", "binary_sensor", "number", "switch", "select", "button"
]


@dataclass(frozen=True, slots=True)
class EntityAttributeMetadata:
    """A register-backed value exposed as an entity attribute."""

    key: str
    register: int
    signed: bool = False
    scale: int | float = 1


@dataclass(frozen=True, slots=True)
class ControllerEntityMetadata:
    """Resolved entity metadata from a controller profile."""

    entity_key: str
    register: int
    write_command: int
    entity_category: Literal["config", "diagnostic"] | None = None
    entity_registry_enabled_default: bool = False
    update_frequency: Frequency = "slow"
    signed: bool = False
    scale: int | float = 1
    native_unit_of_measurement: str | None = None
    platform: PlatformName = "sensor"
    min_value: int | None = None
    max_value: int | None = None
    value_map: dict[int, str] | None = None
    value_map_match: Literal["exact", "upper_bound"] | None = None
    value_mask: int | None = None
    bitmask_map: dict[int, str] | None = None
    zero_means: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    suggested_display_precision: int | None = None
    installer_only: bool = False
    skip_maintenance_temperature_check: bool = False
    poll_dependencies: tuple[int, ...] = ()
    refresh_registers: tuple[int, ...] = ()
    refresh_tier: Frequency | None = None
    commands: tuple[tuple[int, int | Literal["current"]], ...] = ()
    disconnect: bool = False
    behavior: Literal["room_temperature", "air_control"] | None = None
    on_mask: int | None = None
    require_register: int | None = None
    require_mask: int | None = None
    action: Literal["actuator_test"] | None = None
    attributes: tuple[EntityAttributeMetadata, ...] = ()

    @property
    def has_limits(self) -> bool:
        """Return whether this entity validates a minimum or maximum raw value."""
        return self.min_value is not None or self.max_value is not None

    @property
    def raw_limits(self) -> tuple[int, int]:
        """Return the bounds of a numeric setting in register units."""
        assert self.min_value is not None and self.max_value is not None
        return self.min_value, self.max_value


class FanSettings(TypedDict):
    """Packed mode and position settings for the controller's air regulator."""

    automatic_mask: int
    position_mask: int
    minimum_position: int
    maximum_position: int
    preserve_position_when_automatic: bool


class MaintenanceSettings(TypedDict):
    """Safety constraints enforced before protected maintenance writes."""

    standby_status: int
    temperature_minimum_c: int
    temperature_limit_c: int
    temperature_entities: list[str]
    sensor_fault_entity: str


class ActuatorTestSettings(TypedDict):
    """Command encoding and duration for timed actuator tests."""

    level: int
    duration_seconds: int
    channel_shift: int


class ProtocolSettings(TypedDict):
    """Model-specific protocol metadata."""

    register_settle_seconds: float
    firmware_registers: list[int]
    power_level_count_shift: NotRequired[int]
    air_control: FanSettings
    maintenance: MaintenanceSettings
    output_mode: int
    actuator_test: ActuatorTestSettings


@dataclass(frozen=True, slots=True)
class ControllerProfile:
    """Prepared entities and protocol metadata for one controller model."""

    entities: dict[str, ControllerEntityMetadata]
    protocol: ProtocolSettings


class ModelDefinition(TypedDict):
    """Retail model and the profile, Bluetooth names, and languages that define it."""

    name: str
    profile: str
    advertised_names: list[str]
    languages: list[str]


_PROFILE_DIR = Path(__file__).with_name("profiles")
_GROUPS: tuple[Literal["primary", "config", "diagnostic"], ...] = (
    "primary",
    "config",
    "diagnostic",
)
_BASE_PROFILE_CACHE: dict[str, ControllerProfile] = {}
_PROFILE_CACHE: dict[str, ControllerProfile] = {}


def _read_yaml(filename: str) -> _RawMapping:
    with (_PROFILE_DIR / filename).open(encoding="utf-8") as profile_file:
        return cast(_RawMapping, yaml.load(profile_file, Loader=_YamlLoader))


@cache
def _controller_models() -> dict[str, ModelDefinition]:
    profiles: list[ModelDefinition] = _read_yaml("profiles.yaml")["profiles"]
    return {row["name"]: row for row in profiles}


@cache
def advertisement_models() -> dict[str | None, list[str]]:
    """Index advertised name prefixes, with all models available for unnamed devices."""
    models = _controller_models()
    matches: dict[str | None, list[str]] = {None: list(models)}
    for model, row in models.items():
        for name in row["advertised_names"]:
            matches.setdefault(name, []).append(model)
    return matches


def models_for_advertisement(name: str | None) -> list[str]:
    """Return candidate models for an exact, prefixed, or unnamed advertisement."""
    advertisements = advertisement_models()
    if name is None:
        return advertisements[None]
    if exact := advertisements.get(name):
        return exact
    return list(
        dict.fromkeys(
            model
            for prefix, models in advertisements.items()
            if prefix is not None and name.startswith(prefix)
            for model in models
        )
    )


def _resolve_register(
    value: int | str,
    rows: Mapping[str, tuple[Literal["primary", "config", "diagnostic"], _RawMapping]],
) -> int:
    while isinstance(value, str):
        value = rows[value.removeprefix("@")][1]["register"]
    return value


def _build_entity(
    key: str,
    group: Literal["primary", "config", "diagnostic"],
    row: _RawMapping,
    rows: Mapping[str, tuple[Literal["primary", "config", "diagnostic"], _RawMapping]],
    maps: _RawMapping,
    status_frequency: Frequency,
) -> ControllerEntityMetadata:
    default_status = "register" not in row and (
        row.get("platform") == "button"
        or (row.get("action") == "actuator_test" and "write_command" in row)
    )
    register = _resolve_register("@status" if default_status else row["register"], rows)
    write_command = (
        _resolve_register(row["write_command"], rows)
        if "write_command" in row
        else register
    )
    value_map: dict[int, str] | None = row.get("value_map")
    validate: dict[str, int] | None = row.get("validate")
    min_value = validate.get("min") if validate else None
    max_value = validate.get("max") if validate else None

    if "platform" in row:
        platform: PlatformName = row["platform"]
        signed: bool = row.get("signed", False)
    elif group == "config":
        if value_map:
            platform = "select"
            signed = row.get("signed", False)
        else:
            platform = "number"
            signed = row.get("signed", True)
            if min_value is None:
                min_value = 0
    else:
        platform = "sensor"
        signed = row.get("signed", False)

    bitmask_raw = row.get("bitmask_map")
    bitmask_map: dict[int, str] | None = (
        maps[bitmask_raw.removeprefix("@")]
        if isinstance(bitmask_raw, str)
        else bitmask_raw
    )
    poll_dependencies = tuple(
        _resolve_register(dep, rows) for dep in row.get("poll_dependencies", ())
    )
    refresh_registers = tuple(
        _resolve_register(dep, rows) for dep in row.get("refresh_registers", ())
    )
    commands: tuple[tuple[int, int | Literal["current"]], ...] = tuple(
        (_resolve_register(cmd["register"], rows), cmd["value"])
        for cmd in row.get("commands", ())
    )
    attributes = tuple(
        EntityAttributeMetadata(
            key=attr["key"],
            register=attr["register"],
            signed=attr.get("signed", False),
            scale=attr.get("scale", 1),
        )
        for attr in row.get("attributes", ())
    )
    require_mask: int | None = row.get("require_mask")
    require_register = (
        (
            _resolve_register(row["require_register"], rows)
            if "require_register" in row
            else register
        )
        if require_mask is not None
        else None
    )
    return ControllerEntityMetadata(
        entity_key=key,
        register=register,
        write_command=write_command,
        entity_category=None if group == "primary" else group,
        entity_registry_enabled_default=row.get(
            "entity_registry_enabled_default", False
        ),
        update_frequency=row.get(
            "update_frequency", status_frequency if default_status else "slow"
        ),
        signed=signed,
        scale=row.get("scale", 1),
        native_unit_of_measurement=row.get("native_unit_of_measurement"),
        platform=platform,
        min_value=min_value,
        max_value=max_value,
        value_map=value_map,
        value_map_match=row.get("value_map_match"),
        value_mask=row.get("value_mask"),
        bitmask_map=bitmask_map,
        zero_means=row.get("zero_means"),
        device_class=row.get("device_class"),
        state_class=row.get("state_class"),
        suggested_display_precision=row.get("suggested_display_precision"),
        installer_only=row.get("installer_only", group == "config"),
        skip_maintenance_temperature_check=row.get(
            "skip_maintenance_temperature_check", False
        ),
        poll_dependencies=poll_dependencies,
        refresh_registers=refresh_registers,
        refresh_tier=row.get("refresh_tier"),
        commands=commands,
        disconnect=row.get("disconnect", False),
        behavior=row.get("behavior"),
        on_mask=row.get("on_mask"),
        require_register=require_register,
        require_mask=require_mask,
        action=row.get("action"),
        attributes=attributes,
    )


def _merge_section(
    base_doc: _RawMapping, override_doc: _RawMapping, section: str
) -> _RawMapping:
    """Overlay each entry one level deep, replacing its nested values."""
    merged: _RawMapping = dict(base_doc.get(section, {}))
    for key, value in override_doc.get(section, {}).items():
        previous = merged.get(key)
        if isinstance(previous, dict) and isinstance(value, dict):
            value = previous | value
        merged[key] = value
    return merged


def _load_base_profile(filename: str) -> ControllerProfile:
    if (profile := _BASE_PROFILE_CACHE.get(filename)) is not None:
        return profile
    base_doc = _read_yaml("common.yaml")
    override_doc = _read_yaml(filename)
    maps = _merge_section(base_doc, override_doc, "_maps")
    rows: dict[str, tuple[Literal["primary", "config", "diagnostic"], _RawMapping]] = {
        key: (group, row)
        for group in _GROUPS
        for key, row in sorted(_merge_section(base_doc, override_doc, group).items())
    }
    status_frequency: Frequency = rows["status"][1].get("update_frequency", "slow")
    catalog = {
        key: _build_entity(key, group, row, rows, maps, status_frequency)
        for key, (group, row) in rows.items()
    }
    protocol = cast(
        ProtocolSettings, _merge_section(base_doc, override_doc, "protocol")
    )
    profile = ControllerProfile(catalog, protocol)
    _BASE_PROFILE_CACHE[filename] = profile
    return profile


def is_profile_cached(model: str) -> bool:
    """Return whether loading the selected model needs no disk I/O."""
    return model in _PROFILE_CACHE or (
        bool(_controller_models.cache_info().currsize)
        and _controller_models()[model]["profile"] in _BASE_PROFILE_CACHE
    )


def load_profile(model: str) -> ControllerProfile:
    """Load the bundled profile for the selected controller model."""
    if (profile := _PROFILE_CACHE.get(model)) is not None:
        return profile
    model_def = _controller_models()[model]
    base = _load_base_profile(model_def["profile"])
    entities = dict(base.entities)
    entities["controller_language"] = replace(
        entities["controller_language"],
        value_map=dict(enumerate(model_def["languages"])),
    )
    profile = ControllerProfile(entities, base.protocol)
    _PROFILE_CACHE[model] = profile
    return profile


@cache
def _scale_digits(scale: float) -> int:
    exponent = Decimal(str(scale)).as_tuple().exponent
    assert isinstance(exponent, int)
    return max(0, -exponent)


def scale_value(value: int, scale: float) -> int | float:
    """Scale a register integer without binary floating-point drift."""
    if isinstance(scale, int):
        return value * scale
    return round(value * scale, _scale_digits(scale))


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
    if item.min_value is not None:
        low = max(low, item.min_value)
    if item.max_value is not None:
        high = min(high, item.max_value)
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
    if (bitmask := item.bitmask_map) is not None:
        if not value:
            return NO_ACTIVE_FLAGS
        known, unknown = _split_bitmask(bitmask, value)
        if unknown:
            prefix = "Unknown bit" if len(unknown) == 1 else "Unknown bits"
            known.append(f"{prefix} {', '.join(map(str, unknown))}")
        return ", ".join(known)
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


def _split_bitmask(
    labels_by_mask: Mapping[int, str],
    value: int,
) -> tuple[list[str], list[int]]:
    """Separate known flag labels from unrecognized set bit indices."""
    known = [label for mask, label in labels_by_mask.items() if value & mask]
    unknown = [
        bit
        for bit in range(16)
        if value & (mask := 1 << bit) and mask not in labels_by_mask
    ]
    return known, unknown


def bitmask_labels(
    labels_by_mask: Mapping[int, str],
    value: int | None,
) -> list[str]:
    """Label set bits in a validated word, including unrecognized flags."""
    if not value:
        return []
    known, unknown = _split_bitmask(labels_by_mask, value)
    return [*known, *(f"Unknown bit {bit}" for bit in unknown)]


def validated_raw_value(
    item: ControllerEntityMetadata, value: int | None
) -> int | None:
    """Extract a packed value or decode signedness, then check configured limits."""
    if value is None:
        return None
    mask = item.value_mask
    value = _decode_word(value, item.signed) if mask is None else value & mask
    if (minimum := item.min_value) is not None and value < minimum:
        return None
    if (maximum := item.max_value) is not None and value > maximum:
        return None
    return value


def _decode_word(value: int, signed: bool) -> int:
    return value - 0x10000 if signed and value > 0x7FFF else value
