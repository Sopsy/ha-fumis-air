"""BLE register protocol for supported fireplace controllers."""

import asyncio
from collections.abc import Iterable, Iterator, Sequence
from itertools import batched
import struct
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bleak import BleakClient

    from .parameters import FanSettings

SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
CHARACTERISTIC_ADDRESS_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"
CHARACTERISTIC_DATA_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"

WORDS_PER_REQUEST = 5
REGISTER_SETTLE_SECONDS = 0.15
REGISTER_OPERATION_TIMEOUT_SECONDS = 2
_REGISTER_WORDS = struct.Struct(f">{WORDS_PER_REQUEST}H")


class FumisAirProtocolError(Exception):
    """The peripheral returned data that does not match the controller protocol."""


class FumisAirWriteError(ValueError):
    """A controller write cannot be represented by one register word."""


def register_batches(registers: Iterable[int]) -> Iterator[tuple[int, ...]]:
    """Yield unique, ordered register IDs in controller-sized groups."""
    return batched(sorted(set(registers)), WORDS_PER_REQUEST)


def fan_setting(value: int | None, settings: "FanSettings") -> tuple[bool, int] | None:
    """Decode the mode and position from a valid packed fan-setting word."""
    valid_bits = settings["automatic_mask"] | settings["position_mask"]
    if value is None or value & ~valid_bits:
        return None
    automatic = bool(value & settings["automatic_mask"])
    position = value & settings["position_mask"]
    in_range = settings["minimum_position"] <= position <= settings["maximum_position"]
    return (automatic, position) if in_range or (automatic and position == 0) else None


def fan_position_percent(
    value: int | None,
    settings: "FanSettings",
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
    settings: "FanSettings",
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
    client: "BleakClient", address_frame: bytes, value_frame: bytes
) -> None:
    """Send already-validated address and value frames as one write."""
    async with asyncio.timeout(REGISTER_OPERATION_TIMEOUT_SECONDS):
        await _write_address_frame(client, address_frame)
        await client.write_gatt_char(
            CHARACTERISTIC_DATA_UUID, value_frame, response=True
        )


async def _write_address_frame(client: "BleakClient", frame: bytes) -> None:
    await client.write_gatt_char(CHARACTERISTIC_ADDRESS_UUID, frame, response=True)
    await asyncio.sleep(REGISTER_SETTLE_SECONDS)


async def read_registers(
    client: "BleakClient", registers: Iterable[int]
) -> dict[int, int]:
    """Read registers on a client already held by a transaction, without retries."""
    values = {}
    for batch in register_batches(registers):
        values.update(await read_register_batch(client, batch))
    return values


async def read_register_batch(
    client: "BleakClient", registers: Sequence[int]
) -> dict[int, int]:
    """Read one group using the controller's FFF1/FFF2 transaction."""
    padding = (registers[-1],) * (WORDS_PER_REQUEST - len(registers))
    frame = _REGISTER_WORDS.pack(*registers, *padding)
    async with asyncio.timeout(REGISTER_OPERATION_TIMEOUT_SECONDS):
        await _write_address_frame(client, frame)
        payload = await client.read_gatt_char(CHARACTERISTIC_DATA_UUID)
    try:
        return dict(zip(registers, _REGISTER_WORDS.unpack(payload), strict=False))
    except struct.error as err:
        raise FumisAirProtocolError(
            f"Expected a {_REGISTER_WORDS.size}-byte register response, received {len(payload)} bytes"
        ) from err
