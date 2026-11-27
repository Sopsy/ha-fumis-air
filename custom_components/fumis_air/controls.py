"""Control value encoding, maintenance safety checks, and actuator testing."""

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from decimal import Decimal
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import translation

from .ble import CONTROLLER_ERRORS, error_detail, is_retryable_controller_error
from .const import DOMAIN
from .parameters import (
    ControllerEntityMetadata,
    FanSettings,
    ProtocolSettings,
    scale_value,
    validated_raw_value,
)
from .protocol import encode_write, fan_register_value

if TYPE_CHECKING:
    from .coordinator import FumisAirCoordinator

type ControlValue = float | str | bool | None


def invalid_control(key: str, **placeholders: object) -> ServiceValidationError:
    """Build a translated error for a rejected control request."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={k: str(v) for k, v in placeholders.items()} or None,
    )


def requested_word(item: ControllerEntityMetadata, value: ControlValue) -> int | None:
    """Validate the requested value before opening a transaction."""
    if item.platform == "button":
        return None  # Buttons supply their own command sequence.
    if item.platform == "number":
        return _number_word(item, value)
    if item.platform == "select":
        for code, option in (item.value_map or {}).items():
            if option == value:
                return code
        raise invalid_control("unsupported_option", option=value)
    assert value is not None
    return int(value)


def _number_word(item: ControllerEntityMetadata, value: ControlValue) -> int:
    """Require a finite, in-range setting on an exact register step."""
    minimum, maximum = item.raw_limits
    if type(value) not in (int, float):
        raise invalid_control("number_not_finite")
    numeric = Decimal(str(value))
    if not numeric.is_finite():
        raise invalid_control("number_not_finite")
    word = numeric / Decimal(str(item.scale))
    if not minimum <= word <= maximum:
        raise invalid_control(
            "number_out_of_range",
            minimum=scale_value(minimum, item.scale),
            maximum=scale_value(maximum, item.scale),
        )
    if word != word.to_integral_value():
        raise invalid_control("number_step_mismatch", step=f"{item.scale:g}")
    return int(word)


def air_control_word(
    item: ControllerEntityMetadata,
    value: int,
    current: int | None,
    settings: FanSettings,
) -> int:
    """Encode a requested manual air position or automatic mode toggle."""
    if item.platform == "number":
        return fan_register_value(value, settings)
    if not value and settings["preserve_position_when_automatic"]:
        assert current is not None
        position = current & settings["position_mask"]
        minimum = settings["minimum_position"]
        if minimum <= position <= settings["maximum_position"]:
            return position
        return minimum
    return fan_register_value(0, settings, automatic=bool(value))


def _live_value(
    catalog: Mapping[str, ControllerEntityMetadata],
    key: str,
    data: Mapping[int, int],
) -> int | None:
    item = catalog[key]
    return validated_raw_value(item, data.get(item.register))


def _has_room_temperature_input(
    catalog: Mapping[str, ControllerEntityMetadata], data: Mapping[int, int]
) -> bool:
    channel = catalog["room_temperature_input_channel"]
    value = data.get(channel.register)
    return bool(value) and value in (channel.value_map or {})


def room_temperature_range(
    catalog: Mapping[str, ControllerEntityMetadata],
    item: ControllerEntityMetadata,
    data: Mapping[int, int],
) -> tuple[int, int] | None:
    """Return sane live temperature limits in register units."""
    mode = catalog.get("heat_control_mode")
    if mode is not None and mode.register in item.poll_dependencies:
        heat_mode = _live_value(catalog, mode.entity_key, data)
        if not heat_mode or not _has_room_temperature_input(catalog, data):
            return None
    minimum = _live_value(catalog, "minimum_room_temperature_setpoint", data)
    maximum = _live_value(catalog, "maximum_room_temperature_setpoint", data)
    if minimum is not None and maximum is not None and minimum < maximum:
        return minimum, maximum
    return None


def supported_select_options(
    catalog: Mapping[str, ControllerEntityMetadata],
    protocol: ProtocolSettings,
    item: ControllerEntityMetadata,
    data: Mapping[int, int],
) -> tuple[int, ...]:
    """Return the option codes currently supported by a select entity."""
    options = item.value_map or {}
    if item.entity_key == "fuel_type":
        count_item = catalog["fuel_profile_count"]
        count = data.get(count_item.register)
    elif item.entity_key == "power_level":
        if _live_value(catalog, "heat_control_mode", data) != 0:
            return ()
        count_item = item
        count = (
            data[catalog["heat_control_mode"].register]
            >> protocol["power_level_count_shift"]
        )
    elif item.entity_key == "heat_control_mode" and not _has_room_temperature_input(
        catalog, data
    ):
        return (0,)
    else:
        return tuple(sorted(options))

    if (count := validated_raw_value(count_item, count)) is None:
        return ()
    minimum, _ = count_item.raw_limits
    return tuple(code for code in sorted(options) if minimum <= code <= count)


def _checks_live_options(item: ControllerEntityMetadata, value: int) -> bool:
    """Return whether a select write must check live option availability."""
    return (
        item.platform == "select"
        and bool(item.poll_dependencies)
        and not (item.entity_key == "heat_control_mode" and value == 0)
    )


def control_read_registers(
    catalog: Mapping[str, ControllerEntityMetadata],
    protocol: ProtocolSettings,
    item: ControllerEntityMetadata,
    value: int | None,
) -> tuple[int, ...]:
    """Return the live registers needed to validate and encode one write."""
    if value is None:
        return (item.register,) if item.has_limits else ()
    if item.on_mask is not None or (
        item.behavior == "air_control"
        and item.platform == "switch"
        and not value
        and protocol["air_control"]["preserve_position_when_automatic"]
    ):
        return (item.register,)
    if item.behavior == "room_temperature":
        return item.poll_dependencies
    registers = item.poll_dependencies if _checks_live_options(item, value) else ()
    if item.entity_key == "heat_control_mode":
        return (*registers, catalog["power_level"].register)
    return registers


def prepare_writes(
    catalog: Mapping[str, ControllerEntityMetadata],
    protocol: ProtocolSettings,
    item: ControllerEntityMetadata,
    value: int | None,
    data: Mapping[int, int],
) -> list[tuple[bytes, bytes]]:
    """Check live requirements and encode every frame before sending any writes."""
    if value is not None:
        word = _prepare_control_value(catalog, protocol, item, value, data)
        signed = item.platform == "number" and item.signed
        return [encode_write(item.write_command, word, signed=signed)]

    if item.has_limits:
        live = data[item.register]
        if validated_raw_value(item, live) is None:
            raise invalid_control(
                "invalid_register_value", register=item.register, value=live
            )
    return [
        encode_write(register, data[item.register] if word == "current" else word)
        for register, word in item.commands
    ]


def _prepare_control_value(
    catalog: Mapping[str, ControllerEntityMetadata],
    protocol: ProtocolSettings,
    item: ControllerEntityMetadata,
    value: int,
    data: Mapping[int, int],
) -> int:
    """Apply live controller checks and encode profile-specific control bits."""
    if (mask := item.on_mask) is not None:
        current = data[item.register]
        return current | mask if value else current & ~mask
    if item.behavior == "air_control":
        return air_control_word(
            item, value, data.get(item.register), protocol["air_control"]
        )

    if item.behavior == "room_temperature":
        limits = room_temperature_range(catalog, item, data)
        if limits is None:
            raise invalid_control("temperature_limits_unavailable")
        if not limits[0] <= value <= limits[1]:
            raise invalid_control("temperature_outside_limits")
        return value
    if _checks_live_options(item, value) and value not in (
        supported_select_options(catalog, protocol, item, data)
    ):
        raise invalid_control("option_unavailable")
    if item.entity_key == "heat_control_mode":
        power_item = catalog["power_level"]
        power = validated_raw_value(power_item, data.get(power_item.register))
        return value | (power if power is not None else power_item.raw_limits[0])
    return value


def maintenance_registers(
    catalog: Mapping[str, ControllerEntityMetadata],
    protocol: ProtocolSettings,
    *,
    check_temperature: bool = True,
) -> tuple[int, ...]:
    """Return the registers inspected before a protected maintenance write."""
    maintenance = protocol["maintenance"]
    temperatures = (
        tuple(catalog[key].register for key in maintenance["temperature_entities"])
        if check_temperature
        else ()
    )
    return (
        catalog["status"].register,
        catalog[maintenance["sensor_fault_entity"]].register,
        *temperatures,
    )


async def async_validate_safe_maintenance(
    hass: HomeAssistant,
    catalog: Mapping[str, ControllerEntityMetadata],
    protocol: ProtocolSettings,
    values: Mapping[int, int],
    *,
    check_temperature: bool = True,
) -> None:
    """Require standby, no sensor faults, and safe temperatures by default."""
    maintenance = protocol["maintenance"]
    status_register = catalog["status"].register
    sensor_errors = catalog[maintenance["sensor_fault_entity"]].register
    status_code, fault_code = values[status_register], values[sensor_errors]
    if status_code != maintenance["standby_status"] or fault_code:
        raise invalid_control(
            "maintenance_requires_standby", status=status_code, fault=fault_code
        )
    if not check_temperature:
        return
    minimum = maintenance["temperature_minimum_c"]
    limit = maintenance["temperature_limit_c"]
    for key in maintenance["temperature_entities"]:
        item = catalog[key]
        raw_value = validated_raw_value(item, values[item.register])
        assert raw_value is not None
        temperature = scale_value(raw_value, item.scale)
        if not minimum <= temperature <= limit:
            raise invalid_control(
                "maintenance_temperature_outside_limits",
                sensor_name=await _async_sensor_name(hass, item),
                temperature=f"{temperature:g}",
                minimum=minimum,
                maximum=limit,
            )


async def _async_sensor_name(
    hass: HomeAssistant, item: ControllerEntityMetadata
) -> str:
    """Resolve the catalog entity's display label without a registry lookup."""
    strings = await translation.async_get_translations(
        hass, hass.config.language, "entity", {DOMAIN}
    )
    key = f"component.{DOMAIN}.entity.{item.platform}.{item.entity_key}.name"
    return strings.get(key, item.entity_key.replace("_", " ").capitalize())


