"""Home Assistant test fixtures without a running Bluetooth adapter."""

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from homeassistant import loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant


@pytest_asyncio.fixture
async def hass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[HomeAssistant]:
    """Run real config flows and registries without starting integrations."""
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    loader.async_setup(instance)
    instance.config_entries = ConfigEntries(instance, {})
    instance.config.components.update(
        {"bluetooth", "bluetooth_adapters", "integration"}
    )
    await instance.config_entries.async_initialize()
    monkeypatch.setattr(
        instance.config_entries, "async_setup", AsyncMock(return_value=True)
    )
    try:
        yield instance
    finally:
        await instance.async_stop(force=True)
