"""Bluetooth register transactions against a simulated controller."""

import asyncio
from collections.abc import Callable
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bleak.exc import (
    BleakCharacteristicNotFoundError,
    BleakError,
    BleakGATTProtocolError,
    BleakGATTProtocolErrorCode,
)
import bleak_retry_connector
from bleak_retry_connector import BleakClientWithServiceCache
import pytest

from custom_components.fumis_air import ble, protocol


class RegisterPeer(BleakClientWithServiceCache):
    """A simulated controller that reads and writes register frames."""

    def __init__(
        self,
        registers: dict[int, int] | None = None,
        *,
        reply: bytes | None = None,
        security_error: Exception | None = None,
    ) -> None:
        """Set up the registers and any simulated error."""
        super().__init__("AA:BB:CC:DD:EE:FF")
        self.registers = registers or {}
        self.reply = reply
        self.security_error = security_error
        self._connected = True
        self.cache_cleared = False
        self.traffic: list[tuple[object, ...]] = []

    @property
    def is_connected(self) -> bool:
        """Return whether the simulated link is connected."""
        return self._connected

    @is_connected.setter
    def is_connected(self, value: bool) -> None:
        self._connected = value

    async def clear_cache(self) -> bool:
        """Record that the service cache was cleared."""
        self.cache_cleared = True
        return True

    async def pair(self, *args: object, **kwargs: object) -> None:
        """Clear the simulated security error."""
        self.security_error = None

    async def disconnect(self) -> None:
        """Close the simulated connection."""
        self._connected = False

    async def write_gatt_char(
        self,
        char_specifier: object,
        data: bytes | bytearray | memoryview,
        response: bool | None = None,
    ) -> None:
        """Record the frame unless the client is disconnected or unpaired."""
        if not self._connected:
            raise ConnectionError("Controller disconnected")
        if self.security_error is not None:
            raise self.security_error
        assert response is True
        self.traffic.append(("write", char_specifier, bytes(data)))

    async def read_gatt_char(
        self, char_specifier: object, **kwargs: object
    ) -> bytearray:
        """Return the words selected by the last address frame."""
        if not self._connected:
            raise ConnectionError("Controller disconnected")
        if self.security_error is not None:
            raise self.security_error
        operation, address, frame = self.traffic[-1]
        self.traffic.append(("read", char_specifier))
        if (operation, address, char_specifier) != (
            "write",
            protocol.CHARACTERISTIC_ADDRESS_UUID,
            protocol.CHARACTERISTIC_DATA_UUID,
        ):
            raise AssertionError("Register reads must write FFF1 before reading FFF2")
        assert isinstance(frame, bytes)
        registers = struct.unpack(">5H", frame)
        if self.reply is not None:
            return bytearray(self.reply)
        return bytearray(
            struct.pack(">5H", *(self.registers[register] for register in registers))
        )


