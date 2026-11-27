"""Polling and command coordination for supported fireplace controllers."""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING, cast

from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .ble import (
    CONTROLLER_ERRORS,
    PAIRING_HELP,
    RegisterConnection,
    async_connect,
    is_pairing_required,
)
from .const import (
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    CONF_ADVANCED_CONTROLLER_ACCESS,
)
from .identity import device_info
from .parameters import ControllerEntityMetadata, ControllerProfile, validated_raw_value
from .protocol import (
    FumisAirWriteError,
    decode_firmware_version,
    encode_write,
    fan_register_value,
    fan_setting,
    write_encoded_register,
)

if TYPE_CHECKING:
    from bleak import BleakClient

    from . import FumisAirConfigEntry

POLL_INTERVALS = {"medium": 30, "fast": 1, "slow": 300}
_LOGGER = logging.getLogger(__name__)


class FumisAirCoordinator:
    """Serialize BLE polling and commands over one retained connection."""

    config_entry: FumisAirConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: FumisAirConfigEntry,
        profile: ControllerProfile,
    ) -> None:
        self.device_info = None
        self.hass = hass
        self.config_entry = config_entry
        address = cast(str, config_entry.unique_id).upper()
        self.connection = RegisterConnection(
            lambda: async_connect(
                async_ble_device_from_address(hass, address, connectable=True), address
            )
        )
        self.profile = profile
        self.catalog = profile.entities
        self._actuator_test_lock = asyncio.Lock()
        self.coordinators: dict[str, DataUpdateCoordinator[dict[int, int]]] = {
            frequency: DataUpdateCoordinator(
                hass,
                logger=_LOGGER,
                config_entry=config_entry,
                name=f"{config_entry.title} {frequency}",
                update_method=partial(self._async_update_scheduled_data, frequency),
                update_interval=timedelta(seconds=interval),
                always_update=False,
            )
            for frequency, interval in POLL_INTERVALS.items()
        }
        for coordinator in self.coordinators.values():
            coordinator.data = {}

    async def _async_update_scheduled_data(self, frequency: str) -> dict[int, int]:
        """Poll the registers subscribed by entities on one refresh schedule."""
        coordinator = self.coordinators[frequency]
        registers = chain.from_iterable(coordinator.async_contexts())
        try:
            return await self.connection.async_read_registers(registers)
        except CONTROLLER_ERRORS as err:
            raise UpdateFailed(f"Unable to read controller {frequency}: {err}") from err

    async def async_setup(self) -> None:
        """Validate the controller, resolve profile requirements and read firmware."""
        status = self.catalog["status"]
        required_registers = (
            item.register for item in self.catalog.values() if item.require_mask is not None
        )
        try:
            values = await self.connection.async_read_registers((status.register, *required_registers))
        except CONTROLLER_ERRORS as err:
            message = f"Unable to read controller at setup: {err}"
            if is_pairing_required(err):
                message = f"{message}. {PAIRING_HELP}"
            raise ConfigEntryNotReady(message) from err
        if (current_status := values[status.register]) not in status.value_map:
            raise ConfigEntryError(f"The controller returned unknown status code {current_status}")
        self.catalog = {
            key: item
            for key, item in self.catalog.items()
            if item.require_mask is None
            or values[item.register] & item.require_mask == item.require_mask
        }

        high, low = self.profile.protocol["firmware_registers"]
        try:
            firmware = await self.connection.async_read_registers((high, low))
            version = decode_firmware_version(firmware[high], firmware[low])
        except CONTROLLER_ERRORS as err:
            version = None
            _LOGGER.debug("Unable to read optional controller firmware version: %s", err)
        self.device_info = device_info(self.config_entry, version)

    def room_temperature_range(
        self, item: ControllerEntityMetadata, data: dict[int, int]
    ) -> tuple[int, int] | None:
        """Return sane live temperature limits in register units."""
        if item.entity_key == "room_temperature_target":
            mode = self.catalog["heat_control_mode"]
            if not (
                validated_raw_value(mode, data.get(mode.register))
                and self._has_room_temperature_input(data)
            ):
                return None
        minimum, maximum = (
            validated_raw_value(item, data.get(self.catalog[key].register))
            for key in ("minimum_room_temperature_setpoint", "maximum_room_temperature_setpoint")
        )
        if minimum is not None and maximum is not None and minimum < maximum:
            return minimum, maximum
        return None

    def _has_room_temperature_input(self, data: dict[int, int]) -> bool:
        channel = self.catalog["room_temperature_input_channel"]
        return bool((value := data.get(channel.register)) and value in channel.value_map)

    def supported_select_options(
        self, item: ControllerEntityMetadata, data: dict[int, int]
    ) -> tuple[int, ...]:
        """Return the option codes currently supported by a select entity."""
        if item.entity_key == "fuel_type":
            count_item = self.catalog["fuel_profile_count"]
            count = data.get(count_item.register)
        elif item.entity_key == "power_level":
            mode_item = self.catalog["heat_control_mode"]
            if validated_raw_value(mode_item, data.get(mode_item.register)) != 0:
                return ()
            count_item = self.catalog["power_level_count"]
            count = data[mode_item.register] >> self.profile.protocol["power_level_count_shift"]
        elif item.entity_key == "heat_control_mode" and not self._has_room_temperature_input(data):
            return (0,)
        else:
            return tuple(sorted(item.value_map))

        if (count := validated_raw_value(count_item, count)) is None:
            return ()
        return tuple(sorted(item.value_map.keys() & range(count_item.validate["min"], count + 1)))

    async def _async_set_control(
        self, item: ControllerEntityMetadata, value: float | int | str | bool | None = None
    ) -> None:
        """Run a profile control in one guarded transaction, then refresh."""
        try:
            raw_value = None if item.platform == "button" else _control_word(item, value)
            channel = raw_value if item.action == "actuator_test" else None
            if channel and self._actuator_test_lock.locked():
                raise HomeAssistantError("An actuator test is already running")
            lock = self._actuator_test_lock if channel else nullcontext()
            self._require_write_access(item)
            async with lock, self.connection.async_transaction() as client:
                if item.installer_only:
                    await self._async_require_safe_maintenance(client)
                if channel:
                    await self._async_test_actuator(client, item, channel)
                else:
                    for frames in await self._async_prepare_writes(client, item, raw_value):
                        self._require_write_access(item)
                        await write_encoded_register(client, *frames)
                if item.disconnect:
                    await self.connection.async_drop_client()
        except (HomeAssistantError, FumisAirWriteError, *CONTROLLER_ERRORS) as err:
            raise HomeAssistantError(f"Unable to write {item.name}: {err}") from err
        for coordinator in self.coordinators.values():
            self.hass.async_create_task(coordinator.async_request_refresh())

    async def _async_prepare_writes(
        self, client: BleakClient, item: ControllerEntityMetadata, value: int | None
    ) -> list[tuple[bytes, bytes]]:
        """Check live requirements and encode every frame before sending any writes."""
        if value is not None:
            word = await self._async_prepare_control_value(client, item, value)
            signed = item.platform == "number" and item.signed
            return [encode_write(item.write_command, word, signed=signed)]

        data = {}
        if item.validate:
            data = await self.connection.async_read_registers((item.register,), client=client)
            if validated_raw_value(item, live := data[item.register]) is None:
                raise HomeAssistantError(f"Register {item.register} reported invalid value {live}")
        return [
            encode_write(register, data[item.register] if word == "current" else word)
            for register, word in item.commands
        ]

    async def _async_prepare_control_value(
        self,
        client: BleakClient,
        item: ControllerEntityMetadata,
        value: int,
    ) -> int:
        """Apply live controller checks and encode profile-specific control bits."""
        mask = item.on_mask
        if item.behavior == "air_control" or mask is not None:
            data = await self.connection.async_read_registers((item.register,), client=client)
            current = data[item.register]
            if mask is not None:
                return current | mask if value else current & ~mask

            settings = self.profile.protocol["air_control"]
            if (setting := fan_setting(current, settings)) is None:
                raise HomeAssistantError(f"Invalid air-intake setting {current}")
            if item.platform == "number":
                return fan_register_value(value, settings)
            if not value and settings["preserve_position_when_automatic"]:
                return max(setting[1], settings["minimum_position"])
            return fan_register_value(0, settings, automatic=bool(value))

        heat_mode = item.entity_key == "heat_control_mode"
        room_setpoint = item.behavior == "room_temperature"
        if room_setpoint or (
            item.platform == "select" and item.poll_dependencies and not (heat_mode and value == 0)
        ):
            data = await self.connection.async_read_registers(item.poll_dependencies, client=client)
            if room_setpoint:
                if (limits := self.room_temperature_range(item, data)) is None:
                    raise HomeAssistantError("Temperature adjustment or its limits are unavailable")
                if not limits[0] <= value <= limits[1]:
                    raise HomeAssistantError("Target temperature is outside the live device limits")
            elif value not in self.supported_select_options(item, data):
                raise HomeAssistantError(
                    f"{item.value_map[value]} is unavailable on the controller"
                )
        return value | self.catalog["power_level"].validate["min"] if heat_mode else value

    def _require_write_access(self, item: ControllerEntityMetadata) -> None:
        """Require View and edit access for protected controller entities."""
        access = self.config_entry.options.get(CONF_ADVANCED_CONTROLLER_ACCESS)
        if item.installer_only and access != ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT:
            raise HomeAssistantError("Advanced controller entities are not enabled for editing")

    async def _async_require_safe_maintenance(self, client: BleakClient) -> None:
        """Require standby, no sensor faults, and safe temperatures."""
        maintenance = self.profile.protocol["maintenance"]
        status = self.catalog["status"].register
        sensor_errors = self.catalog[maintenance["sensor_fault_entity"]].register
        temperatures = tuple(self.catalog[key] for key in maintenance["temperature_entities"])
        registers = (status, sensor_errors, *(item.register for item in temperatures))
        values = await self.connection.async_read_registers(registers, client=client)
        status_code, fault_code = values[status], values[sensor_errors]
        if status_code != maintenance["standby_status"] or fault_code:
            raise HomeAssistantError(
                f"controller must be in standby (status {status_code}) "
                f"without sensor faults (register value {fault_code})"
            )
        minimum = maintenance["temperature_minimum_c"]
        limit = maintenance["temperature_limit_c"]
        for item in temperatures:
            raw_value = validated_raw_value(item, values[item.register])
            temperature = None if raw_value is None else raw_value * item.scale
            if temperature is None or not minimum <= temperature <= limit:
                reading = "unavailable" if temperature is None else f"{temperature:g} °C"
                raise HomeAssistantError(
                    f"{item.name}: {reading} (requires {minimum} to {limit} °C)"
                )

    async def _async_test_actuator(
        self, client: BleakClient, item: ControllerEntityMetadata, channel: int
    ) -> None:
        """Briefly test one output, then return control to the controller."""
        settings = self.profile.protocol["actuator_test"]
        stop_frames = encode_write(item.write_command, 0)
        faults = tuple(self.catalog[key].register for key in ("motor_error", "control_error"))
        role = self.catalog[f"input_{channel}_configuration"].register if channel >= 5 else None
        registers = faults if role is None else (*faults, role)
        data = await self.connection.async_read_registers(registers, client=client)
        for register in faults:
            if (fault := data[register]) != 0:
                raise HomeAssistantError(f"fault code {fault} in register {register}")
        if role is not None and data[role] != self.profile.protocol["output_mode"]:
            raise HomeAssistantError(f"channel {channel} is not an output (mode {data[role]})")
        self._require_write_access(item)
        start_frames = encode_write(
            item.write_command, (channel << settings["channel_shift"]) | settings["level"]
        )
        try:
            await write_encoded_register(client, *start_frames)
            await asyncio.sleep(settings["duration_seconds"])
        finally:
            cleanup = asyncio.create_task(self._async_end_actuator_test(client, stop_frames))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise

    async def _async_end_actuator_test(
        self,
        client: BleakClient,
        frames: tuple[bytes, bytes],
    ) -> None:
        for attempt in range(2):
            try:
                if attempt:
                    client = await self.connection.async_get_client()
                await write_encoded_register(client, *frames)
                return
            except CONTROLLER_ERRORS as err:
                await self.connection.async_drop_client()
                if attempt:
                    raise HomeAssistantError(
                        f"Could not stop actuator test: {err}. Check the controller before use."
                    ) from err


def _number_word(item: ControllerEntityMetadata, value: float | int | str | bool | None) -> int:
    """Convert a finite, in-range numeric setting to a whole register word."""
    minimum, maximum = item.raw_limits
    if type(value) not in (int, float) or not (numeric := Decimal(str(value))).is_finite():
        reason = "must be a finite number"
    elif not minimum <= (word := numeric / Decimal(str(item.scale))) <= maximum:
        reason = f"must be between {minimum * item.scale} and {maximum * item.scale}"
    elif word != word.to_integral_value():
        reason = f"must use {item.scale:g} steps"
    else:
        return int(word)
    raise HomeAssistantError(reason)


def _control_word(
    item: ControllerEntityMetadata, value: float | int | str | bool | None
) -> int:
    """Validate and encode one number, select, or switch value."""
    if item.platform == "number":
        return _number_word(item, value)
    if item.platform == "select":
        for code, label in item.value_map.items():
            if label == value:
                return code
        raise HomeAssistantError(f"Unsupported option {value!r}")
    return int(value)
