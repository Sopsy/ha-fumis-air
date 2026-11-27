"""Bluetooth connection helpers for supported fireplace controllers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager, nullcontext
from functools import partial
from typing import TYPE_CHECKING

from bleak.exc import BleakError, BleakGATTProtocolError, BleakGATTProtocolErrorCode
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .protocol import (
    CHARACTERISTIC_ADDRESS_UUID,
    CHARACTERISTIC_DATA_UUID,
    SERVICE_UUID,
    FumisAirProtocolError,
    read_register_batch,
    register_batches,
)

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.device import BLEDevice

_LOGGER = logging.getLogger(__name__)
CONTROLLER_ERRORS = (BleakError, OSError, FumisAirProtocolError)
PAIRING_HELP = (
    "Pair the controller on the Bluetooth adapter or ESPHome proxy used by Home Assistant. "
    "See the integration README for pairing instructions."
)
_PAIRING_ERRORS = (
    BleakGATTProtocolErrorCode.INSUFFICIENT_AUTHENTICATION,
    BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION,
)
_PAIRING_TIMEOUT_SECONDS = 30


def is_pairing_required(err: Exception) -> bool:
    """Recognize pairing-related ATT statuses, including ESPHome's plain errors."""
    if isinstance(err, BleakGATTProtocolError):
        return err.code in _PAIRING_ERRORS
    if not isinstance(err, BleakError):
        return False
    header, _, _ = str(err).partition(" description=")
    return header.startswith("Bluetooth GATT Error ") and any(
        header.endswith(f" error={code.value}") for code in _PAIRING_ERRORS
    )


async def async_pair(client: BleakClient) -> None:
    """Ask the Bluetooth backend to secure the current connection."""
    try:
        async with asyncio.timeout(_PAIRING_TIMEOUT_SECONDS):
            await client.pair()
    except (BleakError, OSError, NotImplementedError) as err:
        reason = str(err) or type(err).__name__
        raise BleakError(f"Bluetooth pairing failed: {reason}. {PAIRING_HELP}") from err


async def async_connect(ble_device: BLEDevice | None, address: str) -> BleakClient:
    """Connect and validate the controller GATT profile."""
    if ble_device is None:
        raise ConnectionError("No connectable Bluetooth device is available")

    client = await establish_connection(
        BleakClientWithServiceCache,
        ble_device,
        address,
        timeout=15,
    )
    try:
        service = client.services.get_service(SERVICE_UUID)
        if service is None or any(
            service.get_characteristic(uuid) is None
            for uuid in (CHARACTERISTIC_ADDRESS_UUID, CHARACTERISTIC_DATA_UUID)
        ):
            raise FumisAirProtocolError("Missing controller register service or characteristics")
    except Exception:
        await async_disconnect(client)
        raise
    return client


async def async_disconnect(client: BleakClient) -> None:
    """Disconnect cleanly and release the adapter connection slot."""
    if client.is_connected:
        try:
            await client.disconnect()
        except (BleakError, OSError):
            _LOGGER.debug("Error disconnecting from controller", exc_info=True)


class RegisterConnection:
    """Retain one BLE client and serialize register transactions."""

    def __init__(self, connect: Callable[[], Awaitable[BleakClient]]) -> None:
        self._connect = connect
        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self._pair_on_connect = False
        self._closed = False

    async def async_get_client(self) -> BleakClient:
        """Return the client, reconnecting if lost, while in a transaction."""
        if self._client is None or not self._client.is_connected:
            self._client = await self._connect()
            if self._pair_on_connect:
                await async_pair(self._client)
        return self._client

    async def async_drop_client(self) -> None:
        """Forget and disconnect the client while in a transaction."""
        client, self._client = self._client, None
        if client is not None:
            await async_disconnect(client)

    @asynccontextmanager
    async def async_transaction(self) -> AsyncIterator[BleakClient]:
        """Serialize a client operation and discard broken or cancelled links."""
        async with self._lock:
            if self._closed:
                raise ConnectionError("The controller entry is unloaded")
            try:
                yield await self.async_get_client()
            except (asyncio.CancelledError, *CONTROLLER_ERRORS):
                await self.async_drop_client()
                raise

    async def async_shutdown(self) -> None:
        """Prevent new transactions and disconnect when the current one ends."""
        self._closed = True
        async with self._lock:
            await self.async_drop_client()

    async def async_read_registers(
        self, registers: Iterable[int], *, client: BleakClient | None = None
    ) -> dict[int, int]:
        """Read registers with per-frame locking unless already in a transaction."""
        transaction = self.async_transaction if client is None else partial(nullcontext, client)
        values = {}
        for batch in register_batches(registers):
            async with transaction() as connection:
                try:
                    batch_values = await read_register_batch(connection, batch)
                except BleakError as err:
                    if client is not None or self._pair_on_connect or not is_pairing_required(err):
                        raise
                    self._pair_on_connect = True
                    await async_pair(connection)
                    batch_values = await read_register_batch(connection, batch)
                values.update(batch_values)
        return values
