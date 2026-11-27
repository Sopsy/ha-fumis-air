"""Shared Home Assistant device and entity identifiers."""

from typing import TYPE_CHECKING

from homeassistant.const import CONF_MODEL
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.typing import Undefined

from .const import DOMAIN

if TYPE_CHECKING:
    from . import FumisAirConfigEntry


def entry_address(entry: FumisAirConfigEntry) -> str:
    """Return the lowercase Bluetooth address stored as this entry's unique ID."""
    assert entry.unique_id is not None
    return entry.unique_id.lower()


def bluetooth_address(entry: FumisAirConfigEntry) -> str:
    """Return the uppercase Bluetooth address expected by Home Assistant Bluetooth."""
    return entry_address(entry).upper()


def device_info(entry: FumisAirConfigEntry, firmware_version: str | None) -> DeviceInfo:
    """Build the device metadata shared by all entities for this entry."""
    address = entry_address(entry)
    return DeviceInfo(
        connections={(CONNECTION_BLUETOOTH, address.upper())},
        identifiers={(DOMAIN, address)},
        name=entry.title,
        manufacturer="ATech elektronika d.o.o.",
        model=entry.data[CONF_MODEL],
        sw_version=firmware_version if firmware_version is not None else Undefined,
    )


def entity_unique_id(entry: FumisAirConfigEntry, entity_key: str) -> str:
    """Build a stable entity ID from the entry's Bluetooth address."""
    return f"{entry_address(entry)}_{entity_key}"
