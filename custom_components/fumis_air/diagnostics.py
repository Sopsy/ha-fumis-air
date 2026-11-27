"""Provide identifier-free diagnostics for a configured controller."""

from typing import TYPE_CHECKING

from homeassistant.components.bluetooth import async_address_present
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_MODEL
from homeassistant.core import HomeAssistant

from .const import ADVANCED_CONTROLLER_ACCESS_HIDDEN, CONF_ADVANCED_CONTROLLER_ACCESS
from .identity import entry_address

if TYPE_CHECKING:
    from . import FumisAirConfigEntry

type DiagnosticsValue = (
    str | bool | list[str] | dict[str, bool] | dict[str, str | None] | None
)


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
            hass, entry_address(entry), connectable=True
        ),
    }
    if entry.state is ConfigEntryState.LOADED:
        owner = entry.runtime_data
        assert owner.device_info is not None
        version = owner.device_info.sw_version
        data["firmware_version"] = version if isinstance(version, str) else None
        data["supported_optional_features"] = sorted(
            key
            for key, item in owner.profile.entities.items()
            if item.require_mask is not None and key in owner.catalog
        )
        data["poll_last_update_success"] = {
            frequency: coordinator.last_update_success
            for frequency, coordinator in owner.coordinators.items()
        }
        data["poll_last_error"] = {
            frequency: (
                type(
                    coordinator.last_exception.__cause__ or coordinator.last_exception
                ).__name__
                if not coordinator.last_update_success
                and coordinator.last_exception is not None
                else None
            )
            for frequency, coordinator in owner.coordinators.items()
        }
    return data
