"""Polling and command coordination for supported fireplace controllers."""

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import math
from time import monotonic
from typing import TYPE_CHECKING

from bleak.exc import BleakCharacteristicNotFoundError
from bleak_retry_connector import close_stale_connections_by_address

from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothCallbackReplay,
    BluetoothChange,
    BluetoothReachabilityIntent,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
    async_address_reachability_diagnostics,
    async_ble_device_from_address,
    async_process_advertisements,
    async_register_callback,
    async_track_unavailable,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)

from .ble import (
    CONTROLLER_ERRORS,
    FumisAirPairingError,
    FumisAirServiceError,
    FumisAirUnavailableError,
    RegisterConnection,
    RegisterLink,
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
from .controls import (
    ActuatorTestController,
    ControlValue,
    async_validate_safe_maintenance,
    control_read_registers,
    invalid_control,
    maintenance_registers,
    prepare_writes,
    requested_word,
    room_temperature_range,
    supported_select_options,
)
from .identity import bluetooth_address, device_info
from .parameters import ControllerEntityMetadata, ControllerProfile, Frequency
from .protocol import (
    REGISTER_SETTLE_SECONDS,
    WORDS_PER_REQUEST,
    FumisAirWriteError,
    PackedReadBatch,
    decode_firmware_version,
    packed_read_batches,
)

if TYPE_CHECKING:
    from . import FumisAirConfigEntry

POLL_INTERVALS: dict[Frequency, int] = {"fast": 1, "medium": 30, "slow": 300}
_POLL_DUE_TOLERANCE_SECONDS = 0.5
_POLL_RETRIES = 2
_POLL_RETRY_DELAY_SECONDS = 1
_REFRESH_COOLDOWN_SECONDS = 1
_PAIRING_FAILURE_LIMIT = 2
_STARTUP_ADVERTISEMENT_WAIT_SECONDS = 5
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RegisterSubscription:
    """One listener's polling tier and register dependencies."""

    frequency: Frequency
    registers: tuple[int, ...]
    always_notify: bool = False


def create_register_connection(
    hass: HomeAssistant,
    address: str,
    *,
    settle_seconds: float = REGISTER_SETTLE_SECONDS,
) -> RegisterConnection:
    """Create a connection that resolves the controller's current Bluetooth adapter."""
    address = address.upper()

    async def _async_connect() -> RegisterLink:
        ble_device = async_ble_device_from_address(hass, address, connectable=True)
        if ble_device is None:
            raise FumisAirUnavailableError(
                async_address_reachability_diagnostics(
                    hass, address, BluetoothReachabilityIntent.CONNECTION
                )
            )
        return await async_connect(ble_device, address)

    return RegisterConnection(_async_connect, settle_seconds=settle_seconds)


async def async_read_startup_registers(
    connection: RegisterConnection,
    status: ControllerEntityMetadata,
    extra_registers: Iterable[int] = (),
    *,
    settle_seconds: float | None = None,
) -> dict[int, int]:
    """Read the controller status and ensure the selected profile recognizes it."""
    values = await connection.async_read_registers(
        (status.register, *extra_registers), settle_seconds=settle_seconds
    )
    current_status = values[status.register]
    if current_status not in (status.value_map or {}):
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_controller_status",
            translation_placeholders={"status": str(current_status)},
        )
    return values


