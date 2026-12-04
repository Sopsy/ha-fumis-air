"""Provide identifier-free diagnostics for a configured controller."""

from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MODEL
from homeassistant.core import HomeAssistant

from .const import ADVANCED_CONTROLLER_ACCESS_HIDDEN, CONF_ADVANCED_CONTROLLER_ACCESS

if TYPE_CHECKING:
    from . import FumisAirConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: FumisAirConfigEntry
) -> dict[str, str | dict[str, bool] | None]:
    """Report configuration and poll health without identifiers or raw readings."""
    data: dict[str, str | dict[str, bool] | None] = {
        CONF_MODEL: entry.data[CONF_MODEL],
        CONF_ADVANCED_CONTROLLER_ACCESS: entry.options.get(
            CONF_ADVANCED_CONTROLLER_ACCESS, ADVANCED_CONTROLLER_ACCESS_HIDDEN
        ),
        "state": entry.state.value,
    }
    if entry.state is ConfigEntryState.LOADED:
        owner = entry.runtime_data
        assert owner.device_info is not None
        version = owner.device_info.sw_version
        data["firmware_version"] = version if isinstance(version, str) else None
        data["poll_last_update_success"] = {
            frequency: coordinator.last_update_success
            for frequency, coordinator in owner.coordinators.items()
        }
    return data
