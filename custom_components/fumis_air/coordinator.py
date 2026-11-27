"""Polling and command coordination for supported fireplace controllers."""

import asyncio
from collections.abc import Iterable
from contextlib import suppress
from copy import copy
from datetime import timedelta
from functools import partial
from itertools import chain
import logging
from typing import TYPE_CHECKING

from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)

from .ble import (
    CONTROLLER_ERRORS,
    RegisterConnection,
    async_connect,
    is_pairing_required,
    is_retryable_controller_error,
)
from .const import (
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    DOMAIN,
)
from .control_values import (
    ControlValue,
    air_control_word,
    invalid_control,
    requested_word,
)
from .identity import device_info, entry_address
from .parameters import (
    ControllerEntityMetadata,
    ControllerProfile,
    scale_value,
    validated_raw_value,
)
from .protocol import (
    FumisAirWriteError,
    decode_firmware_version,
    encode_write,
    write_encoded_register,
)

if TYPE_CHECKING:
    from bleak import BleakClient

    from . import FumisAirConfigEntry

POLL_INTERVALS = {"medium": 30, "fast": 1, "slow": 300}
_POLL_RETRIES = 2
_POLL_RETRY_DELAY_SECONDS = 1
_PAIRING_FAILURE_LIMIT = 2
_LOGGER = logging.getLogger(__name__)
type PollGroup = DataUpdateCoordinator[dict[int, int]]


def create_register_connection(hass: HomeAssistant, address: str) -> RegisterConnection:
    """Create a connection that resolves the controller's current Bluetooth adapter."""
    address = address.upper()
    return RegisterConnection(
        lambda: async_connect(
            async_ble_device_from_address(hass, address, connectable=True), address
        )
    )


async def async_read_startup_registers(
    connection: RegisterConnection,
    status: ControllerEntityMetadata,
    extra_registers: Iterable[int] = (),
) -> dict[int, int]:
    """Read the controller status and ensure the selected profile recognizes it."""
    values = await connection.async_read_registers((status.register, *extra_registers))
    current_status = values[status.register]
    if current_status not in (status.value_map or {}):
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_controller_status",
            translation_placeholders={"status": str(current_status)},
        )
    return values


