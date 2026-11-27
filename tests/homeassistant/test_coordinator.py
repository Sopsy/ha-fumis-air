"""Exercise live register guards and polling without a physical controller."""

import asyncio
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import logging
from unittest.mock import ANY as ANY_CLIENT, AsyncMock, Mock, call

from bleak import BleakClient
from bleak.exc import BleakError, BleakGATTProtocolError, BleakGATTProtocolErrorCode
from bleak_retry_connector import BleakConnectionError
import pytest
import pytest_asyncio

from custom_components.fumis_air import coordinator, protocol
from custom_components.fumis_air.ble import FumisAirPairingError, RegisterConnection
from custom_components.fumis_air.const import (
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    DOMAIN,
)
from custom_components.fumis_air.coordinator import FumisAirCoordinator
from custom_components.fumis_air.parameters import (
    ControllerEntityMetadata,
    load_profile,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
    UpdateFailedUnreachable,
)
from tests.homeassistant.support import AIR, SENSO, make_entry, word_frame

pytestmark = pytest.mark.asyncio


@dataclass
class Controller:
    """Real coordinator, backed by a register buffer and recorded writes."""

    owner: FumisAirCoordinator
    registers: dict[int, int] = field(default_factory=dict)
    write: AsyncMock = field(default_factory=AsyncMock)

    def set_words(self, **values: int) -> None:
        """Set simulated controller readings by their profile keys."""
        for key, word in values.items():
            self.registers[self.owner.catalog[key].register] = word

    async def read(self, addresses: Iterable[int], **_: object) -> dict[int, int]:
        """Return only the requested registers, as the device does."""
        return {address: self.registers.get(address, 0) for address in addresses}

    def assert_writes(self, *expected: tuple[int, int]) -> None:
        """Check the complete five-word frames and their order, not just the call count."""
        assert self.write.await_args_list == [
            call(ANY_CLIENT, word_frame(address), word_frame(word))
            for address, word in expected
        ]


@contextmanager
def rejected(
    key: str,
    error_type: type[HomeAssistantError] = ServiceValidationError,
    **placeholders: str,
) -> Iterator[None]:
    """Check both the failure type and the message the user would receive."""
    with pytest.raises(error_type) as err:
        yield
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == key
    if placeholders:
        assert err.value.translation_placeholders == placeholders


@pytest.fixture
def model() -> str:
    """Use an AIR controller unless a scenario calls for Senso hardware."""
    return AIR


@pytest_asyncio.fixture
async def controller(
    hass: HomeAssistant, model: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Controller]:
    """Run the real coordinator and transaction lock against a register buffer."""
    entry = make_entry(model=model, access=ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT)
    await hass.config_entries.async_add(entry)
    owner = FumisAirCoordinator(hass, entry, load_profile(model))
    connection = owner.connection = RegisterConnection(
        AsyncMock(return_value=Mock(spec=BleakClient, is_connected=True))
    )
    device = Controller(owner)
    device.set_words(status=owner.profile.protocol["maintenance"]["standby_status"])
    monkeypatch.setattr(
        connection, "async_read_registers", AsyncMock(side_effect=device.read)
    )
    monkeypatch.setattr(coordinator, "write_encoded_register", device.write)
    try:
        yield device
    finally:
        await hass.async_block_till_done()
        await connection.async_shutdown()


