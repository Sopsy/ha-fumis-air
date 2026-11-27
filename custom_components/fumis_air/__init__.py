"""Fumis AIR Home Assistant integration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_MODEL, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import entity_registry as er

from .const import CONFIG_ENTRY_VERSION, DOMAIN
from .coordinator import FumisAirCoordinator
from .parameters import load_profile

PLATFORMS = (
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.BUTTON,
)
type FumisAirConfigEntry = ConfigEntry[FumisAirCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: FumisAirConfigEntry) -> None:
    """Set up a configured fireplace controller."""
    profile = await hass.async_add_executor_job(load_profile, entry.data[CONF_MODEL])
    coordinator = FumisAirCoordinator(hass, entry, profile)
    entry.async_on_unload(coordinator.async_shutdown)
    await coordinator.async_setup()
    coordinator.async_track_advertisements()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Don't hold up setup for the first poll of every group; unloading cancels it.
    entry.async_create_background_task(
        hass, coordinator.async_initial_refresh(), f"{entry.title} initial refresh"
    )


async def async_unload_entry(hass: HomeAssistant, entry: FumisAirConfigEntry) -> None:
    """Unload a configured controller."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: FumisAirConfigEntry) -> None:
    """Remove the redundant domain from existing entity unique IDs in place."""
    if entry.version > CONFIG_ENTRY_VERSION:
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="newer_config_entry_version"
        )
    if entry.version == 1:
        legacy_prefix = f"{DOMAIN}_{str(entry.unique_id).lower()}_"

        @callback
        def _migrate_unique_id(
            registry_entry: er.RegistryEntry,
        ) -> dict[str, str] | None:
            if (
                registry_entry.platform == DOMAIN
                and registry_entry.unique_id.startswith(legacy_prefix)
            ):
                return {
                    "new_unique_id": registry_entry.unique_id.removeprefix(f"{DOMAIN}_")
                }
            return None

        await er.async_migrate_entries(hass, entry.entry_id, _migrate_unique_id)
        hass.config_entries.async_update_entry(entry, version=CONFIG_ENTRY_VERSION)
