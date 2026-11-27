"""Fumis AIR Home Assistant integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .coordinator import FumisAirCoordinator
from .parameters import load_profile

PLATFORMS = ("sensor", "binary_sensor", "number", "switch", "select", "button")
type FumisAirConfigEntry = ConfigEntry[FumisAirCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: FumisAirConfigEntry) -> bool:
    """Set up a configured fireplace controller."""
    profile = await hass.async_add_executor_job(load_profile, entry.data["model"])
    coordinator = FumisAirCoordinator(hass, entry, profile)
    entry.async_on_unload(coordinator.connection.async_shutdown)
    await coordinator.async_setup()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    for scheduled_coordinator in coordinator.coordinators.values():
        await scheduled_coordinator.async_refresh()

    return True


async def async_unload_entry(hass: HomeAssistant, entry: FumisAirConfigEntry) -> bool:
    """Unload a configured controller."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