@pytest.mark.parametrize(
    ("error", "translation_key"),
    [(TimeoutError(), "read_failed"), (FumisAirPairingError(), "pairing_required")],
)
async def test_retry_setup(
    controller: Controller, error: Exception, translation_key: str
) -> None:
    """Retry startup while reporting the distinction between offline and unpaired."""
    owner = controller.owner
    read = owner.connection.async_read_registers
    read.side_effect = [TimeoutError(), error]
    with pytest.raises(ConfigEntryNotReady) as err:
        await owner.async_setup()
    assert err.value.translation_key == translation_key
    assert err.value.__cause__ is error
    registry = ir.async_get(owner.hass)
    issue_id = f"pairing_required_{owner.config_entry.entry_id}"
    issue = registry.async_get_issue(DOMAIN, issue_id)
    if translation_key == "pairing_required":
        assert issue is not None and issue.is_persistent
        read.side_effect = controller.read
        await owner.async_setup()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_setup_filters_features_without_firmware(controller: Controller) -> None:
    """An unsupported optional feature and unreadable firmware do not block setup."""
    owner = controller.owner
    status = owner.catalog["status"].register
    high, low = owner.profile.protocol["firmware_registers"]
    owner.catalog = dict(owner.catalog)
    for key, register in (("unsupported", 999), ("supported", 998)):
        owner.catalog[key] = ControllerEntityMetadata(
            key, register, register, require_mask=1
        )
    read = owner.connection.async_read_registers
    read.side_effect = [TimeoutError(), {status: 0, 998: 1, 999: 0}]
    await owner.async_setup()
    assert read.await_args_list == [
        call((status, 999, 998, high, low)),
        call((status, 999, 998)),
    ]
    assert "supported" in owner.catalog
    assert "unsupported" not in owner.catalog
    assert owner.device_info is not None
    assert owner.device_info.name == owner.config_entry.title
    assert not isinstance(owner.device_info.sw_version, str)


async def test_initial_refresh_reuses_startup_registers(controller: Controller) -> None:
    """Avoid re-reading status over BLE during the initial poll-group refresh."""
    owner = controller.owner
    status = owner.catalog["status"].register
    flue = owner.catalog["flue_gas_temperature"].register
    controller.set_words(status=2, flue_gas_temperature=180)
    await owner.async_setup()
    read = owner.connection.async_read_registers
    read.reset_mock()

    fast = owner.coordinators["fast"]
    fast.update_interval = None
    fast.async_add_listener(Mock(), context=(status, flue))
    await owner.async_initial_refresh()

    read.assert_awaited_once_with((flue,))
    assert fast.data == {status: 2, flue: 180}
    controller.set_words(status=3, flue_gas_temperature=195)
    await fast.async_refresh()
    assert read.await_args_list == [call((flue,)), call((status, flue))]
    assert fast.data == {status: 3, flue: 195}


async def test_setup_rejects_invalid_status(controller: Controller) -> None:
    """Reject an invalid status without retrying the read."""
    owner = controller.owner
    controller.set_words(status=0xFFFF)
    with rejected("invalid_controller_status", ConfigEntryError):
        await owner.async_setup()
    owner.connection.async_read_registers.assert_awaited_once()


@pytest.mark.parametrize(
    ("failures", "error"),
    [(1, TimeoutError), (2, ConnectionError)],
)
async def test_poll_recovers_without_going_unavailable(
    controller: Controller,
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
    error: type[Exception],
) -> None:
    """Keep the previous readings until a retry publishes fresh data."""
    owner = controller.owner
    status = owner.catalog["status"].register
    initial = {status: 0}
    fresh = {status: 1}
    listeners = {poller: Mock() for poller in owner.coordinators.values()}
    for poller, listener in listeners.items():
        poller.update_interval = None
        poller.async_set_updated_data(initial.copy())
        poller.async_add_listener(listener, context=(status,))

    read = owner.connection.async_read_registers

    async def read_status(registers: Iterable[int]) -> dict[int, int]:
        assert tuple(registers) == (status,)
        if read.await_count <= failures:
            raise error("Temporary read failure")
        return fresh

    async def check_during_delay(_: float) -> None:
        for poller, listener in listeners.items():
            assert poller.last_update_success and poller.data == initial
            listener.assert_not_called()

    read.side_effect = read_status
    sleep = AsyncMock(side_effect=check_during_delay)
    monkeypatch.setattr(coordinator, "asyncio", Mock(wraps=asyncio, sleep=sleep))

    fast = owner.coordinators["fast"]
    await fast.async_refresh()

    assert fast.last_update_success and fast.data == fresh
    assert read.await_count == failures + 1
    assert sleep.await_args_list == [call(1)] * failures
    listeners[fast].assert_called_once()
    for poller, listener in listeners.items():
        if poller is not fast:
            assert poller.last_update_success and poller.data == initial
            listener.assert_not_called()


