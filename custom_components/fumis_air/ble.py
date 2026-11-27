"""Bluetooth connection helpers for supported fireplace controllers."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
import logging
from typing import TYPE_CHECKING

from bleak.exc import (
    BleakCharacteristicNotFoundError,
    BleakError,
    BleakGATTProtocolError,
    BleakGATTProtocolErrorCode,
)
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
_GATT_ERROR_PREFIX = "Bluetooth GATT Error "
_PAIRING_ERRORS = (
    BleakGATTProtocolErrorCode.INSUFFICIENT_AUTHENTICATION,
    BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION,
)
_PAIRING_TIMEOUT_SECONDS = 30


class FumisAirConnectionError(ConnectionError):
    """The Bluetooth link to the controller is unavailable or was lost."""


class FumisAirPairingError(BleakError):
    """The Bluetooth connection could not be secured."""


def is_pairing_required(err: Exception) -> bool:
    """Recognize pairing-related ATT statuses, including ESPHome's plain errors."""
    if isinstance(err, FumisAirPairingError):
        return True
    if isinstance(err, BleakGATTProtocolError):
        return err.code in _PAIRING_ERRORS
    if not isinstance(err, BleakError):
        return False
    header, _, _ = str(err).partition(" description=")
    return header.startswith(_GATT_ERROR_PREFIX) and any(
        header.endswith(f" error={code.value}") for code in _PAIRING_ERRORS
    )


def is_retryable_controller_error(err: Exception) -> bool:
    """Return whether a failed poll may succeed on an immediate retry."""
    if is_pairing_required(err) or isinstance(
        err,
        (
            BleakCharacteristicNotFoundError,
            BleakGATTProtocolError,
            FumisAirProtocolError,
        ),
    ):
        return False
    return not (isinstance(err, BleakError) and str(err).startswith(_GATT_ERROR_PREFIX))


def _is_link_loss(err: BaseException, client: "BleakClient | None") -> bool:
    """Keep GATT and pairing errors distinct even when the backend disconnects."""
    return (
        isinstance(err, BleakError)
        and (client is None or not client.is_connected)
        and is_retryable_controller_error(err)
    )


async def async_pair(client: "BleakClient") -> None:
    """Ask the Bluetooth backend to secure the current connection."""
    try:
        async with asyncio.timeout(_PAIRING_TIMEOUT_SECONDS):
            await client.pair()
    except (BleakError, OSError, NotImplementedError) as err:
        reason = str(err) or type(err).__name__
        raise FumisAirPairingError(reason) from err


async def async_connect(ble_device: "BLEDevice | None", address: str) -> "BleakClient":
    """Connect and validate the controller GATT profile."""
    if ble_device is None:
        raise FumisAirConnectionError("No connectable Bluetooth device is available")

    client = await establish_connection(
        BleakClientWithServiceCache,
        ble_device,
        address,
        timeout=15,
    )
    try:
        _require_register_service(client)
    except BaseException:
        await async_disconnect(client)
        raise
    return client


def _require_register_service(client: "BleakClient") -> None:
    service = client.services.get_service(SERVICE_UUID)
    if service is None or any(
        service.get_characteristic(uuid) is None
        for uuid in (CHARACTERISTIC_ADDRESS_UUID, CHARACTERISTIC_DATA_UUID)
    ):
        raise FumisAirProtocolError(
            "Missing controller register service or characteristics"
        )


async def async_disconnect(client: "BleakClient") -> None:
    """Disconnect cleanly and release the adapter connection slot."""
    if client.is_connected:
        try:
            await client.disconnect()
        except (BleakError, OSError):
            _LOGGER.debug("Error disconnecting from controller", exc_info=True)


class RegisterConnection:
    """Retain one BLE client and serialize register transactions."""

    def __init__(self, connect: "Callable[[], Awaitable[BleakClient]]") -> None:
        """Initialize a connection with no active client."""
        self._connect = connect
        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self._pair_on_connect = False
        self._closed = False

    async def _async_get_client(self) -> "BleakClient":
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
    async def async_transaction(self) -> "AsyncIterator[BleakClient]":
        """Serialize a client operation and discard broken or cancelled links."""
        async with self._lock:
            if self._closed:
                raise FumisAirConnectionError("The controller entry is unloaded")
            client = None
            try:
                client = await self._async_get_client()
                yield client
            except (asyncio.CancelledError, *CONTROLLER_ERRORS) as err:
                lost_link = _is_link_loss(err, client)
                await self.async_drop_client()
                if lost_link:
                    raise FumisAirConnectionError(
                        str(err) or type(err).__name__
                    ) from err
                raise

    async def async_shutdown(self) -> None:
        """Prevent new transactions and disconnect when the current one ends."""
        self._closed = True
        async with self._lock:
            await self.async_drop_client()

    async def async_read_registers(
        self, registers: Iterable[int], *, client: "BleakClient | None" = None
    ) -> dict[int, int]:
        """Read registers with per-frame locking unless already in a transaction."""
        values = {}
        for batch in register_batches(registers):
            if client is not None:
                # A guarded write must not pair or retry halfway through its transaction.
                values.update(await read_register_batch(client, batch))
                continue
            async with self.async_transaction() as connection:
                try:
                    batch_values = await read_register_batch(connection, batch)
                except BleakError as err:
                    if self._pair_on_connect or not is_pairing_required(err):
                        raise
                    self._pair_on_connect = True
                    await async_pair(connection)
                    batch_values = await read_register_batch(connection, batch)
                values.update(batch_values)
        return values
