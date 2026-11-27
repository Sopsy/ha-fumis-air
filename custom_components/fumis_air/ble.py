"""Bluetooth connection helpers for supported fireplace controllers."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
import logging
import math
from time import monotonic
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
_RECONNECT_DELAY_SECONDS = 5
_MAX_RECONNECT_DELAY_SECONDS = 60


class FumisAirConnectionError(ConnectionError):
    """The Bluetooth link to the controller is unavailable or was lost."""


class FumisAirUnavailableError(FumisAirConnectionError):
    """No link can be opened now, so an immediate retry would not help."""


class FumisAirPairingError(BleakError):
    """The Bluetooth connection could not be secured."""


class FumisAirServiceError(FumisAirProtocolError):
    """The connected device does not offer the controller register service."""


def error_detail(err: BaseException) -> str:
    """Describe an error, naming its type when it has no message."""
    return str(err) or type(err).__name__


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
            FumisAirUnavailableError,
        ),
    ):
        return False
    return not (isinstance(err, BleakError) and str(err).startswith(_GATT_ERROR_PREFIX))


async def async_pair(client: "BleakClient") -> None:
    """Ask the Bluetooth backend to secure the current connection."""
    try:
        async with asyncio.timeout(_PAIRING_TIMEOUT_SECONDS):
            await client.pair()
    except (BleakError, OSError, NotImplementedError) as err:
        raise FumisAirPairingError(error_detail(err)) from err


async def async_connect(ble_device: "BLEDevice | None", address: str) -> "BleakClient":
    """Connect and validate the controller GATT profile."""
    if ble_device is None:
        raise FumisAirUnavailableError("No connectable Bluetooth device is available")

    # The connector applies its own timeout and retries to each connection attempt.
    client = await establish_connection(
        BleakClientWithServiceCache, ble_device, address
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
        raise FumisAirServiceError(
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
        self._reconnect_backoff = 0.0
        self._reconnect_at = 0.0

    @property
    def reconnect_delay(self) -> float:
        """Return the seconds that background reads still wait to reconnect."""
        return max(0.0, self._reconnect_at - monotonic())

    def allow_reconnect(self) -> None:
        """Let the next background read reconnect without waiting."""
        self._reconnect_at = 0.0

    async def _async_get_client(self, *, defer_reconnect: bool) -> "BleakClient":
        """Return the client, reconnecting if lost, while in a transaction."""
        if self._client is None or not self._client.is_connected:
            # Polls start on whole seconds, so one due within a second may connect.
            if defer_reconnect and (delay := self.reconnect_delay) >= 1:
                raise FumisAirUnavailableError(
                    f"Waiting {math.ceil(delay)} s before reconnecting"
                )
            try:
                self._client = await self._connect()
            except CONTROLLER_ERRORS:
                # A failed attempt can hold the adapter for over a minute of retries.
                self._reconnect_backoff = min(
                    max(2 * self._reconnect_backoff, _RECONNECT_DELAY_SECONDS),
                    _MAX_RECONNECT_DELAY_SECONDS,
                )
                self._reconnect_at = monotonic() + self._reconnect_backoff
                raise
            self._reconnect_backoff = self._reconnect_at = 0.0
            if self._pair_on_connect:
                await async_pair(self._client)
        return self._client

    async def async_drop_client(self) -> None:
        """Forget and disconnect the client while in a transaction."""
        client, self._client = self._client, None
        if client is not None:
            await async_disconnect(client)

    @asynccontextmanager
    async def async_transaction(
        self, *, defer_reconnect: bool = False
    ) -> "AsyncIterator[BleakClient]":
        """Serialize a client operation and discard broken or cancelled links.

        With defer_reconnect, a transaction fails at once instead of connecting
        while the wait after a failed connection attempt is still running.
        """
        async with self._lock:
            if self._closed:
                raise FumisAirUnavailableError("The controller entry is unloaded")
            client = None
            try:
                client = await self._async_get_client(defer_reconnect=defer_reconnect)
                yield client
            except (asyncio.CancelledError, *CONTROLLER_ERRORS) as err:
                # Check the link first, because dropping the client disconnects it.
                link_lost = client is not None and not client.is_connected
                await self.async_drop_client()
                # Keep cancellation, GATT and pairing errors distinct from a lost link.
                if isinstance(
                    err, asyncio.CancelledError
                ) or not is_retryable_controller_error(err):
                    raise
                if client is None:
                    # The connector has already retried the connection.
                    raise FumisAirUnavailableError(error_detail(err)) from err
                if link_lost and isinstance(err, BleakError):
                    raise FumisAirConnectionError(error_detail(err)) from err
                raise

    async def async_shutdown(self) -> None:
        """Prevent new transactions and disconnect when the current one ends."""
        self._closed = True
        async with self._lock:
            await self.async_drop_client()

    async def async_read_registers(
        self, registers: Iterable[int], *, defer_reconnect: bool = False
    ) -> dict[int, int]:
        """Read registers, locking per frame and pairing once if the link requires it."""
        values = {}
        for batch in register_batches(registers):
            async with self.async_transaction(
                defer_reconnect=defer_reconnect
            ) as client:
                try:
                    batch_values = await read_register_batch(client, batch)
                except BleakError as err:
                    if self._pair_on_connect or not is_pairing_required(err):
                        raise
                    self._pair_on_connect = True
                    await async_pair(client)
                    batch_values = await read_register_batch(client, batch)
            values.update(batch_values)
        return values