async def test_poll_fails_fast_on_protocol_error(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not sleep and retry deterministic GATT/frame protocol mismatches."""
    owner = controller.owner
    poller = owner.coordinators["fast"]
    poller.update_interval = None
    poller.async_add_listener(Mock(), context=(owner.catalog["status"].register,))
    read = owner.connection.async_read_registers
    read.side_effect = protocol.FumisAirProtocolError("Unexpected frame length")
    sleep = AsyncMock()
    monkeypatch.setattr(coordinator, "asyncio", Mock(wraps=asyncio, sleep=sleep))

    await poller.async_refresh()
    assert not poller.last_update_success
    read.assert_awaited_once()
    sleep.assert_not_awaited()


@pytest.fixture
def skip_poll_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise retry attempts without waiting between them."""
    monkeypatch.setattr(coordinator, "_POLL_RETRY_DELAY_SECONDS", 0)


@pytest.mark.usefixtures("skip_poll_retry_delay")
async def test_repair_only_for_repeated_pairing_failure(controller: Controller) -> None:
    """Warn after repeated pairing failures and require fresh data to recover."""
    owner = controller.owner
    entry = owner.config_entry
    registry = ir.async_get(owner.hass)
    issue_id = f"pairing_required_{entry.entry_id}"
    poller = owner.coordinators["fast"]
    poller.update_interval = None
    register = owner.catalog["status"].register
    poller.async_add_listener(Mock(), context=(register,))
    data = {register: controller.registers[register]}
    for result, available, needs_repair in (
        (TimeoutError(), False, False),
        (FumisAirPairingError(), False, False),
        (data, True, False),
        (FumisAirPairingError(), False, False),
        (FumisAirPairingError(), False, True),
        ({}, False, True),
        (data, True, False),
    ):
        owner.connection.async_read_registers.side_effect = (
            result if isinstance(result, Exception) else [result]
        )
        await poller.async_refresh()
        assert poller.last_update_success is available
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert (issue is not None) is needs_repair
        if issue is not None:
            assert issue.translation_key == "pairing_required"
            assert issue.config_entry_id == entry.entry_id
            assert not issue.translation_placeholders


@pytest.mark.usefixtures("skip_poll_retry_delay")
@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_connection_outage_across_poll_groups(
    controller: Controller, caplog: pytest.LogCaptureFixture, error: type[Exception]
) -> None:
    """Notify every group after exhausting retries, and recover on fresh data only."""
    owner = controller.owner
    caplog.set_level(logging.INFO, logger=coordinator.__name__)
    status = owner.catalog["status"].register
    data = {status: controller.registers[status]}
    listeners = {poller: Mock() for poller in owner.coordinators.values()}
    for poller, listener in listeners.items():
        poller.update_interval = None
        poller.async_set_updated_data(data.copy())
        poller.async_add_listener(listener, context=(status,))

    fast, medium, slow = (owner.coordinators[key] for key in ("fast", "medium", "slow"))
    read = owner.connection.async_read_registers
    resume = asyncio.Event()

    async def in_flight(_: Iterable[int]) -> dict[int, int]:
        await resume.wait()
        return data.copy()

    async with asyncio.TaskGroup() as tasks:
        read.side_effect = in_flight
        tasks.create_task(medium.async_refresh(), eager_start=True)
        read.side_effect = error("Bluetooth link lost")
        before_fast = read.await_count
        await fast.async_refresh()
        assert read.await_count == before_fast + 3
        for poller, listener in listeners.items():
            assert not poller.last_update_success
            assert isinstance(poller.last_exception, UpdateFailedUnreachable)
            listener.assert_called_once()
        await slow.async_refresh()
        resume.set()
    assert medium.last_update_success
    assert medium.data == data
    assert listeners[medium].call_count == 2
    assert not (fast.last_update_success or slow.last_update_success)

    read.side_effect = [error("Bluetooth link lost")] * 3 + [
        data.copy() for _ in listeners
    ]
    await fast.async_refresh()
    assert not medium.last_update_success
    for poller in (fast, medium, slow):
        await poller.async_refresh()
        assert poller.last_update_success and poller.data == data
    outage = (logging.INFO, f"{fast.name} is unavailable: Bluetooth link lost")
    assert [
        (level, message)
        for name, level, message in caplog.record_tuples
        if name == coordinator.__name__
    ] == [
        outage,
        (logging.INFO, f"Fetching {medium.name} data recovered"),
        outage,
        *(
            (logging.INFO, f"Fetching {poller.name} data recovered")
            for poller in (fast, medium, slow)
        ),
    ]


@pytest.mark.usefixtures("skip_poll_retry_delay")
@pytest.mark.parametrize(
    ("connect_error", "read_error", "expected"),
    [
        (None, None, UpdateFailed),
        (ConnectionError(), None, UpdateFailed),
        (BleakConnectionError("Could not connect"), None, UpdateFailedUnreachable),
        (None, BleakError("Disconnected while reading"), UpdateFailedUnreachable),
        (
            None,
            BleakGATTProtocolError(BleakGATTProtocolErrorCode.READ_NOT_PERMITTED),
            UpdateFailed,
        ),
        (None, BleakError("Bluetooth GATT Error handle=37 error=2"), UpdateFailed),
    ],
)
async def test_classify_read_failure(
    controller: Controller,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    connect_error: Exception | None,
    read_error: BleakError | None,
    expected: type[UpdateFailed],
) -> None:
    """Distinguish a lost link from malformed replies and GATT errors."""
    owner = controller.owner
    caplog.set_level(logging.WARNING, logger=coordinator.__name__)
    client = Mock(spec=BleakClient, is_connected=True)

    async def read(*_: object) -> bytes:
        if read_error is not None:
            client.is_connected = False
            raise read_error
        return b""

    client.read_gatt_char.side_effect = read
    monkeypatch.setattr(protocol, "REGISTER_SETTLE_SECONDS", 0)
    failed_links = [connect_error] * 3 if connect_error is not None else []
    owner.connection = RegisterConnection(
        AsyncMock(side_effect=failed_links + [client] * 3)
    )
    poller = owner.coordinators["fast"]
    poller.update_interval = None
    remove_listener = poller.async_add_listener(
        Mock(), context=(owner.catalog["status"].register,)
    )
    if connect_error is not None and expected is UpdateFailed:
        await poller.async_refresh()
    await poller.async_refresh()
    assert type(poller.last_exception) is expected
    affected_peers = connect_error is not None or expected is UpdateFailedUnreachable
    assert owner.coordinators["slow"].last_update_success is not affected_peers
    remove_listener()
    await poller.async_refresh()
    assert not poller.last_update_success
    assert type(poller.last_exception) is expected
    levels = [
        level for name, level, _ in caplog.record_tuples if name == coordinator.__name__
    ]
    assert levels == ([logging.ERROR] if expected is UpdateFailed else [])


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (float("nan"), "number_not_finite"),
        (True, "number_not_finite"),
        (0.05, "number_step_mismatch"),
        (100.1, "number_out_of_range"),
        (0.3, None),
    ],
)
async def test_number_write(
    controller: Controller,
    monkeypatch: pytest.MonkeyPatch,
    value: float,
    error: str | None,
) -> None:
    """Reject invalid values; write valid values and refresh every poll group."""
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    refreshes = [AsyncMock() for _ in owner.coordinators]
    for poller, refresh in zip(owner.coordinators.values(), refreshes, strict=True):
        monkeypatch.setattr(poller, "async_request_refresh", refresh)
    if error is None:
        await owner.async_set_control(item, value)
        controller.assert_writes((1, 3))
        await owner.hass.async_block_till_done()
        for refresh in refreshes:
            refresh.assert_awaited_once()
    else:
        with rejected(error):
            await owner.async_set_control(item, value)
        controller.write.assert_not_awaited()
        for refresh in refreshes:
            refresh.assert_not_called()


