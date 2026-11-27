"""Shared controller examples for Home Assistant tests."""

from types import MappingProxyType

from custom_components.fumis_air import FumisAirConfigEntry
from custom_components.fumis_air.const import (
    CONF_ADVANCED_CONTROLLER_ACCESS,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)
from homeassistant.config_entries import SOURCE_USER, ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_MODEL

ADDRESS = "aa:bb:cc:dd:ee:ff"
AIR = "Fumis AIR"
SENSO = "Tulikivi Senso"


def make_entry(
    address: str = ADDRESS,
    *,
    model: str = SENSO,
    access: str | None = None,
    state: ConfigEntryState = ConfigEntryState.NOT_LOADED,
    version: int = CONFIG_ENTRY_VERSION,
) -> FumisAirConfigEntry:
    """Build a real entry; ask explicitly for a legacy version in migration tests."""
    return ConfigEntry(
        data={CONF_MODEL: model},
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options={CONF_ADVANCED_CONTROLLER_ACCESS: access} if access else {},
        source=SOURCE_USER,
        state=state,
        subentries_data=None,
        title=model,
        unique_id=address,
        version=version,
    )


def word_frame(word: int) -> bytes:
    """Build an expected five-word frame independently of the integration's encoder."""
    return word.to_bytes(2, "big", signed=word < 0) * 5