class FumisAirCoordinator(DataUpdateCoordinator[dict[int, int]]):
    """Serialize tiered BLE polling and commands over one retained connection."""

    config_entry: FumisAirConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: FumisAirConfigEntry,
        profile: ControllerProfile,
    ) -> None:
        """Initialize the connection and tiered polling state."""
        super().__init__(
            hass,
            logger=_LOGGER,
            config_entry=config_entry,
            name=config_entry.title,
            update_interval=timedelta(seconds=POLL_INTERVALS["fast"]),
            # Writes come at user pace, so show a second quick change promptly.
            request_refresh_debouncer=Debouncer(
                hass,
                _LOGGER,
                cooldown=_REFRESH_COOLDOWN_SECONDS,
                immediate=True,
                background=True,
            ),
            always_update=True,
        )
        self.data = {}
        self.update_count = 0
        self.device_info: DeviceInfo | None = None
        self.connection = create_register_connection(
            hass,
            bluetooth_address(config_entry),
            settle_seconds=profile.protocol["register_settle_seconds"],
        )
        self.profile = profile
        self.catalog = profile.entities
        self._status_register = profile.entities["status"].register
        self._standby_status = profile.protocol["maintenance"]["standby_status"]
        self._pairing_failures = 0
        self._pairing_issue_id = f"pairing_required_{config_entry.entry_id}"
        self._actuator_test = ActuatorTestController(self)
        self._controller_missing = False
        self._recovery_pending = False
        self._scheduled_refresh = False
        self._interval_relaxed = False
        self._next_poll: dict[Frequency, float] = dict.fromkeys(POLL_INTERVALS, 0.0)
        self._dirty_tiers: set[Frequency] = set()
        self._in_flight = False
        self._read_back: dict[int, int] | None = None
        self._changed_registers: Sequence[int] | None = None
        self._polled_always_registers: tuple[int, ...] = ()
        self._last_notified_success = True
        self._subscriptions_dirty = True
        self._subscriptions_removed = False
        self._has_register_subscriptions = False
        self._active_tiers: tuple[Frequency, ...] = ()
        self._always_tiers: frozenset[Frequency] = frozenset()
        self._tier_registers: dict[Frequency, tuple[int, ...]] = {
            "fast": (),
            "medium": (),
            "slow": (),
        }
        self._due_batches_cache: dict[
            tuple[Frequency, ...], tuple[PackedReadBatch, ...]
        ] = {}
        self._all_registers: frozenset[int] = frozenset()
        self._register_listeners: dict[int, list[CALLBACK_TYPE]] = {}
        self._always_notify_listeners: dict[int, list[CALLBACK_TYPE]] = {}
        self._wildcard_listeners: list[CALLBACK_TYPE] = []

    @property
    def active_actuator_channel(self) -> int:
        """Return the currently energized actuator-test channel, or 0 if idle."""
        return self._actuator_test.active_channel

    @callback
    def async_mark_tier_due(self, frequency: Frequency) -> None:
        """Force a polling tier to run on the next refresh."""
        self._next_poll[frequency] = 0.0
        self._dirty_tiers.add(frequency)

    @callback
    def async_notify_status(self) -> None:
        """Notify listeners subscribed to the controller status register."""
        self._async_notify_registers((self._status_register,))

    @callback
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: object = None
    ) -> Callable[[], None]:
        """Track subscribed registers and adjust the polling interval."""
        if self._subscriptions_removed:
            self._ensure_subscriptions()
        self._subscriptions_dirty = True
        needs_refresh = False
        reschedule = False
        if isinstance(context, RegisterSubscription):
            missing = any(register not in self.data for register in context.registers)
            if missing:
                self.async_mark_tier_due(context.frequency)
            if self.update_interval is not None:
                interval = timedelta(seconds=POLL_INTERVALS[context.frequency])
                if (
                    not self._has_register_subscriptions
                    or interval < self.update_interval
                ):
                    reschedule = (
                        self.last_update_success
                        and bool(self._listeners)
                        and interval < self.update_interval
                    )
                    self.update_interval = interval
                    self._interval_relaxed = False
                if (
                    missing
                    and self.last_update_success
                    and not self.config_entry.pref_disable_polling
                    and self.update_interval > timedelta(seconds=POLL_INTERVALS["fast"])
                ):
                    needs_refresh = True
            self._has_register_subscriptions = True
        remove = super().async_add_listener(update_callback, context)
        if needs_refresh and self.config_entry.state is ConfigEntryState.LOADED:
            self.config_entry.async_create_background_task(
                self.hass,
                self.async_request_refresh(),
                f"{self.name} refresh new entity",
            )
        elif reschedule:
            self._schedule_refresh()

        @callback
        def _remove() -> None:
            remove()
            self._subscriptions_dirty = True
            self._subscriptions_removed = True

        return _remove

    def _ensure_subscriptions(self) -> None:
        """Rebuild cached tier registers and register-to-listener maps when dirty."""
        if not self._subscriptions_dirty:
            return
        tiers: dict[Frequency, set[int]] = {
            "fast": set(),
            "medium": set(),
            "slow": set(),
        }
        by_register: dict[int, list[CALLBACK_TYPE]] = {}
        always_by_register: dict[int, list[CALLBACK_TYPE]] = {}
        wildcards: list[CALLBACK_TYPE] = []
        for update_callback, context in self._listeners.values():
            if isinstance(context, RegisterSubscription):
                tiers[context.frequency].update(context.registers)
                for register in context.registers:
                    by_register.setdefault(register, []).append(update_callback)
                    if context.always_notify:
                        always_by_register.setdefault(register, []).append(
                            update_callback
                        )
            else:
                wildcards.append(update_callback)
        self._tier_registers = {
            frequency: tuple(sorted(registers))
            for frequency, registers in tiers.items()
        }
        self._active_tiers = tuple(
            frequency
            for frequency, registers in self._tier_registers.items()
            if registers
        )
        self._has_register_subscriptions = bool(self._active_tiers)
        self._always_tiers = (
            frozenset(
                frequency
                for frequency, registers in self._tier_registers.items()
                if any(register in always_by_register for register in registers)
            )
            if always_by_register
            else frozenset()
        )
        self._due_batches_cache.clear()
        self._all_registers = frozenset(by_register)
        if stale := self.data.keys() - self._all_registers:
            for register in stale:
                del self.data[register]
        self._register_listeners = by_register
        self._always_notify_listeners = always_by_register
        self._wildcard_listeners = wildcards
        self._subscriptions_dirty = False
        self._subscriptions_removed = False
        if self.update_interval is not None:
            new_interval = timedelta(
                seconds=POLL_INTERVALS[self._active_tiers[0]]
                if self._active_tiers
                else POLL_INTERVALS["slow"]
            )
            if new_interval > self.update_interval:
                self._interval_relaxed = True
            self.update_interval = new_interval

    @callback
    def _async_notify_registers(
        self,
        changed: Iterable[int],
        polled_always: Iterable[int] = (),
    ) -> None:
        """Invoke only listeners subscribed to changed or always-notified registers."""
        self._ensure_subscriptions()
        callbacks = list(self._wildcard_listeners)
        for register in changed:
            if listeners := self._register_listeners.get(register):
                callbacks.extend(listeners)
        for register in polled_always:
            if listeners := self._always_notify_listeners.get(register):
                callbacks.extend(listeners)
        if len(callbacks) > 1:
            callbacks = list(dict.fromkeys(callbacks))
        for update_callback in callbacks:
            try:
                update_callback()
            except Exception:
                self.logger.exception(
                    "Unexpected error updating listener %s for %s",
                    id(update_callback),
                    self.name,
                )

    @callback
    def async_update_listeners(self) -> None:
        """Notify only listeners affected by changed registers or availability."""
        self.update_count += 1
        availability_changed = self.last_update_success != self._last_notified_success
        self._last_notified_success = self.last_update_success
        changed = self._changed_registers
        polled_always = self._polled_always_registers
        self._changed_registers = None
        self._polled_always_registers = ()
        if availability_changed or changed is None:
            super().async_update_listeners()
        elif changed or polled_always:
            self._async_notify_registers(changed, polled_always)

    @callback
    def _async_apply_read_back(self, values: Mapping[int, int]) -> None:
        """Publish subscribed registers read back after a write."""
        self._ensure_subscriptions()
        subscribed = {
            register: values[register]
            for register in self._all_registers & values.keys()
        }
        if not subscribed:
            return
        if self._in_flight:
            self._read_back = (
                subscribed if self._read_back is None else self._read_back | subscribed
            )
        # Wait for a full poll after an outage rather than showing stale peers.
        if self.last_update_success and (
            changed := tuple(
                register
                for register, value in subscribed.items()
                if self.data.get(register) != value
            )
        ):
            self.data.update(subscribed)
            self.update_count += 1
            self._async_notify_registers(changed)

    def _batches_for_tiers(
        self, due_tiers: tuple[Frequency, ...]
    ) -> tuple[PackedReadBatch, ...]:
        """Return cached pre-packed read frames for a tuple of due tiers."""
        if (batches := self._due_batches_cache.get(due_tiers)) is not None:
            return batches
        if len(due_tiers) == 1:
            registers: Iterable[int] = self._tier_registers[due_tiers[0]]
        else:
            registers = {
                register
                for frequency in due_tiers
                for register in self._tier_registers[frequency]
            }
        batches = packed_read_batches(registers)
        self._due_batches_cache[due_tiers] = batches
        return batches

    async def _handle_refresh_interval(self, _now: datetime | None = None) -> None:
        """Mark interval-triggered ticks so relaxed intervals skip premature polls."""
        self._scheduled_refresh = True
        try:
            await super()._handle_refresh_interval(_now)
        finally:
            self._scheduled_refresh = False

    async def _async_update_data(self) -> dict[int, int]:
        """Poll due tiers in one coalesced read and preserve mid-poll read-backs."""
        self._ensure_subscriptions()
        active_tiers = self._active_tiers
        if not active_tiers:
            self._changed_registers = ()
            self._polled_always_registers = ()
            return self.data

        now = monotonic()
        if not self.last_update_success:
            due_tiers = active_tiers
        else:
            cutoff = now + _POLL_DUE_TOLERANCE_SECONDS
            due_tiers = tuple(
                frequency
                for frequency in active_tiers
                if cutoff >= self._next_poll[frequency]
            )
            if not due_tiers:
                if self._scheduled_refresh and self._interval_relaxed:
                    self._interval_relaxed = False
                    self._changed_registers = ()
                    self._polled_always_registers = ()
                    return self.data
                due_tiers = (active_tiers[0],)
        self._interval_relaxed = False

        batches = self._batches_for_tiers(due_tiers)
        if self._dirty_tiers:
            self._dirty_tiers.difference_update(due_tiers)
        self._in_flight = True
        self._read_back = None
        self._recovery_pending = False
        try:
            polled = await self._async_read_scheduled_registers(batches)
        except CONTROLLER_ERRORS as err:
            self._changed_registers = None
            self._polled_always_registers = ()
            recover = self._recovery_pending and (
                isinstance(err, OSError) or is_pairing_required(err)
            )
            if recover:
                self.connection.allow_reconnect()
            failure = self._poll_failure(err)
            if recover:
                self._schedule_recovery_refresh()
            raise failure from err
        finally:
            read_back = self._read_back
            self._in_flight = False
            self._read_back = None
            self._recovery_pending = False

        # Align to poll start unless the fetch spanned multiple seconds, because
        # HA schedules from int(loop.time()) + _microsecond (up to 1 s earlier).
        anchor = max(now, monotonic() - 1.0)
        dirty = self._dirty_tiers
        for frequency in due_tiers:
            if not dirty or frequency not in dirty:
                self._next_poll[frequency] = anchor + POLL_INTERVALS[frequency]

        if self._pairing_failures:
            self._pairing_failures = 0
            ir.async_delete_issue(self.hass, DOMAIN, self._pairing_issue_id)

        if read_back:
            polled = polled | read_back

        if self._subscriptions_dirty:
            self._ensure_subscriptions()
            polled = {
                register: value
                for register, value in polled.items()
                if register in self._all_registers
            }

        if self._always_tiers and any(
            frequency in self._always_tiers for frequency in due_tiers
        ):
            self._polled_always_registers = tuple(
                register
                for register in self._always_notify_listeners
                if register in polled
            )
        else:
            self._polled_always_registers = ()

        current = self.data
        changed: list[int] | None = None
        for register, value in polled.items():
            if current.get(register) != value:
                if changed is None:
                    changed = [register]
                else:
                    changed.append(register)
                current[register] = value
        self._changed_registers = () if changed is None else changed
        return current

    async def _async_read_scheduled_registers(
        self, batches: tuple[PackedReadBatch, ...]
    ) -> dict[int, int]:
        """Retry a failed transient poll, keeping any completed batches."""
        values: dict[int, int] | None = None if len(batches) == 1 else {}
        remaining = batches
        for _ in range(_POLL_RETRIES):
            try:
                return await self.connection.async_read_batches(
                    remaining, defer_reconnect=True, out=values
                )
            except CONTROLLER_ERRORS as err:
                if not is_retryable_controller_error(err):
                    raise
                if values:
                    remaining = tuple(
                        item for item in remaining if item[0][0] not in values
                    )
                await asyncio.sleep(_POLL_RETRY_DELAY_SECONDS)
        try:
            return await self.connection.async_read_batches(
                remaining, defer_reconnect=True, out=values
            )
        except CONTROLLER_ERRORS as err:
            if is_retryable_controller_error(err):
                self.connection.record_backoff()
            raise

    def _poll_failure(self, err: Exception) -> UpdateFailed:
        """Report persistent pairing failures separately from a lost connection."""
        failure_type: type[UpdateFailed] = UpdateFailed
        if is_pairing_required(err):
            if not (isinstance(err, FumisAirPairingError) and err.deferred):
                self._pairing_failures += 1
                if self._pairing_failures == _PAIRING_FAILURE_LIMIT:
                    self._report_pairing_issue()
        elif isinstance(err, OSError):
            failure_type = UpdateFailedUnreachable
        detail = error_detail(err)
        delay = self.connection.reconnect_delay
        interval = self.update_interval.total_seconds() if self.update_interval else 0.0
        return failure_type(
            retry_after=math.ceil(delay) if delay > interval else None,
            translation_domain=DOMAIN,
            translation_key="read_failed",
            translation_placeholders={"error": detail},
        )

    def _needs_recovery(self) -> bool:
        """Return whether a failed poll should retry immediately on re-advertisement."""
        if self.last_update_success or self.last_exception is None:
            return False
        if isinstance(self.last_exception, UpdateFailedUnreachable):
            return True
        cause = self.last_exception.__cause__
        return isinstance(cause, Exception) and is_pairing_required(cause)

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
            dict.fromkeys(
                item.require_register
                for item in self.catalog.values()
                if item.require_register is not None
            )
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
                    combined_error,
                    (
                        BleakCharacteristicNotFoundError,
                        FumisAirServiceError,
                        FumisAirUnavailableError,
                    ),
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
        address = bluetooth_address(self.config_entry)
        await close_stale_connections_by_address(address)
        if async_ble_device_from_address(self.hass, address, connectable=True) is None:
            with suppress(TimeoutError):
                await async_process_advertisements(
                    self.hass,
                    lambda _: True,
                    BluetoothCallbackMatcher(address=address, connectable=True),
                    BluetoothScanningMode.PASSIVE,
                    _STARTUP_ADVERTISEMENT_WAIT_SECONDS,
                )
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
            or (
                item.require_register is not None
                and values[item.require_register] & item.require_mask
                == item.require_mask
            )
        }
        self.device_info = device_info(self.config_entry, version)

    @callback
    def async_track_advertisements(self) -> None:
        """Watch for the controller to advertise again after going missing."""
        address = bluetooth_address(self.config_entry)
        self.config_entry.async_on_unload(
            async_track_unavailable(self.hass, self._async_controller_missing, address)
        )
        self.config_entry.async_on_unload(
            async_register_callback(
                self.hass,
                self._async_controller_advertised,
                BluetoothCallbackMatcher(address=address, connectable=True),
                BluetoothScanningMode.PASSIVE,
                replay=BluetoothCallbackReplay.DISABLED,
            )
        )

    @callback
    def _async_controller_missing(self, _: BluetoothServiceInfoBleak) -> None:
        self._controller_missing = True

    @callback
    def _schedule_recovery_refresh(self) -> None:
        self.config_entry.async_create_background_task(
            self.hass,
            self.async_refresh(),
            f"{self.name} recover",
        )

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
        if self._in_flight:
            self._recovery_pending = True
        elif self._needs_recovery():
            self._schedule_recovery_refresh()

    async def async_shutdown(self) -> None:
        """Stop polling and any running actuator test before closing the connection."""
        await super().async_shutdown()
        await self._actuator_test.async_shutdown()
        await self.connection.async_shutdown()

    def is_standby(self) -> bool:
        """Return whether the controller currently reports standby."""
        return (
            self.last_update_success
            and self.data.get(self._status_register) == self._standby_status
        )

    def room_temperature_range(
        self, item: ControllerEntityMetadata, data: Mapping[int, int]
    ) -> tuple[int, int] | None:
        """Return sane live temperature limits in register units."""
        return room_temperature_range(self.catalog, item, data)

    def supported_select_options(
        self, item: ControllerEntityMetadata, data: Mapping[int, int]
    ) -> tuple[int, ...]:
        """Return the option codes currently supported by a select entity."""
        return supported_select_options(self.catalog, self.profile.protocol, item, data)

    async def async_set_control(
        self, item: ControllerEntityMetadata, value: ControlValue = None
    ) -> None:
        """Run a profile control in one guarded transaction, then refresh."""
        raw_value = requested_word(item, value)
        self._require_write_access(item)
        read_back: dict[int, int] = {}
        sent = False
        read_back_failed = False
        try:
            if item.action == "actuator_test":
                assert raw_value is not None
                try:
                    await self._actuator_test.async_handle(item, raw_value)
                except HomeAssistantError as err:
                    if err.translation_key == "actuator_test_stop_failed":
                        self._schedule_post_write_refresh(item, include_self=False)
                    raise
            else:
                check_temperature = not item.skip_maintenance_temperature_check
                pre_read = (
                    *(
                        maintenance_registers(
                            self.catalog,
                            self.profile.protocol,
                            check_temperature=check_temperature,
                        )
                        if item.installer_only
                        else ()
                    ),
                    *control_read_registers(
                        self.catalog, self.profile.protocol, item, raw_value
                    ),
                )
                async with self.connection.async_transaction() as tx:
                    data = (
                        await tx.async_read(pre_read, pair_if_needed=True)
                        if pre_read
                        else {}
                    )
                    if item.installer_only:
                        await async_validate_safe_maintenance(
                            self.hass,
                            self.catalog,
                            self.profile.protocol,
                            data,
                            check_temperature=check_temperature,
                        )
                    writes = prepare_writes(
                        self.catalog, self.profile.protocol, item, raw_value, data
                    )
                    for index, frames in enumerate(writes):
                        await tx.async_write(frames, pair_if_needed=index == 0)
                    sent = True
                    if item.disconnect:
                        await self.connection.async_drop_client()
                    elif registers := self._read_back_registers(item):
                        # Show the result before the action returns, or the
                        # frontend reverts its optimistic state meanwhile.
                        read_back = await tx.async_read(registers)
        except (FumisAirWriteError, *CONTROLLER_ERRORS) as err:
            if not sent:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="write_failed",
                    translation_placeholders={"error": error_detail(err)},
                ) from err
            read_back_failed = True
            _LOGGER.debug(
                "Could not read back %s after writing it: %s",
                item.entity_key,
                error_detail(err),
            )
        if read_back:
            self._async_apply_read_back(read_back)
        if item.disconnect:
            for tier in POLL_INTERVALS:
                self.async_mark_tier_due(tier)
        else:
            self._schedule_post_write_refresh(item, include_self=read_back_failed)

    def _schedule_post_write_refresh(
        self, item: ControllerEntityMetadata, *, include_self: bool
    ) -> None:
        """Refresh only affected tiers after a write, packing fast when free."""
        self._ensure_subscriptions()
        tiers: list[Frequency] = []
        if include_self and (read_back_regs := self._read_back_registers(item)):
            tiers.extend(
                tier
                for tier in self._active_tiers
                if read_back_regs.intersection(self._tier_registers[tier])
            )
        if (
            item.refresh_tier is not None
            and item.refresh_tier not in tiers
            and self._tier_registers[item.refresh_tier]
        ):
            tiers.append(item.refresh_tier)
        for tier in tiers:
            self.async_mark_tier_due(tier)
        if tiers or not self.last_update_success:
            if tiers and "fast" not in tiers and (fast := self._tier_registers["fast"]):
                selected = {
                    register
                    for tier in tiers
                    for register in self._tier_registers[tier]
                }
                if (len(selected.union(fast)) - 1) // WORDS_PER_REQUEST == (
                    len(selected) - 1
                ) // WORDS_PER_REQUEST:
                    self.async_mark_tier_due("fast")
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), f"{self.name} refresh"
            )

    def _read_back_registers(self, item: ControllerEntityMetadata) -> set[int]:
        """Return written and mirror registers that an enabled entity reads."""
        self._ensure_subscriptions()
        written = (
            {register for register, _ in item.commands}
            if item.commands
            else {item.register, item.write_command}
        )
        if item.refresh_registers:
            written.update(item.refresh_registers)
        return written.intersection(self._all_registers)

    def _require_write_access(self, item: ControllerEntityMetadata) -> None:
        """Require View and edit access for protected controller entities."""
        access = self.config_entry.options.get(CONF_ADVANCED_CONTROLLER_ACCESS)
        if item.installer_only and access != ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT:
            raise invalid_control("write_access_disabled")