@pytest.mark.parametrize(
    ("enabled", "initial", "expected"),
    [(False, 0b1011, 0b1001), (True, 0b1001, 0b1011), (True, 0b1011, 0b1011)],
)
async def test_bit_control_preserves_other_flags(
    controller: Controller, initial: int, expected: int, *, enabled: bool
) -> None:
    """Change only the targeted bit in a packed controller register."""
    item = ControllerEntityMetadata("switch", 100, 101, platform="switch", on_mask=2)
    controller.registers[item.register] = initial
    await controller.owner.async_set_control(item, enabled)
    controller.assert_writes((101, expected))


@pytest.mark.parametrize(
    ("model", "control", "value", "current", "expected"),
    [
        (SENSO, "automatic_air_intake", False, 0x100 | 60, 60),
        (SENSO, "automatic_air_intake", False, 0x100, 20),
        (AIR, "automatic_air_intake", False, 60, 0),
        (SENSO, "automatic_air_intake", True, 60, 0x100 | 20),
        (SENSO, "manual_air_intake", 25, 60, 40),  # 25% of the 20..100 position range.
        (AIR, "manual_air_intake", 25, 60, 25),
        (SENSO, "automatic_air_intake", True, 0xFFFF, None),
    ],
)
async def test_air_control(
    controller: Controller,
    control: str,
    value: float,
    current: int,
    expected: int | None,
) -> None:
    """Use the correct air-control encoding without overwriting an invalid setting."""
    owner = controller.owner
    item = owner.catalog[control]
    controller.registers[item.register] = current
    if expected is None:
        with rejected("invalid_air_setting", value=str(current)):
            await owner.async_set_control(item, value)
        controller.write.assert_not_awaited()
    else:
        await owner.async_set_control(item, value)
        controller.assert_writes((11265, expected))


