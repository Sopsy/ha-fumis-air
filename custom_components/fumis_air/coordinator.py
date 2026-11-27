"""Polling and command coordination for supported fireplace controllers."""

import asyncio
from collections.abc import Iterable, Mapping
from contextlib import suppress
from datetime import timedelta
from functools import partial
from itertools import chain
import logging
import math
from typing import TYPE_CHECKING

from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_register_callback,
    async_track_unavailable,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import issue_registry as ir, translation
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)

from .ble import (
    CONTROLLER_ERRORS,
    FumisAirServiceError,
    FumisAirUnavailableError,
    RegisterConnection,
    async_connect,
    error_detail,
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
    read_registers,
    write_encoded_register,
)

if TYPE_CHECKING:
    from bleak import BleakClient

    from . import FumisAirConfigEntry

POLL_INTERVALS = {"medium": 30, "fast": 1, "slow": 300}
_POLL_RETRIES = 2
_POLL_RETRY_DELAY_SECONDS = 1
_REFRESH_COOLDOWN_SECONDS = 1
_PAIRING_FAILURE_LIMIT = 2
_LOGGER = logging.getLogger(__name__)


class PollGroup(DataUpdateCoordinator[dict[int, int]]):
    """One polling schedule that a peer's link loss can mark unreachable."""

    _polling = False
    _republish = False
    _read_back: dict[int, int]

    @property
    def registers(self) -> set[int]:
        """Return the registers that this group's entities subscribe to."""
        return set(chain.from_iterable(self.async_contexts()))

    @property
    def hidden_by_link_loss(self) -> bool:
        """Return whether this group or a peer last reported a lost link."""
        return not self.last_update_success and isinstance(
            self.last_exception, UpdateFailedUnreachable
        )

    async def _async_update_data(self) -> dict[int, int]:
        """Track a running poll and whether a peer invalidates it meanwhile."""
        self._republish = False
        self._read_back = {}
        self._polling = True
        try:
            data = await super()._async_update_data()
        finally:
            self._polling = False
        # A write during the poll can postdate the batches that were read before it.
        return data | self._read_back

    @callback
    def async_set_read_back(self, values: Mapping[int, int]) -> None:
        """Publish the subscribed registers read back after a write."""
        values = {
            register: values[register] for register in self.registers & values.keys()
        }
        if not values:
            return
        if self._polling:
            self._read_back.update(values)
        # A failed group waits for a full poll rather than showing old readings.
        if self.last_update_success:
            self.async_set_updated_data(self.data | values)

    async def async_recover(self) -> None:
        """Poll after a link loss, unless a running poll will publish fresh data."""
        if self.hidden_by_link_loss and not self._polling:
            await self.async_refresh()

    @callback
    def mark_unreachable(self, failure: UpdateFailedUnreachable) -> None:
        """Record a shared link loss, logged like the group's own outage."""
        self.logger.info("%s is unavailable: %s", self.name, failure)
        self.last_update_success = False
        self.last_exception = failure
        self._republish = True

    @callback
    def _async_refresh_finished(self) -> None:
        """Publish a poll that succeeded after a peer marked it unreachable."""
        # Home Assistant compares against the state from before the poll started,
        # so it would not notify listeners when the values did not change.
        if self._republish and self.last_update_success:
            self._republish = False
            self.async_update_listeners()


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
        self._controller_missing = False
        self.coordinators: dict[str, PollGroup] = {}
        for frequency, interval in POLL_INTERVALS.items():
            group = PollGroup(
                hass,
                logger=_LOGGER,
                config_entry=config_entry,
                name=f"{config_entry.title} {frequency}",
                update_method=partial(self._async_update_scheduled_data, frequency),
                update_interval=timedelta(seconds=interval),
                # Writes come at user pace, so show a second quick change promptly.
                request_refresh_debouncer=Debouncer(
                    hass, _LOGGER, cooldown=_REFRESH_COOLDOWN_SECONDS, immediate=True
                ),
                always_update=False,
            )
            group.data = {}
            self.coordinators[frequency] = group

    async def _async_update_scheduled_data(self, frequency: str) -> dict[int, int]:
        """Poll the registers subscribed by entities on one refresh schedule."""
        group = self.coordinators[frequency]
        registers = tuple(chain.from_iterable(group.async_contexts()))
        if not registers:
            # No entity reads this group, so there is no link state to report.
            return {}
        try:
            values = await self._async_read_scheduled_registers(registers)
        except CONTROLLER_ERRORS as err:
            failure = self._poll_failure(err, frequency)
            if isinstance(failure, UpdateFailedUnreachable):
                self._mark_peers_unreachable(group, failure)
            elif group.hidden_by_link_loss:
                _LOGGER.error("Error fetching %s data: %s", group.name, failure)
            raise failure from err

        if self._pairing_failures:
            self._pairing_failures = 0
            ir.async_delete_issue(self.hass, DOMAIN, self._pairing_issue_id)
        self._recover_peers(group)
        return values

    async def _async_read_scheduled_registers(
        self, registers: tuple[int, ...]
    ) -> dict[int, int]:
        """Retry a failed transient poll before changing availability."""
        read = partial(
            self.connection.async_read_registers, registers, defer_reconnect=True
        )
        for _ in range(_POLL_RETRIES):
            try:
                return await read()
            except CONTROLLER_ERRORS as err:
                if not is_retryable_controller_error(err):
                    raise
                await asyncio.sleep(_POLL_RETRY_DELAY_SECONDS)
        return await read()

    def _poll_failure(self, err: Exception, frequency: str) -> UpdateFailed:
        """Report persistent pairing failures separately from a lost connection."""
        failure_type: type[UpdateFailed] = UpdateFailed
        if is_pairing_required(err):
            self._pairing_failures += 1
            if self._pairing_failures == _PAIRING_FAILURE_LIMIT:
                self._report_pairing_issue()
        elif isinstance(err, OSError):
            failure_type = UpdateFailedUnreachable
        detail = error_detail(err)
        # After a failed connection attempt, poll again once the wait is over.
        delay = self.connection.reconnect_delay
        return failure_type(
            detail,
            retry_after=math.ceil(delay) if delay > POLL_INTERVALS[frequency] else None,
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
            if peer is not origin
            and peer.last_update_success
            and any(peer.async_contexts())
        ]
        if peers and not origin.last_update_success:
            _LOGGER.info("%s is unavailable: %s", origin.name, failure)
        for peer in peers:
            peer.mark_unreachable(failure)
        for peer in peers:
            peer.async_update_listeners()

    def _recover_peers(self, origin: PollGroup) -> None:
        """Poll groups hidden by a link loss now, rather than on their own schedule."""
        for peer in self.coordinators.values():
            if peer is not origin and peer.hidden_by_link_loss:
                # Start after the origin publishes its result, so it is not re-polled.
                self.config_entry.async_create_task(
                    self.hass, peer.async_recover(), eager_start=False
                )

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
            # Only a GATT or frame error would repeat on the same request. A second
            # read cannot fix a missing link, service or pairing, and would only wait.
            if (
                isinstance(
                    combined_error, (FumisAirServiceError, FumisAirUnavailableError)
                )
                or is_pairing_required(combined_error)
                or is_retryable_controller_error(combined_error)
            ):
                raise
            _LOGGER.debug(
                "Startup read failed; retrying without optional firmware registers: %s",
                error_detail(combined_error),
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
                translation_placeholders={"error": error_detail(err)},
            ) from err

        ir.async_delete_issue(self.hass, DOMAIN, self._pairing_issue_id)
        self.catalog = {
            key: item
            for key, item in self.catalog.items()
            if item.require_mask is None
            or values[item.register] & item.require_mask == item.require_mask
        }
        self.device_info = device_info(self.config_entry, version)

    @callback
    def async_track_advertisements(self) -> None:
        """Watch for the controller to advertise again after going missing."""
        address = entry_address(self.config_entry).upper()
        self.config_entry.async_on_unload(
            async_track_unavailable(self.hass, self._async_controller_missing, address)
        )
        self.config_entry.async_on_unload(
            async_register_callback(
                self.hass,
                self._async_controller_advertised,
                BluetoothCallbackMatcher(address=address, connectable=True),
                BluetoothScanningMode.PASSIVE,
            )
        )

    @callback
    def _async_controller_missing(self, _: BluetoothServiceInfoBleak) -> None:
        self._controller_missing = True

    @callback
    def _async_controller_advertised(
        self, _: BluetoothServiceInfoBleak, __: BluetoothChange
    ) -> None:
        """Reconnect at once when Home Assistant sees the controller again."""
        # Only a return counts, so changing advertisements cannot defeat the wait.
        if not self._controller_missing:
            return
        self._controller_missing = False
        self.connection.allow_reconnect()
        status_group = self.coordinators[self.catalog["status"].update_frequency]
        self.config_entry.async_create_task(self.hass, status_group.async_recover())

    async def async_initial_refresh(self) -> None:
        """Populate every poll group once its entities have subscribed."""
        await asyncio.gather(
            *(group.async_refresh() for group in self.coordinators.values())
        )

    async def async_shutdown(self) -> None:
        """Stop a running actuator test before closing the controller connection."""
        self._actuator_test_stop.set()
        async with self._actuator_test_lock:
            await self.connection.async_shutdown()

    def is_standby(self) -> bool:
        """Return whether the status poll group currently reports standby."""
        status = self.catalog["status"]
        group = self.coordinators[status.update_frequency]
        return (
            group.last_update_success
            and group.data.get(status.register)
            == self.profile.protocol["maintenance"]["standby_status"]
        )

    def _live_value(self, key: str, data: Mapping[int, int]) -> int | None:
        """Return a catalog entity's validated reading from poll or command data."""
        item = self.catalog[key]
        return validated_raw_value(item, data.get(item.register))

    def room_temperature_range(
        self, item: ControllerEntityMetadata, data: Mapping[int, int]
    ) -> tuple[int, int] | None:
        """Return sane live temperature limits in register units."""
        mode = self.catalog.get("heat_control_mode")
        if mode is not None and mode.register in item.poll_dependencies:
            heat_mode = self._live_value(mode.entity_key, data)
            if not heat_mode or not self._has_room_temperature_input(data):
                return None
        minimum = self._live_value("minimum_room_temperature_setpoint", data)
        maximum = self._live_value("maximum_room_temperature_setpoint", data)
        if minimum is not None and maximum is not None and minimum < maximum:
            return minimum, maximum
        return None

    def _has_room_temperature_input(self, data: Mapping[int, int]) -> bool:
        channel = self.catalog["room_temperature_input_channel"]
        value = data.get(channel.register)
        return bool(value) and value in (channel.value_map or {})

    def supported_select_options(
        self, item: ControllerEntityMetadata, data: Mapping[int, int]
    ) -> tuple[int, ...]:
        """Return the option codes currently supported by a select entity."""
        options = item.value_map or {}
        if item.entity_key == "fuel_type":
            count_item = self.catalog["fuel_profile_count"]
            count = data.get(count_item.register)
        elif item.entity_key == "power_level":
            if self._live_value("heat_control_mode", data) != 0:
                return ()
            count_item = item
            count = (
                data[self.catalog["heat_control_mode"].register]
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
        read_back: dict[int, int] = {}
        sent = False
        try:
            if item.action == "actuator_test":
                assert raw_value is not None
                await self._async_handle_actuator_test(item, raw_value)
            else:
                async with self.connection.async_transaction() as client:
                    if item.installer_only:
                        await self._async_require_safe_maintenance(
                            client,
                            check_temperature=not item.skip_maintenance_temperature_check,
                        )
                    writes = await self._async_prepare_writes(client, item, raw_value)
                    for frames in writes:
                        await write_encoded_register(client, *frames)
                    sent = True
                    if item.disconnect:
                        await self.connection.async_drop_client()
                    elif registers := self._read_back_registers(item):
                        # Show the result before the action returns, or the
                        # frontend reverts its optimistic state meanwhile.
                        read_back = await read_registers(client, registers)
        except (FumisAirWriteError, *CONTROLLER_ERRORS) as err:
            if not sent:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="write_failed",
                    translation_placeholders={"error": error_detail(err)},
                ) from err
            _LOGGER.debug(
                "Could not read back %s after writing it: %s",
                item.entity_key,
                error_detail(err),
            )
        for group in self.coordinators.values():
            group.async_set_read_back(read_back)
        for frequency, group in self.coordinators.items():
            # Writes can change other readings too, such as advice and air values.
            # The 1-second group polls them again anyway.
            if POLL_INTERVALS[frequency] > POLL_INTERVALS["fast"]:
                self.config_entry.async_create_task(
                    self.hass, group.async_request_refresh()
                )

    def _read_back_registers(self, item: ControllerEntityMetadata) -> set[int]:
        """Return the written registers that an enabled entity reads."""
        written = (
            {register for register, _ in item.commands}
            if item.commands
            else {item.register, item.write_command}
        )
        return written.intersection(
            chain.from_iterable(group.registers for group in self.coordinators.values())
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
            data = await read_registers(client, (item.register,))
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
            data = await read_registers(client, (item.register,))
            current = data[item.register]
            if mask is not None:
                return current | mask if value else current & ~mask

            return air_control_word(
                item, value, current, self.profile.protocol["air_control"]
            )

        if item.behavior == "room_temperature":
            data = await read_registers(client, item.poll_dependencies)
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
            data = await read_registers(client, registers)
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

    async def _async_require_safe_maintenance(
        self, client: BleakClient, *, check_temperature: bool = True
    ) -> None:
        """Require standby, no sensor faults, and safe temperatures by default."""
        maintenance = self.profile.protocol["maintenance"]
        status = self.catalog["status"].register
        sensor_errors = self.catalog[maintenance["sensor_fault_entity"]].register
        temperatures = (
            tuple(self.catalog[key] for key in maintenance["temperature_entities"])
            if check_temperature
            else ()
        )
        registers = (status, sensor_errors, *(item.register for item in temperatures))
        values = await read_registers(client, registers)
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
                    "maintenance_temperature_unavailable",
                    sensor_name=await self._async_sensor_name(item),
                )
            temperature = scale_value(raw_value, item.scale)
            if not minimum <= temperature <= limit:
                raise invalid_control(
                    "maintenance_temperature_outside_limits",
                    sensor_name=await self._async_sensor_name(item),
                    temperature=f"{temperature:g}",
                    minimum=minimum,
                    maximum=limit,
                )

    async def _async_sensor_name(self, item: ControllerEntityMetadata) -> str:
        """Resolve the catalog entity's display label without a registry lookup."""
        strings = await translation.async_get_translations(
            self.hass, self.hass.config.language, "entity", {DOMAIN}
        )
        key = f"component.{DOMAIN}.entity.{item.platform}.{item.entity_key}.name"
        return strings.get(key, item.entity_key.replace("_", " ").capitalize())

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
        data = await read_registers(client, registers)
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
        for _ in range(2):
            try:
                async with self.connection.async_transaction() as client:
                    await write_encoded_register(client, *frames)
            except CONTROLLER_ERRORS as err:
                error = err
            else:
                return
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="actuator_test_stop_failed",
            translation_placeholders={"error": error_detail(error)},
        ) from error
