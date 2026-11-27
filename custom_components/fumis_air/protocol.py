"""BLE register protocol for supported fireplace controllers."""

import asyncio
from collections.abc import Iterable, Sequence
from functools import lru_cache
from itertools import batched
import struct
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.characteristic import BleakGATTCharacteristic

    from .parameters import FanSettings

type CharacteristicSpecifier = BleakGATTCharacteristic | str

SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
CHARACTERISTIC_ADDRESS_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
CHARACTERISTIC_DATA_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"

WORDS_PER_REQUEST = 5
REGISTER_SETTLE_SECONDS = 0.3
REGISTER_OPERATION_TIMEOUT_SECONDS = 2
_REGISTER_WORDS = struct.Struct(f">{WORDS_PER_REQUEST}H")

type PackedReadBatch = tuple[tuple[int, ...], bytes]


class FumisAirProtocolError(Exception):
    """The peripheral returned data that does not match the controller protocol."""


class FumisAirWriteError(ValueError):
    """A controller write cannot be represented by one register word."""


@lru_cache(maxsize=64)
def _packed_read_batches(
    registers: tuple[int, ...],
) -> tuple[PackedReadBatch, ...]:
    """Build cached (batch, address_frame) pairs for sorted register IDs."""
    return tuple(
        (
            batch,
            _REGISTER_WORDS.pack(
                *batch, *((batch[-1],) * (WORDS_PER_REQUEST - len(batch)))
            ),
        )
        for batch in batched(registers, WORDS_PER_REQUEST, strict=False)
    )


def packed_read_batches(
    registers: Iterable[int],
) -> tuple[PackedReadBatch, ...]:
    """Return unique, ordered register groups with pre-packed address frames."""
    return _packed_read_batches(tuple(sorted(set(registers))))


def fan_setting(value: int | None, settings: FanSettings) -> tuple[bool, int] | None:
    """Decode the automatic flag and raw regulator position from a register word."""
    if value is None:
        return None
    return (
        bool(value & settings["automatic_mask"]),
        value & settings["position_mask"],
    )


def fan_position_percent(
    value: int | None,
    settings: FanSettings,
) -> int | None:
    """Convert a controller regulator position to the nearest percentage."""
    minimum = settings["minimum_position"]
    maximum = settings["maximum_position"]
    if value is None or not minimum <= value <= maximum:
        return None
    span = maximum - minimum
    return ((value - minimum) * 200 + span) // (2 * span)


def fan_register_value(
    percent: int,
    settings: FanSettings,
    *,
    automatic: bool = False,
) -> int:
    """Encode the nearest model-specific air position and the mode bit."""
    minimum = settings["minimum_position"]
    span = settings["maximum_position"] - minimum
    position = minimum + (span * percent * 2 + 100) // 200
    return position | (settings["automatic_mask"] if automatic else 0)


def decode_firmware_version(high: int, low: int) -> str | None:
    """Decode the controller's packed firmware version fields."""
    if (high, low) in {(0, 0), (0xFFFF, 0xFFFF)}:
        return None
    major = high & 0xFF
    build = (high >> 8) & 0x3F
    minor = (low >> 7) & 0x3F
    patch = low & 0x7F
    version = f"{major}.{minor}.{patch}"
    if high & 0x8000:
        return f"{version}-a.{build}"
    if high & 0x4000:
        return f"{version}-b.{build}"
    return version


def encode_write(
    register: int, value: int, *, signed: bool = False
) -> tuple[bytes, bytes]:
    """Encode a register write as repeated five-word address and value frames."""
    if type(register) is not int or type(value) is not int:
        raise FumisAirWriteError(
            f"Register address and value must be integers: {register!r}, {value!r}"
        )
    try:
        address_word = register.to_bytes(2, "big")
        value_word = value.to_bytes(2, "big", signed=signed)
    except OverflowError as err:
        raise FumisAirWriteError(
            f"Invalid register write ({register!r}, {value!r}): {err}"
        ) from err

    return address_word * WORDS_PER_REQUEST, value_word * WORDS_PER_REQUEST


async def write_encoded_register(
    client: BleakClient,
    address_frame: bytes,
    value_frame: bytes,
    *,
    settle_seconds: float | None = None,
    address_char: CharacteristicSpecifier = CHARACTERISTIC_ADDRESS_UUID,
    data_char: CharacteristicSpecifier = CHARACTERISTIC_DATA_UUID,
) -> None:
    """Send already-validated address and value frames as one write."""
    async with asyncio.timeout(REGISTER_OPERATION_TIMEOUT_SECONDS):
        await _write_address_frame(client, address_frame, settle_seconds, address_char)
        await client.write_gatt_char(data_char, value_frame, response=True)


async def _write_address_frame(
    client: BleakClient,
    frame: bytes,
    settle_seconds: float | None,
    address_char: CharacteristicSpecifier = CHARACTERISTIC_ADDRESS_UUID,
) -> None:
    await client.write_gatt_char(address_char, frame, response=True)
    await asyncio.sleep(
        REGISTER_SETTLE_SECONDS if settle_seconds is None else settle_seconds
    )


async def read_registers(
    client: BleakClient,
    registers: Iterable[int],
    *,
    settle_seconds: float | None = None,
    out: dict[int, int] | None = None,
    address_char: CharacteristicSpecifier = CHARACTERISTIC_ADDRESS_UUID,
    data_char: CharacteristicSpecifier = CHARACTERISTIC_DATA_UUID,
) -> dict[int, int]:
    """Read registers on a client already held by a transaction, without retries."""
    batches = packed_read_batches(registers)
    if out is None and len(batches) == 1:
        return await read_encoded_batch(
            client,
            *batches[0],
            settle_seconds=settle_seconds,
            address_char=address_char,
            data_char=data_char,
        )
    values = {} if out is None else out
    for batch, frame in batches:
        await read_encoded_batch(
            client,
            batch,
            frame,
            settle_seconds=settle_seconds,
            out=values,
            address_char=address_char,
            data_char=data_char,
        )
    return values


async def read_encoded_batch(
    client: BleakClient,
    registers: Sequence[int],
    frame: bytes,
    *,
    settle_seconds: float | None = None,
    out: dict[int, int] | None = None,
    address_char: CharacteristicSpecifier = CHARACTERISTIC_ADDRESS_UUID,
    data_char: CharacteristicSpecifier = CHARACTERISTIC_DATA_UUID,
) -> dict[int, int]:
    """Read one pre-packed group using the controller's FFF1/FFF2 transaction."""
    async with asyncio.timeout(REGISTER_OPERATION_TIMEOUT_SECONDS):
        await _write_address_frame(client, frame, settle_seconds, address_char)
        payload = await client.read_gatt_char(data_char)
    try:
        words = _REGISTER_WORDS.unpack(payload)
    except struct.error as err:
        raise FumisAirProtocolError(
            f"Expected a {_REGISTER_WORDS.size}-byte register response, received {len(payload)} bytes"
        ) from err
    if out is None:
        return dict(zip(registers, words, strict=False))
    for register, word in zip(registers, words, strict=False):
        out[register] = word
    return out