async def test_select_uses_live_option_limits(controller: Controller) -> None:
    """Never send unsupported or temporarily unavailable option codes."""
    owner = controller.owner
    level = owner.catalog["power_level"]
    mode = owner.catalog["heat_control_mode"]
    minimum, _ = level.raw_limits
    assert owner.supported_select_options(level, {}) == ()
    assert owner.supported_select_options(mode, {}) == (0,)
    with rejected("unsupported_option", option="not_a_level"):
        await owner.async_set_control(level, "not_a_level")
    with rejected("option_unavailable"):
        await owner.async_set_control(level, level.value_map[minimum])
    controller.write.assert_not_awaited()

    controller.set_words(
        heat_control_mode=minimum << owner.profile.protocol["power_level_count_shift"],
    )
    assert owner.supported_select_options(level, controller.registers) == (minimum,)
    await owner.async_set_control(level, level.value_map[minimum])
    await owner.async_set_control(mode, mode.value_map[0])
    controller.assert_writes((11267, minimum), (11267, minimum))

    controller.write.reset_mock()
    # User heating controls work during active combustion without installer access.
    owner.hass.config_entries.async_update_entry(owner.config_entry, options={})
    controller.set_words(
        status=2,
        flue_gas_temperature=280,
        power_level=3,
        room_temperature_input_channel=1,
    )
    await owner.async_set_control(mode, mode.value_map[16])
    await owner.async_set_control(mode, mode.value_map[0])
    controller.assert_writes((11267, 16 | 3), (11267, 3))


@pytest.mark.parametrize("model", [SENSO])
async def test_fuel_options_follow_profile_count(controller: Controller) -> None:
    """A Senso offers only as many fuel slots as the controller reports."""
    owner = controller.owner
    fuel = owner.catalog["fuel_type"]
    minimum, _ = owner.catalog["fuel_profile_count"].raw_limits
    controller.set_words(fuel_profile_count=minimum)
    assert owner.supported_select_options(fuel, controller.registers) == (minimum,)


async def test_room_temperature_uses_live_limits(controller: Controller) -> None:
    """Require a usable temperature input and a valid range from the controller."""
    owner = controller.owner
    item = owner.catalog["room_temperature_target"]
    with rejected("temperature_limits_unavailable"):
        await owner.async_set_control(item, 18.0)

    controller.set_words(
        heat_control_mode=16,
        room_temperature_input_channel=1,
        minimum_room_temperature_setpoint=240,
        maximum_room_temperature_setpoint=240,
    )
    assert owner.room_temperature_range(item, controller.registers) is None
    controller.set_words(minimum_room_temperature_setpoint=180)
    with rejected("temperature_outside_limits"):
        await owner.async_set_control(item, 17.9)
    controller.write.assert_not_awaited()
    await owner.async_set_control(item, 18.0)
    controller.assert_writes((7691, 180))


