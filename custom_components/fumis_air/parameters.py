"""Load model catalogs from the bundled YAML profiles."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

import yaml


@dataclass(frozen=True)
class EntityAttributeMetadata:
    """A register-backed value exposed as an entity attribute."""

    key: str
    register: int
    signed: bool = False
    scale: float = 1


@dataclass(frozen=True)
class ControllerEntityMetadata:
    """Resolved entity metadata from a controller profile."""

    entity_key: str
    register: int
    name: str
    write_command: int
    entity_category: str | None = None
    entity_registry_enabled_default: bool = False
    update_frequency: str = "slow"
    signed: bool = False
    icon: str | None = None
    scale: float = 1
    native_unit_of_measurement: str | None = None
    platform: str = "sensor"
    validate: dict[str, int] | None = None
    value_map: dict[int, str] | None = None
    value_map_match: str | None = None
    value_mask: int | None = None
    bitmask_map: dict[int, str] | None = None
    zero_means: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    suggested_display_precision: int | None = None
    installer_only: bool = False
    poll_dependencies: tuple[int, ...] = ()
    commands: tuple[tuple[int, int | Literal["current"]], ...] = ()
    disconnect: bool = False
    behavior: str | None = None
    on_mask: int | None = None
    require_mask: int | None = None
    action: str | None = None
    attributes: tuple[EntityAttributeMetadata, ...] = ()

    @property
    def raw_limits(self) -> tuple[int, int]:
        return self.validate["min"], self.validate["max"]


@dataclass(frozen=True)
class ControllerProfile:
    """Prepared entities and protocol metadata for one controller model."""

    entities: dict[str, ControllerEntityMetadata]
    protocol: dict


_PROFILE_DIR = Path(__file__).with_name("profiles")


def _read_yaml(filename: str) -> dict:
    with (_PROFILE_DIR / filename).open(encoding="utf-8") as profile_file:
        return yaml.safe_load(profile_file)


@cache
def _controller_models() -> dict[str, dict]:
    return {row["name"]: row for row in _read_yaml("profiles.yaml")["profiles"]}


@cache
def advertisement_models() -> dict[str | None, list[str]]:
    """Index advertised names, with all models available for unnamed devices."""
    models = _controller_models()
    matches: dict[str | None, list[str]] = {None: list(models)}
    for model, row in models.items():
        for name in row["advertised_names"]:
            matches.setdefault(name, []).append(model)
    return matches


def _merge_section(common: dict, specific: dict, section: str) -> dict:
    merged = common.get(section, {}).copy()
    for key, value in specific.get(section, {}).items():
        merged[key] = merged.get(key, {}) | value if isinstance(value, dict) else value
    return merged


@cache
def _load_profile(filename: str) -> ControllerProfile:
    common = _read_yaml("common.yaml")
    specific = _read_yaml(filename)
    maps = _merge_section(common, specific, "_maps")
    rows = {
        key: {
            "entity_category": None if group == "primary" else group,
            "installer_only": group == "config",
            "signed": group == "diagnostic",
            **row,
        }
        for group in ("primary", "config", "diagnostic")
        for key, row in sorted(_merge_section(common, specific, group).items())
    }

    def resolve_register(value: int | str) -> int:
        return rows[value.removeprefix("@")]["register"] if isinstance(value, str) else value

    catalog = {}
    for key, row in rows.items():
        if row["installer_only"] and "platform" not in row:
            row.update(platform="select" if row.get("value_map") else "number", signed=True)
            if row["platform"] == "number":
                row["validate"] = {"min": 0, **row["validate"]}
        row["register"] = resolve_register(row["register"])
        row["write_command"] = resolve_register(row.get("write_command", row["register"]))
        if isinstance(labels := row.get("bitmask_map"), str):
            row["bitmask_map"] = maps[labels.removeprefix("@")]
        row["commands"] = tuple(
            (resolve_register(step["register"]), step["value"])
            for step in row.get("commands", ())
        )
        row["poll_dependencies"] = tuple(map(resolve_register, row.get("poll_dependencies", ())))
        row["attributes"] = tuple(
            EntityAttributeMetadata(**attribute) for attribute in row.get("attributes", ())
        )
        catalog[key] = ControllerEntityMetadata(entity_key=key, **row)

    return ControllerProfile(entities=catalog, protocol=_merge_section(common, specific, "protocol"))


def load_profile(model: str) -> ControllerProfile:
    """Load the bundled profile for the selected controller model."""
    return _load_profile(_controller_models()[model]["profile"])


def decode_catalog_value(
    item: ControllerEntityMetadata, value: int | None
) -> int | float | str | None:
    """Decode a mapped or scaled controller value."""
    value = validated_raw_value(item, value)
    if value is None:
        return None
    if (labels := item.value_map) is not None:
        if item.value_map_match == "upper_bound":
            upper_bound = min((key for key in labels if value <= key), default=None)
            return None if upper_bound is None else labels[upper_bound]
        return labels.get(value, f"Unknown ({value})" if item.platform == "sensor" else None)
    if item.bitmask_map is not None:
        return ", ".join(bitmask_labels(item.bitmask_map, value)) or f"Unknown ({value})"
    return value * item.scale


def decode_catalog_attributes(
    item: ControllerEntityMetadata,
    values: Mapping[int, int],
) -> dict[str, int | float] | None:
    """Decode present additional readings for a catalog entity."""
    return {
        attribute.key: _decode_word(values[attribute.register], attribute.signed) * attribute.scale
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
    limits = item.validate or {}
    return value if limits.get("min", value) <= value <= limits.get("max", value) else None


def _decode_word(value: int, signed: bool) -> int:
    return value - 0x10000 if signed and value > 0x7FFF else value




