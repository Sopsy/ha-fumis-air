"""Fumis AIR Home Assistant integration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_MODEL, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import entity_registry as er

from .coordinator import FumisAirCoordinator
from .entity import visible_catalog_entities
from .identity import entry_address
from .parameters import ControllerProfile, is_profile_cached, load_profile

PLATFORMS = (
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.BUTTON,
)
type FumisAirConfigEntry = ConfigEntry[FumisAirCoordinator]


async def async_load_profile(hass: HomeAssistant, model: str) -> ControllerProfile:
    """Load a controller profile without hopping threads once cached."""
    if is_profile_cached(model):
        return load_profile(model)
    return await hass.async_add_executor_job(load_profile, model)


def _async_prune_stale_entities(
    hass: HomeAssistant, entry: FumisAirConfigEntry
) -> None:
    """Remove registry entries no longer exposed by this controller or its options."""
    prefix = f"{entry_address(entry)}_"
    valid: set[tuple[str, str]] = {
        (item.platform, f"{prefix}{item.entity_key}")
        for item in visible_catalog_entities(entry)
    }
    if "controller_heat_output" in entry.runtime_data.catalog:
        valid.add((Platform.SENSOR, f"{prefix}heat_charge"))
        valid.add((Platform.SENSOR, f"{prefix}heat_output"))
        valid.add((Platform.SENSOR, f"{prefix}total_heat_delivered"))
    registry = er.async_get(hass)
    for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (entity_entry.domain, entity_entry.unique_id) not in valid:
            registry.async_remove(entity_entry.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: FumisAirConfigEntry) -> None:
    """Set up a configured fireplace controller."""
    profile = await async_load_profile(hass, entry.data[CONF_MODEL])
    coordinator = FumisAirCoordinator(hass, entry, profile)

    async def _async_stop(_: Event) -> None:
        await coordinator.async_shutdown()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )
    await coordinator.async_setup()
    coordinator.async_track_advertisements()
    entry.runtime_data = coordinator
    _async_prune_stale_entities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Don't hold up setup for the first poll; unloading cancels it.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{entry.title} initial refresh"
    )


async def async_unload_entry(hass: HomeAssistant, entry: FumisAirConfigEntry) -> None:
    """Unload a configured controller."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