@pytest.fixture
def reset_button(controller: Controller) -> ControllerEntityMetadata:
    """A protected two-command reset that writes back a live register value."""
    controller.set_words(reset_service_timer=72)
    return controller.owner.catalog["reset_service_timer"]


async def test_reset_writes_both_commands(
    controller: Controller, reset_button: ControllerEntityMetadata
) -> None:
    """Write the validated live countdown before resetting it."""
    await controller.owner.async_set_control(reset_button)
    controller.assert_writes((11020, 72), (11022, 2))
    controller.write.await_args.args[0].disconnect.assert_not_awaited()


@pytest.mark.parametrize("model", [SENSO])
async def test_factory_reset_disconnects(controller: Controller) -> None:
    """Release the connection after the Senso factory reset command."""
    await controller.owner.async_set_control(controller.owner.catalog["factory_reset"])
    controller.assert_writes((11023, 1))
    controller.write.await_args.args[0].disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    ("readings", "error"),
    [
        ({"status": 1}, "maintenance_requires_standby"),
        ({"sensor_error": 1}, "maintenance_requires_standby"),
        ({"flue_gas_temperature": 51}, "maintenance_temperature_outside_limits"),
        ({"flue_gas_temperature": 0xFFFF}, "maintenance_temperature_outside_limits"),
        ({"reset_service_timer": 0}, "invalid_register_value"),
    ],
)
async def test_maintenance_rejects_unsafe_state(
    controller: Controller,
    reset_button: ControllerEntityMetadata,
    readings: dict[str, int],
    error: str,
) -> None:
    """Refuse to send even the first frame if a live safety check fails."""
    controller.set_words(**readings)
    with rejected(error):
        await controller.owner.async_set_control(reset_button)
    controller.write.assert_not_awaited()


async def test_maintenance_requires_valid_temperature(
    controller: Controller, reset_button: ControllerEntityMetadata
) -> None:
    """An out-of-spec reading is unknown, not evidence that the stove is cold."""
    owner = controller.owner
    temperature = owner.catalog["flue_gas_temperature"]
    owner.catalog = {
        **owner.catalog,
        temperature.entity_key: replace(temperature, validate={"max": 100}),
    }
    controller.set_words(flue_gas_temperature=0x7FFF)
    with rejected(
        "maintenance_temperature_unavailable", register=str(temperature.register)
    ):
        await owner.async_set_control(reset_button)
    controller.write.assert_not_awaited()


async def test_read_only_access_refuses_maintenance(
    controller: Controller, reset_button: ControllerEntityMetadata
) -> None:
    """Reject a protected action before opening the write transaction."""
    owner = controller.owner
    owner.hass.config_entries.async_update_entry(
        owner.config_entry,
        options={CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY},
    )
    with rejected("write_access_disabled"):
        await owner.async_set_control(reset_button)
    owner.connection.async_read_registers.assert_not_awaited()
    controller.write.assert_not_awaited()


async def test_disconnected_reset_stops_after_first_attempt(
    controller: Controller, reset_button: ControllerEntityMetadata
) -> None:
    """Do not continue a command sequence after losing the connection."""
    controller.write.side_effect = TimeoutError
    with rejected("write_failed", HomeAssistantError):
        await controller.owner.async_set_control(reset_button)
    controller.assert_writes((11020, 72))


async def test_button_encodes_all_commands_before_writing(
    controller: Controller,
    reset_button: ControllerEntityMetadata,
) -> None:
    """A bad later command must not leave a partially applied sequence."""
    first, (register, _) = reset_button.commands
    item = replace(reset_button, commands=(first, (register, 0x10000)))
    with rejected("write_failed", HomeAssistantError):
        await controller.owner.async_set_control(item)
    controller.write.assert_not_awaited()


