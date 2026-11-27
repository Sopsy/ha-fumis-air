"""Provide identifier-free diagnostics for a configured controller."""

from typing import TYPE_CHECKING

from homeassistant.components.bluetooth import async_address_present
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MODEL
from homeassistant.core import HomeAssistant

from .const import (
    ADVANCED_CONTROLLER_ACCESS_HIDDEN,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    CONF_FIREBOX_GLASS_AREA,
    CONF_FIREBOX_GLASS_TYPE,
    CONF_STONE_THERMAL_LAG,
)
from .heat_output import heat_output_config
from .identity import bluetooth_address

if TYPE_CHECKING:
    from . import FumisAirConfigEntry

type DiagnosticsValue = str | int | float | bool | list[str] | None


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: FumisAirConfigEntry
) -> dict[str, DiagnosticsValue]:
    """Report configuration and poll health without identifiers or raw readings."""
    data: dict[str, DiagnosticsValue] = {
        CONF_MODEL: entry.data[CONF_MODEL],
        CONF_ADVANCED_CONTROLLER_ACCESS: entry.options.get(
            CONF_ADVANCED_CONTROLLER_ACCESS, ADVANCED_CONTROLLER_ACCESS_HIDDEN
        ),
        "state": entry.state.value,
        "bluetooth_reachable": async_address_present(
            hass, bluetooth_address(entry), connectable=True
        ),
    }
    if entry.state is ConfigEntryState.LOADED:
        coordinator = entry.runtime_data
        assert coordinator.device_info is not None
        version = coordinator.device_info.sw_version
        data["firmware_version"] = version if isinstance(version, str) else None
        data["supported_optional_features"] = sorted(
            key
            for key, item in coordinator.profile.entities.items()
            if item.require_mask is not None and key in coordinator.catalog
        )
        data["poll_last_update_success"] = coordinator.last_update_success
        data["poll_last_error"] = (
            type(
                coordinator.last_exception.__cause__ or coordinator.last_exception
            ).__name__
            if not coordinator.last_update_success
            and coordinator.last_exception is not None
            else None
        )
        if "controller_heat_output" in coordinator.profile.entities:
            config = heat_output_config(entry.options)
            data["room_temperature_sensor_configured"] = (
                config.room_entity_id is not None
            )
            data[CONF_STONE_THERMAL_LAG] = config.stone_thermal_lag_hours
            data[CONF_FIREBOX_GLASS_AREA] = config.firebox_glass_area_m2
            data[CONF_FIREBOX_GLASS_TYPE] = config.firebox_glass_type
    return data
