"""Bluetooth register transactions against a simulated controller."""

import asyncio
from enum import IntEnum
from importlib import import_module
from pathlib import Path
import struct
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


class BleakError(Exception):
    """Simulate a generic Bluetooth backend error."""


class BleakCharacteristicNotFoundError(BleakError):
    """A missing characteristic is a protocol problem, not a lost link."""


class BleakGATTProtocolErrorCode(IntEnum):
    """ATT errors that require a secured Bluetooth link."""

    INSUFFICIENT_AUTHENTICATION = 5
    INSUFFICIENT_ENCRYPTION = 15


class BleakGATTProtocolError(BleakError):
    """Simulate a response that includes the ATT status code."""

    def __init__(self, code):
        """Keep the status code for pairing detection."""
        self.code = code


# Import the Bluetooth layer without loading the integration entry point.
package = ModuleType("fumis_air_wire_tests")
package.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "fumis_air")
]
with patch.dict(
    sys.modules,
    {
        package.__name__: package,
        "bleak.exc": SimpleNamespace(
            BleakCharacteristicNotFoundError=BleakCharacteristicNotFoundError,
            BleakError=BleakError,
            BleakGATTProtocolError=BleakGATTProtocolError,
            BleakGATTProtocolErrorCode=BleakGATTProtocolErrorCode,
        ),
        "bleak_retry_connector": SimpleNamespace(
            BleakClientWithServiceCache=object,
            establish_connection=None,
        ),
    },
):
    ble = import_module(f"{package.__name__}.ble")
    protocol = import_module(f"{package.__name__}.protocol")


class RegisterPeer:
    """A simulated controller that reads and writes register frames."""

    def __init__(self, registers=None, *, reply=None, security_error=None):
        """Set up the registers and any simulated error."""
        self.registers = registers or {}
        self.reply = reply
        self.security_error = security_error
        self.is_connected = True
        self.traffic = []

    async def pair(self):
        """Clear the simulated security error."""
        self.security_error = None

    async def disconnect(self):
        """Close the simulated connection."""
        self.is_connected = False

    async def write_gatt_char(self, characteristic, frame, *, response):
        """Record the frame unless the client is disconnected or unpaired."""
        if not self.is_connected:
            raise ConnectionError("Controller disconnected")
        if self.security_error is not None:
            raise self.security_error
        self.traffic.append(("write", characteristic, bytes(frame)))

    async def read_gatt_char(self, characteristic):
        """Return the words selected by the last address frame."""
        operation, address, frame = self.traffic[-1]
        self.traffic.append(("read", characteristic))
        if (operation, address, characteristic) != (
            "write",
            protocol.CHARACTERISTIC_ADDRESS_UUID,
            protocol.CHARACTERISTIC_DATA_UUID,
        ):
            raise AssertionError("Register reads must write FFF1 before reading FFF2")
        registers = struct.unpack(">5H", frame)
        if self.reply is not None:
            return self.reply
        return struct.pack(">5H", *(self.registers[register] for register in registers))