class FumisAirCoordinator:
    """Serialize BLE polling and commands over one retained connection."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: FumisAirConfigEntry,
        profile: ControllerProfile,
    ) -> None:
        """Initialize the connection and the profile's polling schedules."""
        self.device_info: DeviceInfo | None = None
        self.hass = hass
        self.config_entry = config_entry
        self.connection = create_register_connection(hass, entry_address(config_entry))
        self.profile = profile
        self.catalog = profile.entities
        self._pairing_failures = 0
        self._pairing_issue_id = f"pairing_required_{config_entry.entry_id}"
        self._actuator_test_lock = asyncio.Lock()
        self._actuator_test_stop = asyncio.Event()
        self.active_actuator_channel = 0
        self._startup_values: dict[int, int] = {}
        self.coordinators: dict[str, PollGroup] = {}
        for frequency, interval in POLL_INTERVALS.items():
            group: PollGroup = DataUpdateCoordinator(
                hass,
                logger=_LOGGER,
                config_entry=config_entry,
                name=f"{config_entry.title} {frequency}",
                update_method=partial(self._async_update_scheduled_data, frequency),
                update_interval=timedelta(seconds=interval),
                always_update=False,
            )
            group.data = {}
            self.coordinators[frequency] = group

    async def _async_update_scheduled_data(self, frequency: str) -> dict[int, int]:
        """Poll the registers subscribed by entities on one refresh schedule."""
        coordinator = self.coordinators[frequency]
        registers = tuple(chain.from_iterable(coordinator.async_contexts()))
        cached = {
            reg: self._startup_values[reg]
            for reg in registers
            if reg in self._startup_values
        }
        unread = tuple(reg for reg in registers if reg not in cached)
        try:
            values = cached | await self._async_read_scheduled_registers(unread)
        except CONTROLLER_ERRORS as err:
            failure = self._poll_failure(err)
            if isinstance(failure, UpdateFailedUnreachable):
                self._mark_peers_unreachable(coordinator, failure)
            elif not coordinator.last_update_success and isinstance(
                coordinator.last_exception, UpdateFailedUnreachable
            ):
                _LOGGER.error("Error fetching %s data: %s", coordinator.name, failure)
            raise failure from err

        if not values and not coordinator.last_update_success:
            assert isinstance(coordinator.last_exception, UpdateFailed)
            # Preserve the failure without extending the previous traceback.
            raise copy(coordinator.last_exception)
        if values and self._pairing_failures:
            self._pairing_failures = 0
            ir.async_delete_issue(self.hass, DOMAIN, self._pairing_issue_id)
        return values

    async def _async_read_scheduled_registers(
        self, registers: tuple[int, ...]
    ) -> dict[int, int]:
        """Retry a failed transient poll before changing availability."""
        if not registers:
            return {}
        for _ in range(_POLL_RETRIES):
            try:
                return await self.connection.async_read_registers(registers)
            except CONTROLLER_ERRORS as err:
                if not is_retryable_controller_error(err):
                    raise
                await asyncio.sleep(_POLL_RETRY_DELAY_SECONDS)
        return await self.connection.async_read_registers(registers)

    def _poll_failure(self, err: Exception) -> UpdateFailed:
        """Report persistent pairing failures separately from a lost connection."""
        failure_type: type[UpdateFailed] = UpdateFailed
        if is_pairing_required(err):
            self._pairing_failures += 1
            if self._pairing_failures == _PAIRING_FAILURE_LIMIT:
                self._report_pairing_issue()
        elif isinstance(err, OSError):
            failure_type = UpdateFailedUnreachable
        detail = str(err) or type(err).__name__
        return failure_type(
            detail,
            translation_domain=DOMAIN,
            translation_key="read_failed",
            translation_placeholders={"error": detail},
        )

    def _mark_peers_unreachable(
        self, origin: PollGroup, failure: UpdateFailedUnreachable
    ) -> None:
        """Invalidate all affected groups before notifying their listeners."""
        # HA handles the origin. Its manual error setter would log an error for each peer.
        peers = [
            peer
            for peer in self.coordinators.values()
            if peer is not origin and peer.last_update_success
        ]
        if peers and not origin.last_update_success:
            _LOGGER.info("%s is unavailable: %s", origin.name, failure)
        for peer in peers:
            peer.last_update_success = False
            peer.last_exception = failure
            # Force an in-flight poll to publish fresh data, even if its values are unchanged.
            peer.data.clear()
        for peer in peers:
            peer.async_update_listeners()

    def _report_pairing_issue(self) -> None:
        """Guide the user to pair on the adapter or proxy they use."""
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._pairing_issue_id,
            config_entry_id=self.config_entry.entry_id,
            is_fixable=False,
            is_persistent=True,
            learn_more_url="https://github.com/sopsy/ha-fumis-air/blob/master/README.md#troubleshooting",
            severity=ir.IssueSeverity.WARNING,
            translation_key="pairing_required",
        )

    async def _async_read_capabilities(self) -> tuple[dict[int, int], str | None]:
        """Read the feature bits and optional firmware in one probe when possible."""
        status = self.catalog["status"]
        required_registers = tuple(
            item.register
            for item in self.catalog.values()
            if item.require_mask is not None
        )
        high, low = self.profile.protocol["firmware_registers"]
        try:
            values = await async_read_startup_registers(
                self.connection, status, (*required_registers, high, low)
            )
        except CONTROLLER_ERRORS as combined_error:
            _LOGGER.debug(
                "Startup read failed; retrying without optional firmware registers: %s",
                combined_error,
            )
            values = await async_read_startup_registers(
                self.connection, status, required_registers
            )
            return values, None
        return values, decode_firmware_version(values[high], values[low])

    async def async_setup(self) -> None:
        """Validate the controller and expose the features supported by this device."""
        try:
            values, version = await self._async_read_capabilities()
        except CONTROLLER_ERRORS as err:
            error_key = "read_failed"
            if is_pairing_required(err):
                self._report_pairing_issue()
                error_key = "pairing_required"
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key=error_key,
                translation_placeholders={"error": str(err)},
            ) from err

        ir.async_delete_issue(self.hass, DOMAIN, self._pairing_issue_id)
        self.catalog = {
            key: item
            for key, item in self.catalog.items()
            if item.require_mask is None
            or values[item.register] & item.require_mask == item.require_mask
        }
        self._startup_values = values
        self.device_info = device_info(self.config_entry, version)

    async def async_initial_refresh(self) -> None:
        """Populate every poll group, reusing registers already read during setup."""
        try:
            await asyncio.gather(
                *(
                    coordinator.async_refresh()
                    for coordinator in self.coordinators.values()
                )
            )
        finally:
            self._startup_values.clear()

    def is_standby(self) -> bool:
        """Return whether the status poll group currently reports standby."""
        status = self.catalog["status"]
        group = self.coordinators[status.update_frequency]
        return (
            group.last_update_success
            and group.data.get(status.register)
            == self.profile.protocol["maintenance"]["standby_status"]
        )

    def room_temperature_range(
        self, item: ControllerEntityMetadata, data: dict[int, int]
    ) -> tuple[int, int] | None:
        """Return sane live temperature limits in register units."""
        mode = self.catalog.get("heat_control_mode")
        if mode is not None and mode.register in item.poll_dependencies:
            heat_mode = validated_raw_value(mode, data.get(mode.register))
            if not heat_mode or not self._has_room_temperature_input(data):
                return None
        minimum, maximum = (
            validated_raw_value(limit := self.catalog[key], data.get(limit.register))
            for key in (
                "minimum_room_temperature_setpoint",
                "maximum_room_temperature_setpoint",
            )
        )
        if minimum is not None and maximum is not None and minimum < maximum:
            return minimum, maximum
        return None

    def _has_room_temperature_input(self, data: dict[int, int]) -> bool:
        channel = self.catalog["room_temperature_input_channel"]
        value = data.get(channel.register)
        return bool(value) and value in (channel.value_map or {})

    def supported_select_options(
        self, item: ControllerEntityMetadata, data: dict[int, int]
    ) -> tuple[int, ...]:
        """Return the option codes currently supported by a select entity."""
        options = item.value_map or {}
        if item.entity_key == "fuel_type":
            count_item = self.catalog["fuel_profile_count"]
            count = data.get(count_item.register)
        elif item.entity_key == "power_level":
            mode_item = self.catalog["heat_control_mode"]
            if validated_raw_value(mode_item, data.get(mode_item.register)) != 0:
                return ()
            count_item = item
            count = (
                data[mode_item.register]
                >> self.profile.protocol["power_level_count_shift"]
            )
        elif (
            item.entity_key == "heat_control_mode"
            and not self._has_room_temperature_input(data)
        ):
            return (0,)
        else:
            return tuple(sorted(options))

        if (count := validated_raw_value(count_item, count)) is None:
            return ()
        minimum, _ = count_item.raw_limits
        return tuple(code for code in sorted(options) if minimum <= code <= count)

    async def async_set_control(
        self, item: ControllerEntityMetadata, value: ControlValue = None
    ) -> None:
        """Run a profile control in one guarded transaction, then refresh."""
        raw_value = requested_word(item, value)
        self._require_write_access(item)
        try:
            if item.action == "actuator_test":
                assert raw_value is not None
                await self._async_handle_actuator_test(item, raw_value)
            else:
                async with self.connection.async_transaction() as client:
                    if item.installer_only:
                        await self._async_require_safe_maintenance(client)
                    writes = await self._async_prepare_writes(client, item, raw_value)
                    for frames in writes:
                        await write_encoded_register(client, *frames)
                    if item.disconnect:
                        await self.connection.async_drop_client()
        except (FumisAirWriteError, *CONTROLLER_ERRORS) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        for coordinator in self.coordinators.values():
            self.config_entry.async_create_task(
                self.hass, coordinator.async_request_refresh()
            )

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
            data = await self.connection.async_read_registers(
                (item.register,), client=client
            )
            live = data[item.register]
            if validated_raw_value(item, live) is None:
                raise invalid_control(
                    "invalid_register_value", register=item.register, value=live
                )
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
            data = await self.connection.async_read_registers(
                (item.register,), client=client
            )
            current = data[item.register]
            if mask is not None:
                return current | mask if value else current & ~mask

            return air_control_word(
                item, value, current, self.profile.protocol["air_control"]
            )

        if item.behavior == "room_temperature":
            data = await self.connection.async_read_registers(
                item.poll_dependencies, client=client
            )
            limits = self.room_temperature_range(item, data)
            if limits is None:
                raise invalid_control("temperature_limits_unavailable")
            if not limits[0] <= value <= limits[1]:
                raise invalid_control("temperature_outside_limits")
            return value
        heat_mode = item.entity_key == "heat_control_mode"
        check_options = (
            item.platform == "select"
            and bool(item.poll_dependencies)
            and not (heat_mode and value == 0)
        )
        registers = item.poll_dependencies if check_options else ()
        if heat_mode:
            power_item = self.catalog["power_level"]
            registers = (*registers, power_item.register)
        if registers:
            data = await self.connection.async_read_registers(registers, client=client)
            if check_options and value not in self.supported_select_options(item, data):
                raise invalid_control("option_unavailable")
            if heat_mode:
                power = validated_raw_value(power_item, data.get(power_item.register))
                return value | (
                    power if power is not None else power_item.raw_limits[0]
                )
        return value

    def _require_write_access(self, item: ControllerEntityMetadata) -> None:
        """Require View and edit access for protected controller entities."""
        access = self.config_entry.options.get(CONF_ADVANCED_CONTROLLER_ACCESS)
        if item.installer_only and access != ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT:
            raise invalid_control("write_access_disabled")

    async def _async_require_safe_maintenance(self, client: BleakClient) -> None:
        """Require standby, no sensor faults, and safe temperatures."""
        maintenance = self.profile.protocol["maintenance"]
        status = self.catalog["status"].register
        sensor_errors = self.catalog[maintenance["sensor_fault_entity"]].register
        temperatures = tuple(
            self.catalog[key] for key in maintenance["temperature_entities"]
        )
        registers = (status, sensor_errors, *(item.register for item in temperatures))
        values = await self.connection.async_read_registers(registers, client=client)
        status_code, fault_code = values[status], values[sensor_errors]
        if status_code != maintenance["standby_status"] or fault_code:
            raise invalid_control(
                "maintenance_requires_standby", status=status_code, fault=fault_code
            )
        minimum = maintenance["temperature_minimum_c"]
        limit = maintenance["temperature_limit_c"]
        for item in temperatures:
            raw_value = validated_raw_value(item, values[item.register])
            if raw_value is None:
                raise invalid_control(
                    "maintenance_temperature_unavailable", register=item.register
                )
            temperature = scale_value(raw_value, item.scale)
            if not minimum <= temperature <= limit:
                raise invalid_control(
                    "maintenance_temperature_outside_limits",
                    register=item.register,
                    temperature=f"{temperature:g}",
                    minimum=minimum,
                    maximum=limit,
                )

    async def _async_handle_actuator_test(
        self, item: ControllerEntityMetadata, channel: int
    ) -> None:
        """Start a timed output test or stop an active or idle output."""
        stop_frames = encode_write(item.write_command, 0)
        if channel == 0:
            if self._actuator_test_lock.locked():
                self._actuator_test_stop.set()
                async with self._actuator_test_lock:
                    return
            async with (
                self._actuator_test_lock,
                self.connection.async_transaction() as client,
            ):
                await write_encoded_register(client, *stop_frames)
                return

        if self._actuator_test_lock.locked():
            raise invalid_control("actuator_test_running")
        async with self._actuator_test_lock:
            await self._async_test_actuator(item, channel, stop_frames)

    async def _async_test_actuator(
        self,
        item: ControllerEntityMetadata,
        channel: int,
        stop_frames: tuple[bytes, bytes],
    ) -> None:
        """Briefly test one output without holding the BLE lock across the sleep."""
        settings = self.profile.protocol["actuator_test"]
        start_frames = encode_write(
            item.write_command,
            (channel << settings["channel_shift"]) | settings["level"],
        )
        status_group = self.coordinators[self.catalog["status"].update_frequency]
        self._actuator_test_stop.clear()
        async with self.connection.async_transaction() as client:
            await self._async_require_safe_maintenance(client)
            await self._async_check_actuator_channel(client, channel)
            await write_encoded_register(client, *start_frames)
        self.active_actuator_channel = channel
        status_group.async_update_listeners()
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(settings["duration_seconds"]):
                    await self._actuator_test_stop.wait()
        finally:
            self.active_actuator_channel = 0
            status_group.async_update_listeners()
            cleanup = asyncio.create_task(self._async_end_actuator_test(stop_frames))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise

    async def _async_check_actuator_channel(
        self, client: BleakClient, channel: int
    ) -> None:
        """Verify there are no motor/control faults and I/O channels are outputs."""
        faults = tuple(
            self.catalog[key].register for key in ("motor_error", "control_error")
        )
        role = (
            self.catalog[f"input_{channel}_configuration"].register
            if f"io_{channel}_mode" in self.catalog
            else None
        )
        registers = faults if role is None else (*faults, role)
        data = await self.connection.async_read_registers(registers, client=client)
        for register in faults:
            if (fault := data[register]) != 0:
                raise invalid_control("device_fault", register=register, fault=fault)
        if role is not None and data[role] != self.profile.protocol["output_mode"]:
            raise invalid_control(
                "actuator_channel_not_output", channel=channel, mode=data[role]
            )

    async def _async_end_actuator_test(
        self,
        frames: tuple[bytes, bytes],
    ) -> None:
        """Stop on the active link; if that fails, retry once on a fresh link."""
        try:
            async with self.connection.async_transaction() as client:
                await write_encoded_register(client, *frames)
        except CONTROLLER_ERRORS:
            pass
        else:
            return

        try:
            async with self.connection.async_transaction() as client:
                await write_encoded_register(client, *frames)
        except CONTROLLER_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="actuator_test_stop_failed",
                translation_placeholders={"error": str(err)},
            ) from err
