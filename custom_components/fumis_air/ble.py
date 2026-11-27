"""Bluetooth connection helpers for supported fireplace controllers."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import logging
import math
from time import monotonic
from typing import TYPE_CHECKING, NoReturn

from bleak.exc import (
    BleakCharacteristicNotFoundError,
    BleakError,
    BleakGATTProtocolError,
    BleakGATTProtocolErrorCode,
)
import bleak_retry_connector

from .protocol import (
    CHARACTERISTIC_ADDRESS_UUID,
    CHARACTERISTIC_DATA_UUID,
    SERVICE_UUID,
    CharacteristicSpecifier,
    FumisAirProtocolError,
    PackedReadBatch,
    packed_read_batches,
    read_encoded_batch,
    read_registers,
    write_encoded_register,
)

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.backends.device import BLEDevice
    from bleak_retry_connector import BleakClientWithServiceCache

_LOGGER = logging.getLogger(__name__)
CONTROLLER_ERRORS = (BleakError, OSError, FumisAirProtocolError)
_GATT_ERROR_PREFIX = "Bluetooth GATT Error "
_PAIRING_ERRORS = (
    BleakGATTProtocolErrorCode.INSUFFICIENT_AUTHENTICATION,
    BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION,
)
_PAIRING_TIMEOUT_SECONDS = 30
_DISCONNECT_TIMEOUT_SECONDS = 5
_RECONNECT_DELAY_SECONDS = 5
_MAX_RECONNECT_DELAY_SECONDS = 60


class FumisAirConnectionError(ConnectionError):
    """The Bluetooth link to the controller is unavailable or was lost."""


class FumisAirUnavailableError(FumisAirConnectionError):
    """No link can be opened now, so an immediate retry would not help."""


class FumisAirPairingError(BleakError):
    """The Bluetooth connection could not be secured."""

    def __init__(self, *args: object, deferred: bool = False) -> None:
        """Record whether this wait deferred a reconnect after a pairing failure."""
        super().__init__(*args)
        self.deferred = deferred


class FumisAirServiceError(FumisAirProtocolError):
    """The connected device does not offer the controller register service."""


def error_detail(err: BaseException) -> str:
    """Describe an error, naming its type when it has no message."""
    return str(err) or type(err).__name__


def _gatt_error_code(err: Exception) -> int | None:
    """Return the numeric GATT status code from Bleak or ESPHome proxy errors."""
    if isinstance(err, BleakGATTProtocolError):
        return err.code
    if not isinstance(err, BleakError):
        return None
    header, _, _ = str(err).partition(" description=")
    if not header.startswith(_GATT_ERROR_PREFIX):
        return None
    _, separator, raw_code = header.rpartition(" error=")
    if not separator or not raw_code.isdigit():
        return None
    return int(raw_code)


def is_pairing_required(err: Exception) -> bool:
    """Recognize pairing-related ATT statuses, including ESPHome's plain errors."""
    return (
        isinstance(err, FumisAirPairingError)
        or _gatt_error_code(err) in _PAIRING_ERRORS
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
    code = _gatt_error_code(err)
    return code is None or code not in BleakGATTProtocolErrorCode


async def async_pair(client: BleakClient) -> None:
    """Ask the Bluetooth backend to secure the current connection."""
    try:
        async with asyncio.timeout(_PAIRING_TIMEOUT_SECONDS):
            await client.pair()
    except (BleakError, OSError, NotImplementedError) as err:
        raise FumisAirPairingError(error_detail(err)) from err


async def _async_clear_cache(client: BleakClientWithServiceCache) -> None:
    """Clear Bleak's cached GATT services after a service or characteristic mismatch."""
    with suppress(BleakError, OSError, NotImplementedError):
        async with asyncio.timeout(_DISCONNECT_TIMEOUT_SECONDS):
            await client.clear_cache()


@dataclass(frozen=True, slots=True)
class RegisterLink:
    """A connected BLE client paired with its resolved register characteristics."""

    client: BleakClientWithServiceCache
    address_char: CharacteristicSpecifier = CHARACTERISTIC_ADDRESS_UUID
    data_char: CharacteristicSpecifier = CHARACTERISTIC_DATA_UUID


async def async_connect(ble_device: BLEDevice, address: str) -> RegisterLink:
    """Connect, validate the controller GATT profile, and cache its characteristics."""
    # Look up the client class dynamically so habluetooth's runtime wrapper applies.
    client = await bleak_retry_connector.establish_connection(
        bleak_retry_connector.BleakClientWithServiceCache,
        ble_device,
        ble_device.name or address,
        services=[SERVICE_UUID],
    )
    try:
        address_char, data_char = _require_register_service(client)
    except BaseException:
        await _async_clear_cache(client)
        await async_disconnect(client)
        raise
    return RegisterLink(client, address_char, data_char)


def _require_register_service(
    client: BleakClient,
) -> tuple[BleakGATTCharacteristic, BleakGATTCharacteristic]:
    service = client.services.get_service(SERVICE_UUID)
    if (
        service is None
        or (address_char := service.get_characteristic(CHARACTERISTIC_ADDRESS_UUID))
        is None
        or (data_char := service.get_characteristic(CHARACTERISTIC_DATA_UUID)) is None
    ):
        raise FumisAirServiceError(
            "Missing controller register service or characteristics"
        )
    return address_char, data_char


async def async_disconnect(client: BleakClient) -> None:
    """Disconnect cleanly and release adapter tracking and backend resources."""
    try:
        async with asyncio.timeout(_DISCONNECT_TIMEOUT_SECONDS):
            await client.disconnect()
    except BleakError, OSError:
        _LOGGER.debug("Error disconnecting from controller", exc_info=True)


class RegisterTransaction:
    """Run register operations on a client held by an open transaction."""

    __slots__ = ("_connection", "_link", "client")

    def __init__(self, connection: RegisterConnection, link: RegisterLink) -> None:
        """Bind a connected link to its owning connection."""
        self._connection = connection
        self._link = link
        self.client = link.client

    async def _async_call[T](
        self, operation: Callable[[], Awaitable[T]], *, pair_if_needed: bool
    ) -> T:
        if not pair_if_needed:
            return await operation()
        return await self._connection.async_call_with_pairing(self.client, operation)

    async def async_read(
        self,
        registers: Iterable[int],
        *,
        pair_if_needed: bool = False,
    ) -> dict[int, int]:
        """Read registers using the transaction's connection and settle delay."""
        settle = self._connection.settle_seconds
        link = self._link
        return await self._async_call(
            lambda: read_registers(
                link.client,
                registers,
                settle_seconds=settle,
                address_char=link.address_char,
                data_char=link.data_char,
            ),
            pair_if_needed=pair_if_needed,
        )

    async def async_write(
        self,
        frames: tuple[bytes, bytes],
        *,
        pair_if_needed: bool = False,
    ) -> None:
        """Write one register frame using the transaction's settle delay."""
        settle = self._connection.settle_seconds
        link = self._link
        await self._async_call(
            lambda: write_encoded_register(
                link.client,
                *frames,
                settle_seconds=settle,
                address_char=link.address_char,
                data_char=link.data_char,
            ),
            pair_if_needed=pair_if_needed,
        )


class RegisterConnection:
    """Retain one BLE client and serialize register transactions."""

    def __init__(
        self,
        connect: Callable[[], Awaitable[RegisterLink | BleakClientWithServiceCache]],
        *,
        settle_seconds: float | None = None,
    ) -> None:
        """Initialize a connection with no active client."""
        self._connect = connect
        self._settle_seconds = settle_seconds
        self._link: RegisterLink | None = None
        self._lock = asyncio.Lock()
        self._active_task: asyncio.Task[object] | None = None
        self._pair_on_connect = False
        self._closed = False
        self._reconnect_backoff = 0.0
        self._reconnect_at = 0.0
        self._pairing_backoff = False

    @property
    def settle_seconds(self) -> float | None:
        """Return the configured address-to-data settle delay for this device."""
        return self._settle_seconds

    @property
    def reconnect_delay(self) -> float:
        """Return the seconds that background reads still wait to reconnect."""
        return max(0.0, self._reconnect_at - monotonic())

    def allow_reconnect(self) -> None:
        """Let the next background read reconnect without waiting."""
        self._reconnect_at = 0.0

    def record_backoff(self, *, pairing: bool = False) -> None:
        """Increase the wait before the next background reconnect attempt."""
        # A failed attempt can hold the adapter for over a minute of retries.
        self._pairing_backoff = pairing
        self._reconnect_backoff = min(
            max(2 * self._reconnect_backoff, _RECONNECT_DELAY_SECONDS),
            _MAX_RECONNECT_DELAY_SECONDS,
        )
        self._reconnect_at = monotonic() + self._reconnect_backoff

    async def _async_get_link(self, *, defer_reconnect: bool) -> RegisterLink:
        """Return the link, reconnecting if lost, while holding self._lock."""
        if self._closed:
            raise FumisAirUnavailableError("The controller entry is unloaded")
        if self._link is not None and not self._link.client.is_connected:
            await self.async_drop_client()
        if self._link is None:
            # Polls start on whole seconds, so one due within a second may connect.
            if defer_reconnect and (delay := self.reconnect_delay) >= 1:
                message = f"Waiting {math.ceil(delay)} s before reconnecting"
                if self._pairing_backoff:
                    raise FumisAirPairingError(message, deferred=True)
                raise FumisAirUnavailableError(message)
            try:
                connected = await self._connect()
                self._link = (
                    connected
                    if isinstance(connected, RegisterLink)
                    else RegisterLink(connected)
                )
                if self._pair_on_connect:
                    try:
                        await async_pair(self._link.client)
                    except FumisAirPairingError:
                        # Clear the latch so a bonded or different adapter can recover.
                        self._pair_on_connect = False
                        raise
            except CONTROLLER_ERRORS as err:
                self.record_backoff(pairing=is_pairing_required(err))
                raise
        return self._link

    async def async_drop_client(self) -> None:
        """Forget and disconnect the client while in a transaction."""
        link, self._link = self._link, None
        if link is not None:
            await async_disconnect(link.client)

    async def _async_handle_error(
        self, link: RegisterLink | None, err: BaseException
    ) -> NoReturn:
        """Tear down a broken or cancelled link and classify the failure."""
        self._active_task = None
        client = link.client if link is not None else None
        # Check the link first, because dropping the client disconnects it.
        link_lost = client is not None and not client.is_connected
        if client is not None and isinstance(err, BleakCharacteristicNotFoundError):
            await _async_clear_cache(client)
        await self.async_drop_client()
        if isinstance(err, asyncio.CancelledError):
            raise err
        assert isinstance(err, Exception)
        # Keep GATT and pairing errors distinct from a lost link, and back off
        # instead of reconnecting every second on deterministic errors.
        if not is_retryable_controller_error(err):
            if client is not None:
                self.record_backoff(pairing=is_pairing_required(err))
            raise err
        if client is None:
            # The connector has already retried the connection.
            raise FumisAirUnavailableError(error_detail(err)) from err
        if link_lost and isinstance(err, BleakError):
            raise FumisAirConnectionError(error_detail(err)) from err
        raise err

    @asynccontextmanager
    async def async_transaction(
        self, *, defer_reconnect: bool = False
    ) -> AsyncIterator[RegisterTransaction]:
        """Serialize a client operation and discard broken or cancelled links.

        With defer_reconnect, a transaction fails at once instead of connecting
        while the wait after a failed connection attempt is still running.
        """
        async with self._lock:
            link: RegisterLink | None = None
            self._active_task = asyncio.current_task()
            try:
                link = await self._async_get_link(defer_reconnect=defer_reconnect)
                yield RegisterTransaction(self, link)
            except (asyncio.CancelledError, *CONTROLLER_ERRORS) as err:
                await self._async_handle_error(link, err)
            else:
                self._reconnect_backoff = self._reconnect_at = 0.0
                self._pairing_backoff = False
            finally:
                self._active_task = None

    async def async_shutdown(self) -> None:
        """Prevent new transactions, cancel any active one, and disconnect."""
        self._closed = True
        if (task := self._active_task) is not None:
            task.cancel()
        async with self._lock:
            await self.async_drop_client()

    async def async_pair_on_error(
        self, client: BleakClientWithServiceCache, err: BleakError
    ) -> bool:
        """Pair once on a pairing-required error; latch only after pairing succeeds."""
        if self._pair_on_connect or not is_pairing_required(err):
            return False
        await async_pair(client)
        self._pair_on_connect = True
        return True

    async def async_call_with_pairing[T](
        self,
        client: BleakClientWithServiceCache,
        operation: Callable[[], Awaitable[T]],
    ) -> T:
        """Run a BLE operation, pairing once and retrying if encryption is required."""
        try:
            return await operation()
        except BleakError as err:
            if not await self.async_pair_on_error(client, err):
                raise
            return await operation()

    async def _async_read_batch(
        self,
        batch: tuple[int, ...],
        frame: bytes,
        *,
        defer_reconnect: bool,
        settle_seconds: float | None,
        out: dict[int, int] | None = None,
    ) -> dict[int, int]:
        """Read one five-word frame under the lock, pairing once if required."""
        async with self._lock:
            link: RegisterLink | None = None
            self._active_task = asyncio.current_task()
            try:
                link = await self._async_get_link(defer_reconnect=defer_reconnect)
                result = await self.async_call_with_pairing(
                    link.client,
                    lambda: read_encoded_batch(
                        link.client,
                        batch,
                        frame,
                        settle_seconds=settle_seconds,
                        out=out,
                        address_char=link.address_char,
                        data_char=link.data_char,
                    ),
                )
            except (asyncio.CancelledError, *CONTROLLER_ERRORS) as err:
                await self._async_handle_error(link, err)
            else:
                self._reconnect_backoff = self._reconnect_at = 0.0
                self._pairing_backoff = False
                return result
            finally:
                self._active_task = None

    async def async_read_batches(
        self,
        batches: Sequence[PackedReadBatch],
        *,
        defer_reconnect: bool = False,
        out: dict[int, int] | None = None,
        settle_seconds: float | None = None,
    ) -> dict[int, int]:
        """Read pre-packed frames, locking per frame and pairing once if required."""
        settle = self._settle_seconds if settle_seconds is None else settle_seconds
        if out is None and len(batches) == 1:
            batch, frame = batches[0]
            return await self._async_read_batch(
                batch, frame, defer_reconnect=defer_reconnect, settle_seconds=settle
            )
        values = {} if out is None else out
        for batch, frame in batches:
            await self._async_read_batch(
                batch,
                frame,
                defer_reconnect=defer_reconnect,
                settle_seconds=settle,
                out=values,
            )
        return values

    async def async_read_registers(
        self,
        registers: Iterable[int],
        *,
        defer_reconnect: bool = False,
        out: dict[int, int] | None = None,
        settle_seconds: float | None = None,
    ) -> dict[int, int]:
        """Read registers, locking per frame and pairing once if the link requires it."""
        return await self.async_read_batches(
            packed_read_batches(registers),
            defer_reconnect=defer_reconnect,
            out=out,
            settle_seconds=settle_seconds,
        )