async def test_actuator_allows_polling_and_early_off_stop(
    controller: Controller,
) -> None:
    """Release the BLE lock while sleeping and let Off stop a running test early."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    started = asyncio.Event()
    stop = (word_frame(11268), word_frame(0))

    async def write_frames(_: BleakClient, *frames: bytes) -> None:
        if frames != stop:
            started.set()

    controller.write.side_effect = write_frames
    fast = owner.coordinators["fast"]
    fast.update_interval = None
    fast.async_add_listener(Mock(), context=(owner.catalog["status"].register,))
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    async with asyncio.timeout(2):
        await started.wait()
        assert owner.active_actuator_channel == 1
        # Fast polls are not blocked by the running test, and rising temperature
        # does not block an emergency Off command.
        controller.set_words(flue_gas_temperature=80)
        await fast.async_refresh()
        assert fast.last_update_success
        await owner.async_set_control(actuator, "off")
        await task
    assert owner.active_actuator_channel == 0
    controller.assert_writes((11268, 0x11F4), (11268, 0))


@pytest.mark.parametrize(
    ("words", "error"),
    [
        ({"motor_error": 1}, "device_fault"),
        ({"control_error": 1}, "device_fault"),
        ({"input_5_configuration": 0}, "actuator_channel_not_output"),
    ],
)
async def test_actuator_checks_output_before_start(
    controller: Controller, words: dict[str, int], error: str
) -> None:
    """Refuse to energize a faulted or incorrectly configured output."""
    owner = controller.owner
    controller.set_words(input_5_configuration=owner.profile.protocol["output_mode"])
    controller.set_words(**words)
    with rejected(error):
        await owner.async_set_control(owner.catalog["actuator_test"], "output_5")
    controller.write.assert_not_awaited()


async def test_actuator_off_only_sends_stop(controller: Controller) -> None:
    """Off is a separate stop command, not a timed actuator test."""
    actuator = controller.owner.catalog["actuator_test"]
    await controller.owner.async_set_control(actuator, "off")
    controller.assert_writes((11268, 0))


@pytest.mark.parametrize(
    ("option", "start_word", "stop_results"),
    [
        pytest.param("output_5", 0x51F4, [None], id="configured-output"),
        pytest.param("motor_1", 0x11F4, [TimeoutError(), None], id="stop-on-retry"),
        pytest.param(
            "motor_1", 0x11F4, [TimeoutError(), TimeoutError()], id="both-stops-fail"
        ),
    ],
)
async def test_actuator_write_and_cleanup(
    controller: Controller,
    option: str,
    start_word: int,
    stop_results: list[TimeoutError | None],
) -> None:
    """Start the requested channel and retry a failed stop once."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    settings = {**owner.profile.protocol["actuator_test"], "duration_seconds": 0}
    owner.profile = replace(
        owner.profile, protocol={**owner.profile.protocol, "actuator_test": settings}
    )
    controller.set_words(input_5_configuration=owner.profile.protocol["output_mode"])
    controller.write.side_effect = [None, *stop_results]

    if stop_results[-1] is not None:
        with rejected("actuator_test_stop_failed", HomeAssistantError):
            await owner.async_set_control(actuator, option)
    else:
        await owner.async_set_control(actuator, option)
    stops = [(11268, 0)] * len(stop_results)
    controller.assert_writes((11268, start_word), *stops)


async def test_actuator_cancellation_still_stops_output(
    controller: Controller,
) -> None:
    """Reject a second test and let the active output stop even if its caller cancels."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    started, stopping, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    stop = (word_frame(11268), word_frame(0))

    async def write_frames(_: BleakClient, *frames: bytes) -> None:
        if frames == stop:
            stopping.set()
            await finish.wait()
        else:
            started.set()

    controller.write.side_effect = write_frames
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    try:
        async with asyncio.timeout(2):
            await started.wait()
            with rejected("actuator_test_running"):
                await owner.async_set_control(actuator, "motor_1")
            task.cancel()
            await stopping.wait()
            task.cancel()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert controller.write.await_count == 2
    assert controller.write.await_args == call(ANY_CLIENT, *stop)