class BluetoothRegisterTests(unittest.IsolatedAsyncioTestCase):
    """Validate Bluetooth transactions without loading Home Assistant."""

    def setUp(self):
        """The simulated peripheral needs no settling time after an address write."""
        self.enterContext(patch.object(protocol, "REGISTER_SETTLE_SECONDS", 0))

    def connection(self, *peers):
        """Create a connection that reconnects to each peer in turn."""
        connection = ble.RegisterConnection(AsyncMock(side_effect=peers))
        self.addAsyncCleanup(connection.async_shutdown)
        return connection

    async def test_read_returns_requested_words_across_frames(self):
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
        connection = self.connection(peer)
        requested = (0x2901, *expected)
        self.assertEqual(await connection.async_read_registers(requested), expected)

        # Guarded writes must be able to read the same words without taking the lock twice.
        async with asyncio.timeout(1), connection.async_transaction() as client:
            self.assertIs(client, peer)
            self.assertEqual(await protocol.read_registers(client, requested), expected)

    async def test_read_rejects_wrong_length_replies(self):
        """Reject both short and long replies."""
        for length in (8, 12):
            with self.subTest(length=length):
                connection = self.connection(RegisterPeer(reply=bytes(length)))
                with self.assertRaises(protocol.FumisAirProtocolError):
                    await connection.async_read_registers((0x2901,))

    async def test_secure_read_succeeds_after_pairing_and_reconnect(self):
        """Pair when requested and secure the replacement connection."""
        for error in (
            BleakError(
                "Bluetooth GATT Error address=AA:BB:CC:DD:EE:FF handle=37 error=15 "
                "description=Insufficient encryption"
            ),
            BleakGATTProtocolError(
                BleakGATTProtocolErrorCode.INSUFFICIENT_AUTHENTICATION
            ),
        ):
            with self.subTest(error=error):
                first = RegisterPeer({0x2901: 0}, security_error=error)
                second = RegisterPeer({0x2901: 2}, security_error=error)
                connection = self.connection(first, second)

                self.assertEqual(
                    await connection.async_read_registers((0x2901,)), {0x2901: 0}
                )
                await first.disconnect()
                self.assertEqual(
                    await connection.async_read_registers((0x2901,)), {0x2901: 2}
                )

    async def test_existing_transaction_does_not_retry_pairing(self):
        """Do not silently retry a read inside a guarded write transaction."""
        error = BleakGATTProtocolError(
            BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION
        )
        peer = RegisterPeer(security_error=error)
        connection = self.connection(peer)
        with self.assertRaises(BleakGATTProtocolError):
            async with connection.async_transaction() as client:
                await protocol.read_registers(client, (1,))
        self.assertIs(peer.security_error, error)
        self.assertFalse(peer.is_connected)

    async def test_cancelled_read_discards_connection(self):
        """Release a cancelled transaction and connect again for the next read."""
        first = RegisterPeer()
        connection = self.connection(first, RegisterPeer({1: 2}))
        with (
            patch.object(first, "read_gatt_char", side_effect=asyncio.CancelledError),
            self.assertRaises(asyncio.CancelledError),
        ):
            await connection.async_read_registers((1,))
        self.assertFalse(first.is_connected)
        self.assertEqual(await connection.async_read_registers((1,)), {1: 2})

    async def test_only_a_closed_link_is_reported_as_lost(self):
        """Keep a read error on a live link distinct from one that closed the link."""
        for still_connected in (True, False):
            with self.subTest(still_connected=still_connected):
                peer = RegisterPeer()
                error = BleakError("Read failed")

                async def fail(_, peer=peer, error=error, connected=still_connected):
                    peer.is_connected = connected
                    raise error

                connection = self.connection(peer)
                with (
                    patch.object(peer, "read_gatt_char", side_effect=fail),
                    self.assertRaises(
                        (BleakError, ble.FumisAirConnectionError)
                    ) as raised,
                ):
                    await connection.async_read_registers((1,))
                if still_connected:
                    self.assertIs(raised.exception, error)
                else:
                    self.assertIsInstance(raised.exception, ble.FumisAirConnectionError)
                    self.assertIs(raised.exception.__cause__, error)
                self.assertTrue(ble.is_retryable_controller_error(raised.exception))
                self.assertFalse(peer.is_connected)

    async def test_disconnect_handles_already_lost_link(self):
        """Tolerate a backend disconnect error and skip an offline client."""
        peer = RegisterPeer()
        with patch.object(peer, "disconnect", side_effect=BleakError) as disconnect:
            await ble.async_disconnect(peer)
            peer.is_connected = False
            await ble.async_disconnect(peer)
            disconnect.assert_awaited_once()

    async def test_connect_requires_device(self):
        """Report unavailable Bluetooth discovery rather than opening a link."""
        with self.assertRaisesRegex(
            ble.FumisAirUnavailableError, "No connectable Bluetooth device"
        ) as raised:
            await ble.async_connect(None, "AA:BB:CC:DD:EE:FF")
        self.assertFalse(ble.is_retryable_controller_error(raised.exception))

    async def test_failed_connect_and_unload_are_not_retried(self):
        """The connector already retried, and an unloaded entry cannot connect."""
        connection = self.connection(BleakError("Could not connect"))
        with self.assertRaises(ble.FumisAirUnavailableError) as raised:
            await connection.async_read_registers((1,))
        self.assertFalse(ble.is_retryable_controller_error(raised.exception))

        await connection.async_shutdown()
        with self.assertRaisesRegex(ble.FumisAirUnavailableError, "unloaded") as raised:
            await connection.async_read_registers((1,))
        self.assertFalse(ble.is_retryable_controller_error(raised.exception))

    async def test_write_sends_address_then_signed_or_unsigned_word(self):
        """Write an address frame followed by the encoded value frame."""
        for value, signed, word in (
            (0xFFFF, False, b"\xff\xff"),
            (0x7FFF, True, b"\x7f\xff"),
            (-0x8000, True, b"\x80\x00"),
        ):
            with self.subTest(value=value):
                peer = RegisterPeer()
                frames = protocol.encode_write(0x1234, value, signed=signed)
                await protocol.write_encoded_register(peer, *frames)

                self.assertEqual(
                    peer.traffic,
                    [
                        (
                            "write",
                            protocol.CHARACTERISTIC_ADDRESS_UUID,
                            b"\x12\x34" * 5,
                        ),
                        ("write", protocol.CHARACTERISTIC_DATA_UUID, word * 5),
                    ],
                )

    async def test_out_of_range_write_sends_nothing(self):
        """Reject invalid writes before sending any bytes."""
        for register, value, signed in (
            (0x1234, 0x12345678, False),
            (0x1234, -1, False),
            (0x1234, 0x8000, True),
            (0x1234, -0x8001, True),
            (0x10000, 1, False),
            (0x1234, True, False),
        ):
            with self.subTest(register=register, value=value):
                peer = RegisterPeer()
                with self.assertRaises(protocol.FumisAirWriteError):
                    frames = protocol.encode_write(register, value, signed=signed)
                    await protocol.write_encoded_register(peer, *frames)
                self.assertEqual(peer.traffic, [])


class FirmwareVersionTests(unittest.TestCase):
    """Validate the controller firmware's prerelease codes."""

    def test_prerelease_versions(self):
        """Report the correct build number and release channel."""
        for flag, channel in ((0x8000, "a"), (0x4000, "b")):
            with self.subTest(channel=channel):
                self.assertEqual(
                    protocol.decode_firmware_version(flag | 0x0701, 0x0103),
                    f"1.2.3-{channel}.7",
                )
