"""Home Assistant test fixtures without a running Bluetooth adapter."""

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from homeassistant import loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er


@pytest_asyncio.fixture
async def hass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[HomeAssistant]:
    """Run real config flows and registries without starting integrations."""
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    loader.async_setup(instance)
    instance.config_entries = ConfigEntries(instance, {})
    instance.config.components.update({"bluetooth", "bluetooth_adapters"})
    await instance.config_entries.async_initialize()
    monkeypatch.setattr(
        instance.config_entries, "async_setup", AsyncMock(return_value=True)
    )
    try:
        yield instance
    finally:
        await instance.async_stop(force=True)


async def async_load_registries(hass: HomeAssistant) -> er.EntityRegistry:
    """Load empty device and entity registries for tests that exercise platforms."""
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    return er.async_get(hass)
