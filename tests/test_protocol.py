"""Bluetooth register transactions against a simulated controller."""

import struct
import sys
import unittest
from enum import IntEnum
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


class BleakError(Exception):
    pass


class BleakGATTProtocolErrorCode(IntEnum):
    INSUFFICIENT_AUTHENTICATION = 5
    INSUFFICIENT_ENCRYPTION = 15


class BleakGATTProtocolError(BleakError):
    def __init__(self, code):
        self.code = code


# Import the Bluetooth layer without loading the integration entry point.
package = ModuleType("fumis_air_wire_tests")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "fumis_air")]
with patch.dict(sys.modules, {
    package.__name__: package,
    "bleak.exc": SimpleNamespace(
        BleakError=BleakError,
        BleakGATTProtocolError=BleakGATTProtocolError,
        BleakGATTProtocolErrorCode=BleakGATTProtocolErrorCode,
    ),
    "bleak_retry_connector": SimpleNamespace(
        BleakClientWithServiceCache=object, establish_connection=None,
    ),
}):
    ble = import_module(f"{package.__name__}.ble")
    protocol = import_module(f"{package.__name__}.protocol")

ADDRESS = "0000fff1-0000-1000-8000-00805f9b34fb"
DATA = "0000fff2-0000-1000-8000-00805f9b34fb"


class RegisterPeer:
    def __init__(self, registers=None, *, reply=None, security_error=None):
        self.registers = registers or {}
        self.reply = reply
        self.security_error = security_error
        self.is_connected = True
        self.traffic = []

    async def pair(self):
        self.security_error = None

    async def disconnect(self):
        self.is_connected = False

    async def write_gatt_char(self, characteristic, frame, *, response):
        if not self.is_connected:
            raise ConnectionError("Controller disconnected")
        if self.security_error is not None:
            raise self.security_error
        self.traffic.append(("write", characteristic, bytes(frame)))

    async def read_gatt_char(self, characteristic):
        operation, address, frame = self.traffic[-1]
        self.traffic.append(("read", characteristic))
        if (operation, address, characteristic) != ("write", ADDRESS, DATA):
            raise AssertionError("Register reads must write FFF1 before reading FFF2")
        registers = struct.unpack(">5H", frame)
        if self.reply is not None:
            return self.reply
        return struct.pack(">5H", *(self.registers[register] for register in registers))


class BluetoothRegisterTests(unittest.IsolatedAsyncioTestCase):
    def connection(self, *peers):
        peers = iter(peers)

        async def connect():
            return next(peers)

        connection = ble.RegisterConnection(connect)
        self.addAsyncCleanup(connection.async_shutdown)
        return connection

    async def test_read_returns_requested_words_across_frames(self):
        expected = {
            0x2801: 0xFFFE,
            0x2802: 0x00CD,
            0x2803: 0x019A,
            0x2804: 0x0234,
            0x2805: 0x0321,
            0x2901: 2,
        }
        connection = self.connection(RegisterPeer(expected))
        readings = await connection.async_read_registers((0x2901, *expected))

        self.assertEqual(readings, expected)

    async def test_read_rejects_wrong_length_replies(self):
        for length in (8, 12):
            with self.subTest(length=length):
                connection = self.connection(RegisterPeer(reply=bytes(length)))
                with self.assertRaises(protocol.FumisAirProtocolError):
                    await connection.async_read_registers((0x2901,))

    async def test_secure_read_succeeds_after_pairing_and_reconnect(self):
        for error in (
            BleakError(
                "Bluetooth GATT Error address=AA:BB:CC:DD:EE:FF handle=37 error=15 "
                "description=Insufficient encryption"
            ),
            BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_AUTHENTICATION),
        ):
            with self.subTest(error=error):
                first = RegisterPeer({0x2901: 0}, security_error=error)
                second = RegisterPeer({0x2901: 2}, security_error=error)
                connection = self.connection(first, second)

                self.assertEqual(await connection.async_read_registers((0x2901,)), {0x2901: 0})
                await first.disconnect()
                self.assertEqual(await connection.async_read_registers((0x2901,)), {0x2901: 2})

    async def test_write_sends_address_then_signed_or_unsigned_word(self):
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
                    [("write", ADDRESS, b"\x12\x34" * 5), ("write", DATA, word * 5)],
                )

    async def test_out_of_range_write_sends_nothing(self):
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