@pytest.fixture(autouse=True)
def no_settle_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The simulated peripheral needs no settling time after an address write."""
    monkeypatch.setattr(protocol, "REGISTER_SETTLE_SECONDS", 0)


@pytest.fixture
def make_connection() -> Callable[..., ble.RegisterConnection]:
    """Create connections that reconnect to each peer in turn."""

    def _make(*peers: object, settle_seconds: float = 0) -> ble.RegisterConnection:
        return ble.RegisterConnection(
            AsyncMock(side_effect=peers), settle_seconds=settle_seconds
        )

    return _make


@pytest.mark.asyncio
async def test_per_device_settle_delay_applies_to_reads_and_writes(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the configured per-device settle delay on reads, overrides, and writes."""
    sleep = AsyncMock()
    monkeypatch.setattr(protocol.asyncio, "sleep", sleep)
    peer = RegisterPeer({0x2901: 0})
    connection = make_connection(peer, settle_seconds=0.15)
    assert connection.settle_seconds == 0.15

    await connection.async_read_registers((0x2901,))
    await connection.async_read_registers((0x2901,), settle_seconds=0.3)
    frames = protocol.encode_write(0x1234, 5)
    await protocol.write_encoded_register(peer, *frames, settle_seconds=0.3)
    await protocol.write_encoded_register(peer, *frames)

    assert [call.args for call in sleep.await_args_list] == [
        (0.15,),
        (0.3,),
        (0.3,),
        (0,),
    ]
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_read_returns_requested_words_across_frames(
    make_connection: Callable[..., ble.RegisterConnection],
) -> None:
    """Split larger reads and ignore padding in the returned registers."""
    expected = {
        0x2801: 0xFFFE,
        0x2802: 0x00CD,
        0x2803: 0x019A,
        0x2804: 0x0234,
        0x2805: 0x0321,
        0x2901: 2,
    }
    peer = RegisterPeer(expected)
    connection = make_connection(peer)
    requested = (0x2901, *expected)
    assert await connection.async_read_registers(requested) == expected

    # Single-batch fast path and incremental multi-batch output buffer.
    assert await connection.async_read_registers((0x2901,)) == {0x2901: 2}
    out: dict[int, int] = {}
    assert await connection.async_read_registers(requested, out=out) is out
    assert out == expected

    # Guarded writes read both single- and multi-batch sets without taking the lock twice.
    async with asyncio.timeout(1), connection.async_transaction() as tx:
        assert tx.client is peer
        assert await tx.async_read((0x2901,)) == {0x2901: 2}
        assert await tx.async_read(requested) == expected

    await connection.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [8, 12])
async def test_read_rejects_wrong_length_replies(
    make_connection: Callable[..., ble.RegisterConnection], length: int
) -> None:
    """Reject both short and long replies."""
    connection = make_connection(RegisterPeer(reply=bytes(length)))
    with pytest.raises(protocol.FumisAirProtocolError):
        await connection.async_read_registers((0x2901,))
    await connection.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        BleakError(
            "Bluetooth GATT Error address=AA:BB:CC:DD:EE:FF handle=37 error=15 "
            "description=Insufficient encryption"
        ),
        BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_AUTHENTICATION),
    ],
)
async def test_secure_read_succeeds_after_pairing_and_reconnect(
    make_connection: Callable[..., ble.RegisterConnection], error: BleakError
) -> None:
    """Pair when requested and secure the replacement connection."""
    first = RegisterPeer({0x2901: 0}, security_error=error)
    second = RegisterPeer({0x2901: 2}, security_error=error)
    connection = make_connection(first, second)

    assert await connection.async_read_registers((0x2901,)) == {0x2901: 0}
    await first.disconnect()
    assert await connection.async_read_registers((0x2901,)) == {0x2901: 2}
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_failed_pairing_applies_reconnect_backoff(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Back off after pairing failures instead of reconnecting every second."""
    now = 100.0
    error = BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION)
    first = RegisterPeer({0x2901: 0}, security_error=error)
    second = RegisterPeer({0x2901: 1}, security_error=error)
    third = RegisterPeer({0x2901: 2}, security_error=error)
    connection = make_connection(first, second, third)

    monkeypatch.setattr(ble, "monotonic", lambda: now)
    monkeypatch.setattr(first, "pair", AsyncMock(side_effect=BleakError("No passkey")))
    monkeypatch.setattr(second, "pair", AsyncMock(side_effect=BleakError("No passkey")))

    with pytest.raises(ble.FumisAirPairingError) as raised:
        await connection.async_read_registers((0x2901,), defer_reconnect=True)
    assert not raised.value.deferred
    assert connection.reconnect_delay == 5.0
    assert not first.is_connected

    # Background reads wait out the backoff instead of hammering pair().
    with pytest.raises(ble.FumisAirPairingError) as deferred:
        await connection.async_read_registers((0x2901,), defer_reconnect=True)
    assert deferred.value.deferred
    assert not ble.is_retryable_controller_error(deferred.value)

    now += 5.0
    with pytest.raises(ble.FumisAirPairingError):
        await connection.async_read_registers((0x2901,), defer_reconnect=True)
    assert connection.reconnect_delay == 10.0
    assert not second.is_connected

    now += 10.0
    assert await connection.async_read_registers((0x2901,), defer_reconnect=True) == {
        0x2901: 2
    }
    assert connection.reconnect_delay == 0.0
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_silent_unencrypted_pair_still_backs_off(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Back off even if pair() returns without encrypting the link."""
    now = 100.0
    error = BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION)
    first = RegisterPeer({0x2901: 0}, security_error=error)
    second = RegisterPeer({0x2901: 1}, security_error=error)
    connection = make_connection(first, second)

    monkeypatch.setattr(ble, "monotonic", lambda: now)
    monkeypatch.setattr(first, "pair", AsyncMock())
    monkeypatch.setattr(second, "pair", AsyncMock())

    with pytest.raises(BleakGATTProtocolError):
        await connection.async_read_registers((0x2901,), defer_reconnect=True)
    assert connection.reconnect_delay == 5.0
    now += 5.0
    with pytest.raises(BleakGATTProtocolError):
        await connection.async_read_registers((0x2901,), defer_reconnect=True)
    assert connection.reconnect_delay == 10.0
    await connection.async_shutdown()