_SHUTDOWN_STOP_TIMEOUT_SECONDS = 5


class ActuatorTestController:
    """Serialize timed actuator tests and guarantee a stop command on exit."""

    def __init__(self, coordinator: FumisAirCoordinator) -> None:
        """Initialize actuator-test synchronization state."""
        self._coordinator = coordinator
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._active = False
        self._started = False
        self._shutting_down = False
        self._stop_error: HomeAssistantError | None = None
        self.active_channel = 0

    async def async_shutdown(self) -> None:
        """Signal any active test to stop and wait briefly if an output was energized."""
        self._shutting_down = True
        self._stop.set()
        if self._started:
            with suppress(TimeoutError):
                async with asyncio.timeout(_SHUTDOWN_STOP_TIMEOUT_SECONDS):
                    async with self._lock:
                        pass

    async def async_handle(
        self,
        item: ControllerEntityMetadata,
        channel: int,
    ) -> None:
        """Start a timed output test or stop an active or idle output."""
        stop_frames = encode_write(item.write_command, 0)
        if channel == 0:
            if self._active:
                self._stop.set()
                async with self._lock:
                    if self._stop_error is not None:
                        raise self._stop_error
                    return
            async with (
                self._lock,
                self._coordinator.connection.async_transaction() as tx,
            ):
                await tx.async_write(stop_frames, pair_if_needed=True)
                return

        if self._lock.locked():
            raise invalid_control("actuator_test_running")
        async with self._lock:
            self._active = True
            try:
                await self._async_test(item, channel, stop_frames)
            finally:
                self._active = False

    async def _async_test(
        self,
        item: ControllerEntityMetadata,
        channel: int,
        stop_frames: tuple[bytes, bytes],
    ) -> None:
        """Briefly test one output without holding the BLE lock across the sleep."""
        coordinator = self._coordinator
        catalog = coordinator.catalog
        protocol = coordinator.profile.protocol
        settings = protocol["actuator_test"]
        start_frames = encode_write(
            item.write_command,
            (channel << settings["channel_shift"]) | settings["level"],
        )
        self._stop.clear()
        self._stop_error = None
        registers = (
            *maintenance_registers(catalog, protocol),
            *_actuator_channel_registers(catalog, channel),
        )
        try:
            async with coordinator.connection.async_transaction() as tx:
                data = await tx.async_read(registers, pair_if_needed=True)
                await async_validate_safe_maintenance(
                    coordinator.hass, catalog, protocol, data
                )
                _validate_actuator_channel(catalog, protocol, data, channel)
                if self._stop.is_set():
                    return
                self._started = True
                try:
                    await tx.async_write(start_frames, pair_if_needed=True)
                except CONTROLLER_ERRORS as err:
                    if not is_retryable_controller_error(err):
                        self._started = False
                    raise
            self.active_channel = channel
            coordinator.async_notify_status()
            with suppress(TimeoutError):
                async with asyncio.timeout(settings["duration_seconds"]):
                    await self._stop.wait()
        finally:
            if self._started:
                cleanup = asyncio.create_task(
                    self._async_end_test(stop_frames),
                    name=f"{coordinator.name} stop actuator test",
                )
                cancelled = False
                try:
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            cancelled = True
                    if cancelled:
                        cleanup.result()
                        raise asyncio.CancelledError
                except HomeAssistantError as err:
                    self._stop_error = err
                    raise
                finally:
                    self._started = False
                    self.active_channel = 0
                    coordinator.async_notify_status()

    async def _async_end_test(self, frames: tuple[bytes, bytes]) -> None:
        """Stop on the active link; retry once on transient errors unless shutting down."""
        attempts = 1 if self._shutting_down else 2
        for _ in range(attempts):
            try:
                async with self._coordinator.connection.async_transaction() as tx:
                    await tx.async_write(frames, pair_if_needed=True)
            except CONTROLLER_ERRORS as err:
                error = err
                if not is_retryable_controller_error(err):
                    break
            else:
                return
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="actuator_test_stop_failed",
            translation_placeholders={"error": error_detail(error)},
        ) from error


def _actuator_channel_registers(
    catalog: Mapping[str, ControllerEntityMetadata], channel: int
) -> tuple[int, ...]:
    """Return the fault and I/O role registers checked before testing a channel."""
    faults = tuple(catalog[key].register for key in ("motor_error", "control_error"))
    if f"io_{channel}_mode" in catalog:
        return (*faults, catalog[f"input_{channel}_configuration"].register)
    return faults


def _validate_actuator_channel(
    catalog: Mapping[str, ControllerEntityMetadata],
    protocol: ProtocolSettings,
    data: Mapping[int, int],
    channel: int,
) -> None:
    """Verify there are no motor/control faults and I/O channels are outputs."""
    for key in ("motor_error", "control_error"):
        register = catalog[key].register
        if (fault := data[register]) != 0:
            raise invalid_control("device_fault", register=register, fault=fault)
    if f"io_{channel}_mode" in catalog:
        role = catalog[f"input_{channel}_configuration"].register
        if data[role] != protocol["output_mode"]:
            raise invalid_control(
                "actuator_channel_not_output", channel=channel, mode=data[role]
            )