def test_esphome_stack_gatt_errors_are_retryable_unlike_att_errors() -> None:
    """Distinguish standard ATT status codes from transient ESP-IDF stack codes."""
    assert not ble.is_retryable_controller_error(
        BleakError("Bluetooth GATT Error handle=37 error=2")
    )
    assert ble.is_retryable_controller_error(
        BleakError(
            "Bluetooth GATT Error address=AA:BB:CC:DD:EE:FF "
            "handle=37 error=133 description=Error"
        )
    )
    assert ble.is_retryable_controller_error(
        BleakError("Bluetooth GATT Error without code")
    )


@pytest.mark.asyncio
async def test_failed_pair_does_not_latch_pair_on_connect(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only latch pair-on-connect after pair() succeeds so out-of-band pairing works."""
    now = 100.0
    error = BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION)
    first = RegisterPeer({0x2901: 0}, security_error=error)
    second = RegisterPeer({0x2901: 2})
    connection = make_connection(first, second)

    monkeypatch.setattr(ble, "monotonic", lambda: now)
    monkeypatch.setattr(first, "pair", AsyncMock(side_effect=NotImplementedError))
    second_pair = AsyncMock(side_effect=AssertionError("should not call pair()"))
    monkeypatch.setattr(second, "pair", second_pair)

    with pytest.raises(ble.FumisAirPairingError):
        await connection.async_read_registers((0x2901,), defer_reconnect=True)
    assert connection.reconnect_delay == 5.0

    now += 5.0
    assert await connection.async_read_registers((0x2901,), defer_reconnect=True) == {
        0x2901: 2
    }
    second_pair.assert_not_awaited()
    await connection.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peer_kwargs", "write_error", "expected_error"),
    [
        ({"reply": b""}, None, protocol.FumisAirProtocolError),
        (
            {},
            BleakCharacteristicNotFoundError("Missing FFF1"),
            BleakCharacteristicNotFoundError,
        ),
        (
            {},
            BleakGATTProtocolError(BleakGATTProtocolErrorCode.READ_NOT_PERMITTED),
            BleakGATTProtocolError,
        ),
    ],
)
async def test_non_retryable_gatt_errors_record_reconnect_backoff(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
    peer_kwargs: dict[str, object],
    write_error: Exception | None,
    expected_error: type[Exception],
) -> None:
    """Back off after deterministic GATT/protocol errors instead of storming BLE."""
    now = 100.0
    monkeypatch.setattr(ble, "monotonic", lambda: now)
    first = RegisterPeer(**peer_kwargs)  # type: ignore[arg-type]
    second = RegisterPeer(**peer_kwargs)  # type: ignore[arg-type]
    if write_error is not None:
        monkeypatch.setattr(
            first, "write_gatt_char", AsyncMock(side_effect=write_error)
        )
        monkeypatch.setattr(
            second, "write_gatt_char", AsyncMock(side_effect=write_error)
        )
    connection = make_connection(first, second)

    with pytest.raises(expected_error):
        await connection.async_read_registers((1,), defer_reconnect=True)
    assert connection.reconnect_delay == 5.0
    assert not first.is_connected

    with pytest.raises(ble.FumisAirUnavailableError):
        await connection.async_read_registers((1,), defer_reconnect=True)

    now += 5.0
    with pytest.raises(expected_error):
        await connection.async_read_registers((1,), defer_reconnect=True)
    assert connection.reconnect_delay == 10.0
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_missing_characteristic_clears_service_cache(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clear cached services and drop the link when a characteristic is missing."""
    peer = RegisterPeer()
    connection = make_connection(peer)
    monkeypatch.setattr(
        peer,
        "write_gatt_char",
        AsyncMock(side_effect=BleakCharacteristicNotFoundError("Missing FFF1")),
    )
    with pytest.raises(BleakCharacteristicNotFoundError):
        await connection.async_read_registers((1,))
    assert peer.cache_cleared
    assert not peer.is_connected
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_pair_on_connect_clears_latch_if_reconnect_pair_fails(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-heal when a previously paired link moves to an already-bonded adapter."""
    now = 100.0
    error = BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION)
    first = RegisterPeer({0x2901: 0}, security_error=error)
    second = RegisterPeer({0x2901: 1})
    third = RegisterPeer({0x2901: 2})
    connection = make_connection(first, second, third)
    monkeypatch.setattr(ble, "monotonic", lambda: now)
    monkeypatch.setattr(second, "pair", AsyncMock(side_effect=NotImplementedError))
    third_pair = AsyncMock(side_effect=AssertionError("should not call pair()"))
    monkeypatch.setattr(third, "pair", third_pair)

    assert await connection.async_read_registers((0x2901,)) == {0x2901: 0}
    await first.disconnect()

    with pytest.raises(ble.FumisAirPairingError):
        await connection.async_read_registers((0x2901,), defer_reconnect=True)
    assert connection.reconnect_delay == 5.0

    now += 5.0
    assert await connection.async_read_registers((0x2901,), defer_reconnect=True) == {
        0x2901: 2
    }
    third_pair.assert_not_awaited()
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_transaction_read_skips_pairing_by_default(
    make_connection: Callable[..., ble.RegisterConnection],
) -> None:
    """Do not implicitly pair inside an existing transaction unless requested."""
    error = BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION)
    peer = RegisterPeer(security_error=error)
    connection = make_connection(peer)
    with pytest.raises(BleakGATTProtocolError):
        async with connection.async_transaction() as tx:
            await tx.async_read((1,))
    assert peer.security_error is error
    assert not peer.is_connected
    await connection.async_shutdown()


def test_packed_read_batches_canonicalizes_cache_key() -> None:
    """Different register iteration orders share one cached batch entry."""
    protocol._packed_read_batches.cache_clear()  # noqa: SLF001
    first = protocol.packed_read_batches({10497, 10243})
    second = protocol.packed_read_batches((10243, 10497, 10243))
    assert first is second
    assert protocol._packed_read_batches.cache_info().currsize == 1  # noqa: SLF001


@pytest.mark.asyncio
async def test_cancelled_read_discards_connection(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Release a cancelled transaction and connect again for the next read."""
    first = RegisterPeer()
    connection = make_connection(first, RegisterPeer({1: 2}))
    monkeypatch.setattr(
        first, "read_gatt_char", AsyncMock(side_effect=asyncio.CancelledError)
    )
    with pytest.raises(asyncio.CancelledError):
        await connection.async_read_registers((1,))
    assert not first.is_connected
    assert await connection.async_read_registers((1,)) == {1: 2}
    await connection.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("still_connected", [True, False])
async def test_only_a_closed_link_is_reported_as_lost(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
    *,
    still_connected: bool,
) -> None:
    """Keep a read error on a live link distinct from one that closed the link."""
    peer = RegisterPeer()
    error = BleakError("Read failed")

    async def fail(_: object) -> bytes:
        peer.is_connected = still_connected
        raise error

    connection = make_connection(peer)
    monkeypatch.setattr(peer, "read_gatt_char", fail)
    with pytest.raises((BleakError, ble.FumisAirConnectionError)) as raised:
        await connection.async_read_registers((1,))
    if still_connected:
        assert raised.value is error
    else:
        assert isinstance(raised.value, ble.FumisAirConnectionError)
        assert raised.value.__cause__ is error
    assert ble.is_retryable_controller_error(raised.value)
    assert not peer.is_connected
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_disconnect_handles_already_lost_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Always call disconnect() so habluetooth/BlueZ tear down tracking and D-Bus."""
    peer = RegisterPeer()
    disconnect = AsyncMock(side_effect=BleakError)
    monkeypatch.setattr(peer, "disconnect", disconnect)
    await ble.async_disconnect(peer)
    peer.is_connected = False
    await ble.async_disconnect(peer)
    assert disconnect.await_count == 2

    async def stall() -> None:
        await asyncio.Future()

    peer.is_connected = True
    monkeypatch.setattr(ble, "_DISCONNECT_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(peer, "disconnect", stall)
    async with asyncio.timeout(1):
        await ble.async_disconnect(peer)


@pytest.mark.asyncio
async def test_passive_disconnect_tears_down_old_client_before_reconnect(
    make_connection: Callable[..., ble.RegisterConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disconnect a passively dropped client before reconnecting to avoid leaks."""
    first = RegisterPeer({1: 10})
    second = RegisterPeer({1: 20})
    first_disconnect = AsyncMock(wraps=first.disconnect)
    monkeypatch.setattr(first, "disconnect", first_disconnect)
    connection = make_connection(first, second)

    assert await connection.async_read_registers((1,)) == {1: 10}
    first.is_connected = False
    assert await connection.async_read_registers((1,)) == {1: 20}
    first_disconnect.assert_awaited_once()
    await connection.async_shutdown()


@pytest.mark.asyncio
async def test_shutdown_cancels_in_flight_connect() -> None:
    """Cancel a stuck reconnect on shutdown instead of blocking on the lock."""
    connecting = asyncio.Event()
    cancelled = False

    async def stuck_connect() -> BleakClientWithServiceCache:
        nonlocal cancelled
        connecting.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled = True
            raise
        raise AssertionError("unreachable")

    connection = ble.RegisterConnection(stuck_connect)
    read_task = asyncio.create_task(connection.async_read_registers((1,)))
    async with asyncio.timeout(2):
        await connecting.wait()
        await connection.async_shutdown()
        with pytest.raises(asyncio.CancelledError):
            await read_task
    assert cancelled


@pytest.mark.asyncio
async def test_connect_uses_runtime_client_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve BleakClientWithServiceCache dynamically and cache GATT characteristics."""
    address_char = object()
    data_char = object()
    chars = {
        protocol.CHARACTERISTIC_ADDRESS_UUID: address_char,
        protocol.CHARACTERISTIC_DATA_UUID: data_char,
    }

    class WrappedClient:
        is_connected = True
        services = SimpleNamespace(
            get_service=lambda _: SimpleNamespace(get_characteristic=chars.get)
        )
        write_gatt_char = AsyncMock()
        read_gatt_char = AsyncMock(return_value=b"\x00\x05" * 5)
        disconnect = AsyncMock()

    wrapped = WrappedClient()
    device = SimpleNamespace(name="Senso")
    establish = AsyncMock(return_value=wrapped)
    monkeypatch.setattr(
        bleak_retry_connector, "BleakClientWithServiceCache", WrappedClient
    )
    monkeypatch.setattr(bleak_retry_connector, "establish_connection", establish)

    link = await ble.async_connect(device, "AA:BB:CC:DD:EE:FF")  # type: ignore[arg-type]
    assert link == ble.RegisterLink(wrapped, address_char, data_char)  # type: ignore[arg-type]
    establish.assert_awaited_once_with(
        WrappedClient,
        device,
        "Senso",
        services=[protocol.SERVICE_UUID],
    )

    # Cached characteristic objects are passed directly to Bleak on subsequent reads.
    conn = ble.RegisterConnection(AsyncMock(return_value=link), settle_seconds=0)
    assert await conn.async_read_registers((10497,)) == {10497: 5}
    wrapped.write_gatt_char.assert_awaited_once_with(
        address_char, b"\x29\x01" * 5, response=True
    )
    wrapped.read_gatt_char.assert_awaited_once_with(data_char)
    await conn.async_shutdown()

    # Unnamed devices fall back to the Bluetooth address as the connection name.
    establish.reset_mock()
    unnamed = SimpleNamespace(name=None)
    await ble.async_connect(unnamed, "AA:BB:CC:DD:EE:FF")  # type: ignore[arg-type]
    establish.assert_awaited_once_with(
        WrappedClient,
        unnamed,
        "AA:BB:CC:DD:EE:FF",
        services=[protocol.SERVICE_UUID],
    )

    # A BleakError accessing client.services must also clear cache and disconnect.
    class BrokenServicesClient:
        is_connected = True
        clear_cache = AsyncMock()
        disconnect = AsyncMock()

        @property
        def services(self) -> object:
            raise BleakError("Service Discovery has not been performed yet")

    broken = BrokenServicesClient()
    establish.return_value = broken
    with pytest.raises(BleakError, match="Service Discovery"):
        await ble.async_connect(device, "AA:BB:CC:DD:EE:FF")  # type: ignore[arg-type]
    broken.clear_cache.assert_awaited_once()
    broken.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_connect_and_unload_are_not_retried(
    make_connection: Callable[..., ble.RegisterConnection],
) -> None:
    """The connector already retried, and an unloaded entry cannot connect."""
    connection = make_connection(BleakError("Could not connect"))
    with pytest.raises(ble.FumisAirUnavailableError) as raised:
        await connection.async_read_registers((1,))
    assert not ble.is_retryable_controller_error(raised.value)

    await connection.async_shutdown()
    with pytest.raises(ble.FumisAirUnavailableError, match="unloaded") as raised:
        await connection.async_read_registers((1,))
    assert not ble.is_retryable_controller_error(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "signed", "word"),
    [
        (0xFFFF, False, b"\xff\xff"),
        (0x7FFF, True, b"\x7f\xff"),
        (-0x8000, True, b"\x80\x00"),
    ],
)
async def test_write_sends_address_then_signed_or_unsigned_word(
    value: int, *, signed: bool, word: bytes
) -> None:
    """Write an address frame followed by the encoded value frame."""
    peer = RegisterPeer()
    frames = protocol.encode_write(0x1234, value, signed=signed)
    await protocol.write_encoded_register(peer, *frames)

    assert peer.traffic == [
        ("write", protocol.CHARACTERISTIC_ADDRESS_UUID, b"\x12\x34" * 5),
        ("write", protocol.CHARACTERISTIC_DATA_UUID, word * 5),
    ]


@pytest.mark.parametrize(
    ("register", "value", "signed"),
    [
        (0x1234, 0x12345678, False),
        (0x1234, -1, False),
        (0x1234, 0x8000, True),
        (0x1234, -0x8001, True),
        (0x10000, 1, False),
        (0x1234, True, False),
    ],
)
def test_out_of_range_write_sends_nothing(
    register: int, value: int, *, signed: bool
) -> None:
    """Reject invalid writes before encoding any frames."""
    with pytest.raises(protocol.FumisAirWriteError):
        protocol.encode_write(register, value, signed=signed)


@pytest.mark.parametrize(("flag", "channel"), [(0x8000, "a"), (0x4000, "b")])
def test_prerelease_firmware_versions(flag: int, channel: str) -> None:
    """Report the correct build number and release channel."""
    assert (
        protocol.decode_firmware_version(flag | 0x0701, 0x0103) == f"1.2.3-{channel}.7"
    )
    assert protocol.decode_firmware_version(0, 0) is None
    assert protocol.decode_firmware_version(0xFFFF, 0xFFFF) is None
