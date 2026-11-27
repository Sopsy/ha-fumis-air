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

from custom_components.fumis_air import ble, coordinator, protocol
from custom_components.fumis_air.ble import (
    FumisAirPairingError,
    FumisAirServiceError,
    FumisAirUnavailableError,
    RegisterConnection,
)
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
from homeassistant.components.bluetooth import BluetoothChange, BluetoothScanningMode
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
from tests.homeassistant.support import ADDRESS, AIR, SENSO, make_entry, word_frame

pytestmark = pytest.mark.asyncio


@dataclass
class Controller:
    """Real coordinator, backed by a register buffer and recorded writes."""

    owner: FumisAirCoordinator
    registers: dict[int, int] = field(default_factory=dict)
    write: AsyncMock = field(default_factory=AsyncMock)
    guarded_read: AsyncMock = field(default_factory=AsyncMock)

    def set_words(self, **values: int) -> None:
        """Set simulated controller readings by their profile keys."""
        for key, word in values.items():
            self.registers[self.owner.catalog[key].register] = word

    async def read(self, addresses: Iterable[int], **_: bool) -> dict[int, int]:
        """Return only the requested registers, as the device does."""
        return {address: self.registers.get(address, 0) for address in addresses}

    async def read_in_transaction(
        self, _: BleakClient, addresses: Iterable[int]
    ) -> dict[int, int]:
        """Serve a guarded command's reads from the same register buffer."""
        return await self.read(addresses)

    def assert_writes(self, *expected: tuple[int, int]) -> None:
        """Check the complete five-word frames and their order, not just the call count."""
        assert self.write.await_args_list == [
            call(ANY_CLIENT, word_frame(address), word_frame(word))
            for address, word in expected
        ]


def connected_client() -> Mock:
    """Return a client whose disconnect closes its link, as a real backend does."""
    client = Mock(spec=BleakClient, is_connected=True)

    async def disconnect() -> bool:
        client.is_connected = False
        return True

    client.disconnect.side_effect = disconnect
    return client


@contextmanager
def rejected(
    key: str,
    error_type: type[HomeAssistantError] = ServiceValidationError,
    **placeholders: str,
) -> Iterator[None]:
    """Check the failure type and structured error details."""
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
        AsyncMock(side_effect=connected_client)
    )
    device = Controller(owner)
    device.set_words(status=owner.profile.protocol["maintenance"]["standby_status"])
    monkeypatch.setattr(
        connection, "async_read_registers", AsyncMock(side_effect=device.read)
    )
    device.guarded_read.side_effect = device.read_in_transaction
    monkeypatch.setattr(coordinator, "read_registers", device.guarded_read)
    monkeypatch.setattr(coordinator, "write_encoded_register", device.write)
    try:
        yield device
    finally:
        await hass.async_block_till_done()
        await connection.async_shutdown()


@pytest.mark.parametrize(
    ("error", "translation_key", "detail"),
    [
        (TimeoutError(), "read_failed", "TimeoutError"),
        (
            FumisAirUnavailableError("No connectable Bluetooth device"),
            "read_failed",
            "No connectable Bluetooth device",
        ),
        (FumisAirPairingError(), "pairing_required", "FumisAirPairingError"),
        (
            FumisAirServiceError("Missing controller register service"),
            "read_failed",
            "Missing controller register service",
        ),
    ],
)
async def test_retry_setup(
    controller: Controller, error: Exception, translation_key: str, detail: str
) -> None:
    """Retry startup later; a second read cannot fix the link, service or pairing."""
    owner = controller.owner
    read = owner.connection.async_read_registers
    read.side_effect = error
    with pytest.raises(ConfigEntryNotReady) as err:
        await owner.async_setup()
    assert err.value.translation_key == translation_key
    assert err.value.translation_placeholders == {"error": detail}
    assert err.value.__cause__ is error
    read.assert_awaited_once()
    registry = ir.async_get(owner.hass)
    issue_id = f"pairing_required_{owner.config_entry.entry_id}"
    issue = registry.async_get_issue(DOMAIN, issue_id)
    if translation_key == "pairing_required":
        assert issue is not None and issue.is_persistent
        read.side_effect = controller.read
        await owner.async_setup()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("unreadable", "detail"),
    [
        (BleakGATTProtocolError(BleakGATTProtocolErrorCode.READ_NOT_PERMITTED), None),
        (protocol.FumisAirProtocolError(), "FumisAirProtocolError"),
    ],
)
async def test_setup_filters_features_without_firmware(
    controller: Controller,
    caplog: pytest.LogCaptureFixture,
    unreadable: Exception,
    detail: str | None,
) -> None:
    """An unsupported optional feature and unreadable firmware do not block setup."""
    caplog.set_level(logging.DEBUG, logger=coordinator.__name__)
    owner = controller.owner
    status = owner.catalog["status"].register
    high, low = owner.profile.protocol["firmware_registers"]
    owner.catalog = dict(owner.catalog)
    for key, register in (("unsupported", 999), ("supported", 998)):
        owner.catalog[key] = ControllerEntityMetadata(
            key, register, register, require_mask=1
        )
    read = owner.connection.async_read_registers
    read.side_effect = [unreadable, {status: 0, 998: 1, 999: 0}]
    await owner.async_setup()
    assert (
        "Startup read failed; retrying without optional firmware registers: "
        f"{detail or unreadable}"
    ) in caplog.messages
    assert read.await_args_list == [
        call((status, 999, 998, high, low)),
        call((status, 999, 998)),
    ]
    assert "supported" in owner.catalog
    assert "unsupported" not in owner.catalog
    assert owner.device_info is not None
    assert owner.device_info.name == owner.config_entry.title
    assert not isinstance(owner.device_info.sw_version, str)


async def test_initial_refresh_reads_each_group(controller: Controller) -> None:
    """Populate every poll group from its own subscribed registers."""
    owner = controller.owner
    status = owner.catalog["status"].register
    flue = owner.catalog["flue_gas_temperature"].register
    controller.set_words(status=2, flue_gas_temperature=180)
    fast = owner.coordinators["fast"]
    fast.update_interval = None
    fast.async_add_listener(Mock(), context=(status, flue))
    await owner.async_initial_refresh()

    owner.connection.async_read_registers.assert_awaited_once_with(
        (status, flue), defer_reconnect=True
    )
    assert fast.data == {status: 2, flue: 180}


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

    async def read_status(registers: Iterable[int], **_: bool) -> dict[int, int]:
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


async def test_poll_without_entities_reads_nothing(controller: Controller) -> None:
    """A group without entities neither reads nor counts as proof that the link is back."""
    owner = controller.owner
    slow, fast = owner.coordinators["slow"], owner.coordinators["fast"]
    for poller in (slow, fast):
        poller.mark_unreachable(UpdateFailedUnreachable("Bluetooth link lost"))
    await slow.async_refresh()
    await owner.hass.async_block_till_done()
    assert slow.last_update_success and slow.data == {}
    assert fast.hidden_by_link_loss
    owner.connection.async_read_registers.assert_not_awaited()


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
    """Warn after repeated pairing failures and clear the warning on fresh data."""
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
    """Notify every group after exhausting retries; fresh data re-polls idle ones."""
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
    link_lost = False

    async def read_status(_: Iterable[int], **__: bool) -> dict[int, int]:
        if link_lost:
            raise error("Bluetooth link lost")
        return data.copy()

    async def in_flight(registers: Iterable[int], **_: bool) -> dict[int, int]:
        await resume.wait()
        return await read_status(registers)

    async with asyncio.TaskGroup() as tasks:
        read.side_effect = in_flight
        tasks.create_task(medium.async_refresh(), eager_start=True)
        read.side_effect = read_status
        link_lost = True
        await fast.async_refresh()
        assert read.await_count == 1 + 3
        for poller, listener in listeners.items():
            assert not poller.last_update_success
            assert isinstance(poller.last_exception, UpdateFailedUnreachable)
            listener.assert_called_once()
        await slow.async_refresh()
        assert listeners[slow].call_count == 1
        assert read.await_count == 1 + 3 + 3
        # Fresh data re-polls the hidden slow group at once, but not the medium
        # group, whose poll is still in flight.
        link_lost = False
        await fast.async_refresh()
        await owner.hass.async_block_till_done()
        assert read.await_count == 7 + 1 + 1
        assert fast.last_update_success and slow.last_update_success
        assert medium.hidden_by_link_loss
        resume.set()
    await owner.hass.async_block_till_done()
    # The in-flight poll publishes its unchanged data without polling again.
    assert read.await_count == 9
    for poller, listener in listeners.items():
        assert poller.last_update_success and poller.data == data
        assert listener.call_count == 2

    link_lost = True
    await fast.async_refresh()
    assert not (medium.last_update_success or slow.last_update_success)
    link_lost = False
    before = read.await_count
    await slow.async_refresh()
    await owner.hass.async_block_till_done()
    assert read.await_count == before + 3
    for poller in listeners:
        assert poller.last_update_success and poller.data == data

    # Each group logs its own outage and recovery.
    outage = {
        f"{poller.name} is unavailable: Bluetooth link lost" for poller in listeners
    }
    recovered = {f"Fetching {poller.name} data recovered" for poller in listeners}
    messages = [
        message
        for name, level, message in caplog.record_tuples
        if name == coordinator.__name__ and level == logging.INFO
    ]
    assert len(messages) == 12
    for start in (0, 6):
        assert set(messages[start : start + 3]) == outage
        assert set(messages[start + 3 : start + 6]) == recovered
    assert all(
        level == logging.INFO
        for name, level, _ in caplog.record_tuples
        if name == coordinator.__name__
    )


@pytest.mark.usefixtures("skip_poll_retry_delay")
async def test_link_loss_after_other_failure_reports_outage(
    controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    """Report the outage of each group with entities, even one that had failed."""
    owner = controller.owner
    caplog.set_level(logging.INFO, logger=coordinator.__name__)
    status = owner.catalog["status"].register
    fast, slow = owner.coordinators["fast"], owner.coordinators["slow"]
    for poller in (fast, slow):
        poller.update_interval = None
        poller.async_add_listener(Mock(), context=(status,))
    read = owner.connection.async_read_registers
    read.side_effect = protocol.FumisAirProtocolError("Unexpected frame length")
    await fast.async_refresh()
    assert slow.last_update_success
    read.side_effect = ConnectionError("Bluetooth link lost")
    await fast.async_refresh()
    assert not slow.last_update_success
    assert isinstance(slow.last_exception, UpdateFailedUnreachable)
    outages = [
        message
        for name, level, message in caplog.record_tuples
        if name == coordinator.__name__ and level == logging.INFO
    ]
    assert outages == [
        f"{poller.name} is unavailable: Bluetooth link lost" for poller in (fast, slow)
    ]


@pytest.mark.usefixtures("skip_poll_retry_delay")
@pytest.mark.parametrize(
    ("connect_error", "read_error", "link_lost", "expected"),
    [
        (None, None, False, UpdateFailed),
        (ConnectionError(), None, False, UpdateFailed),
        (
            BleakConnectionError("Could not connect"),
            None,
            False,
            UpdateFailedUnreachable,
        ),
        (None, BleakError("Disconnected while reading"), True, UpdateFailedUnreachable),
        (None, BleakError("Temporary read failure"), False, UpdateFailed),
        (
            None,
            BleakGATTProtocolError(BleakGATTProtocolErrorCode.READ_NOT_PERMITTED),
            True,
            UpdateFailed,
        ),
        (
            None,
            BleakError("Bluetooth GATT Error handle=37 error=2"),
            True,
            UpdateFailed,
        ),
    ],
)
async def test_classify_read_failure(
    controller: Controller,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    connect_error: Exception | None,
    read_error: BleakError | None,
    expected: type[UpdateFailed],
    *,
    link_lost: bool,
) -> None:
    """Distinguish a lost link from malformed replies and GATT or link errors."""
    owner = controller.owner
    caplog.set_level(logging.WARNING, logger=coordinator.__name__)
    client = connected_client()

    async def read(*_: object) -> bytes:
        if read_error is not None:
            client.is_connected = not link_lost
            raise read_error
        return b""

    client.read_gatt_char.side_effect = read
    monkeypatch.setattr(protocol, "REGISTER_SETTLE_SECONDS", 0)
    failed_links = [connect_error] if connect_error is not None else []
    connect = AsyncMock(side_effect=failed_links + [client] * 3)
    owner.connection = RegisterConnection(connect)
    status = owner.catalog["status"].register
    poller, slow = owner.coordinators["fast"], owner.coordinators["slow"]
    for group in (poller, slow):
        group.update_interval = None
        group.async_add_listener(Mock(), context=(status,))
    if connect_error is not None:
        # The connector already retried, so the poll does not connect again.
        await poller.async_refresh()
        connect.assert_awaited_once()
        assert type(poller.last_exception) is UpdateFailedUnreachable
        # Skip the wait before the next connection attempt.
        owner.connection.allow_reconnect()
    if connect_error is None or expected is UpdateFailed:
        await poller.async_refresh()
    assert type(poller.last_exception) is expected
    affected_peers = connect_error is not None or expected is UpdateFailedUnreachable
    assert slow.last_update_success is not affected_peers
    levels = [
        level for name, level, _ in caplog.record_tuples if name == coordinator.__name__
    ]
    assert levels == ([logging.ERROR] if expected is UpdateFailed else [])


async def test_failed_connection_delays_every_poll(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wait longer after each failed connection, while commands still connect."""
    owner = controller.owner
    now = 1000.0
    monkeypatch.setattr(ble, "monotonic", lambda: now)
    monkeypatch.setattr(protocol, "REGISTER_SETTLE_SECONDS", 0)
    client = connected_client()
    client.read_gatt_char.return_value = word_frame(0)
    connect = AsyncMock(side_effect=BleakConnectionError("Could not connect"))
    owner.connection = RegisterConnection(connect)
    status = owner.catalog["status"].register
    fast, medium = owner.coordinators["fast"], owner.coordinators["medium"]
    for group in (fast, medium):
        group.update_interval = None
        group.async_add_listener(Mock(), context=(status,))

    for delay in (5, 10, 20, 40, 60, 60):
        await fast.async_refresh()
        assert type(fast.last_exception) is UpdateFailedUnreachable
        assert fast.last_exception.retry_after == delay
        # Meanwhile another group fails without connecting, and polls again
        # when the wait ends only if that is later than its own schedule.
        await medium.async_refresh()
        assert str(medium.last_exception) == f"Waiting {delay} s before reconnecting"
        assert medium.last_exception.retry_after == (delay if delay > 30 else None)
        # A poll due within the last second of the wait connects.
        now += delay - 0.5
    assert connect.await_count == 6

    connect.side_effect = None
    connect.return_value = client
    async with owner.connection.async_transaction():
        pass
    assert connect.await_count == 7
    assert owner.connection.reconnect_delay == 0
    await medium.async_refresh()
    assert medium.last_update_success


async def test_controller_return_skips_reconnect_wait(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconnect at once when the controller advertises again after going missing."""
    owner = controller.owner
    register_callback = Mock(return_value=Mock(return_value=None))
    track_unavailable = Mock(return_value=Mock(return_value=None))
    monkeypatch.setattr(coordinator, "async_register_callback", register_callback)
    monkeypatch.setattr(coordinator, "async_track_unavailable", track_unavailable)
    owner.async_track_advertisements()
    (_, advertised, matcher, mode), _ = register_callback.call_args
    (_, missing, address), _ = track_unavailable.call_args
    assert address == matcher["address"] == ADDRESS.upper()
    assert matcher["connectable"]
    assert mode is BluetoothScanningMode.PASSIVE

    monkeypatch.setattr(protocol, "REGISTER_SETTLE_SECONDS", 0)
    client = connected_client()
    client.read_gatt_char.return_value = word_frame(0)
    unavailable = FumisAirUnavailableError("No connectable Bluetooth device")
    connect = AsyncMock(side_effect=[unavailable, client])
    owner.connection = RegisterConnection(connect)
    fast = owner.coordinators["fast"]
    fast.update_interval = None
    fast.async_add_listener(Mock(), context=(owner.catalog["status"].register,))
    await fast.async_refresh()
    assert fast.hidden_by_link_loss

    # A changed advertisement while the controller was never missing keeps the wait.
    advertised(Mock(), BluetoothChange.ADVERTISEMENT)
    await owner.hass.async_block_till_done()
    assert owner.connection.reconnect_delay > 0
    connect.assert_awaited_once()

    missing(Mock())
    advertised(Mock(), BluetoothChange.ADVERTISEMENT)
    await owner.hass.async_block_till_done()
    assert connect.await_count == 2
    assert fast.last_update_success


async def test_quick_second_refresh_waits_only_briefly(controller: Controller) -> None:
    """Refresh again within about a second, rather than Home Assistant's 10 s."""
    owner = controller.owner
    slow = owner.coordinators["slow"]
    slow.update_interval = None
    slow.async_add_listener(Mock(), context=(owner.catalog["status"].register,))
    read = owner.connection.async_read_registers
    await slow.async_request_refresh()
    await slow.async_request_refresh()
    assert read.await_count == 1
    async with asyncio.timeout(2):
        while read.await_count < 2:
            await asyncio.sleep(0.05)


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
    """Reject invalid values; show the read-back value, then refresh slower groups."""
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    slow = owner.coordinators["slow"]
    slow.update_interval = None
    slow.async_add_listener(Mock(), context=(item.register,))
    refreshes = {frequency: AsyncMock() for frequency in owner.coordinators}
    for frequency, poller in owner.coordinators.items():
        monkeypatch.setattr(poller, "async_request_refresh", refreshes[frequency])
    if error is None:
        controller.write.side_effect = lambda *_: controller.registers.update(
            {item.register: 3}
        )
        await owner.async_set_control(item, value)
        controller.assert_writes((1, 3))
        # The written register is read back on the same link before returning.
        assert controller.guarded_read.await_args == call(
            controller.write.await_args.args[0], {item.register}
        )
        assert slow.data == {item.register: 3}
        await owner.hass.async_block_till_done()
        refreshes["fast"].assert_not_called()
        refreshes["medium"].assert_awaited_once()
        refreshes["slow"].assert_awaited_once()
    else:
        with rejected(error):
            await owner.async_set_control(item, value)
        controller.write.assert_not_awaited()
        for refresh in refreshes.values():
            refresh.assert_not_called()


async def test_read_back_overrides_an_earlier_reading_of_a_running_poll(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll that read a register before a write does not publish the old value."""
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    slow = owner.coordinators["slow"]
    slow.update_interval = None
    slow.async_add_listener(Mock(), context=(item.register,))
    monkeypatch.setattr(slow, "async_request_refresh", AsyncMock())
    controller.registers[item.register] = 1
    polled, release = asyncio.Event(), asyncio.Event()

    async def read_before_write(registers: Iterable[int], **_: bool) -> dict[int, int]:
        values = await controller.read(registers)
        polled.set()
        await release.wait()
        return values

    read = owner.connection.async_read_registers
    read.side_effect = read_before_write
    poll = asyncio.create_task(slow.async_refresh())
    async with asyncio.timeout(2):
        await polled.wait()
        controller.registers[item.register] = 3
        await owner.async_set_control(item, 0.3)
        assert slow.data == {item.register: 3}
        release.set()
        await poll
    assert slow.last_update_success
    assert slow.data == {item.register: 3}

    # The next poll publishes its own reading again.
    read.side_effect = controller.read
    controller.registers[item.register] = 4
    await slow.async_refresh()
    assert slow.data == {item.register: 4}


async def test_failed_read_back_keeps_the_write(
    controller: Controller,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Report a sent write as done and leave its value to the following refresh."""
    caplog.set_level(logging.DEBUG, logger=coordinator.__name__)
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    slow = owner.coordinators["slow"]
    slow.update_interval = None
    slow.async_add_listener(Mock(), context=(item.register,))
    refresh = AsyncMock()
    monkeypatch.setattr(slow, "async_request_refresh", refresh)

    async def read(client: BleakClient, registers: Iterable[int]) -> dict[int, int]:
        if item.register in registers:
            raise BleakError("Read back failed")
        return await controller.read(registers)

    controller.guarded_read.side_effect = read
    await owner.async_set_control(item, 0.3)
    controller.assert_writes((1, 3))
    # The transaction still resets the link after the failed read.
    controller.write.await_args.args[0].disconnect.assert_awaited_once()
    assert (
        "Could not read back primary_air_flap_position_off after writing it: "
        "Read back failed"
    ) in caplog.messages
    assert slow.data == {}
    await owner.hass.async_block_till_done()
    refresh.assert_awaited_once()


async def test_read_back_does_not_restore_a_failed_group(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep a failed group unavailable until a full poll replaces its old readings."""
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    slow = owner.coordinators["slow"]
    slow.update_interval = None
    slow.async_add_listener(Mock(), context=(item.register,))
    monkeypatch.setattr(slow, "async_request_refresh", AsyncMock())
    slow.async_set_update_error(UpdateFailed("Controller offline"))
    await owner.async_set_control(item, 0.3)
    assert not slow.last_update_success
    assert slow.data == {}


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
    controller: Controller,
    reset_button: ControllerEntityMetadata,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write the validated live countdown, then refresh the slower reset readings."""
    owner = controller.owner
    remaining = owner.catalog["service_time_remaining"]
    medium = owner.coordinators["medium"]
    medium.update_interval = None
    medium.async_add_listener(Mock(), context=(remaining.register,))
    refreshes = {frequency: AsyncMock() for frequency in owner.coordinators}
    for frequency, poller in owner.coordinators.items():
        monkeypatch.setattr(poller, "async_request_refresh", refreshes[frequency])
    await owner.async_set_control(reset_button)
    controller.assert_writes((11020, 72), (11022, 2))
    controller.write.await_args.args[0].disconnect.assert_not_awaited()
    # Only the command registers that an entity reads are read back.
    assert controller.guarded_read.await_args == call(
        controller.write.await_args.args[0], {remaining.register}
    )
    await owner.hass.async_block_till_done()
    refreshes["fast"].assert_not_called()
    refreshes["medium"].assert_awaited_once()
    refreshes["slow"].assert_awaited_once()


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


@pytest.fixture
def _stub_temperature_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide distinct sensor labels without depending on translation wording."""
    names = {
        f"component.{DOMAIN}.entity.sensor.{sensor}.name": sensor
        for sensor in (
            "flue_gas_temperature",
            "core_temperature",
            "firebox_temperature",
        )
    }
    monkeypatch.setattr(
        coordinator,
        "translation",
        Mock(async_get_translations=AsyncMock(return_value=names)),
    )


@pytest.mark.usefixtures("_stub_temperature_names")
@pytest.mark.parametrize(
    ("model", "sensor", "word", "temperature"),
    [
        (AIR, "flue_gas_temperature", 51, 51),
        (AIR, "flue_gas_temperature", 0xFFFF, -1),
        (SENSO, "core_temperature", 54, 54),
        (SENSO, "firebox_temperature", 63, 63),
    ],
)
async def test_maintenance_rejects_out_of_range_temperature(
    controller: Controller,
    reset_button: ControllerEntityMetadata,
    sensor: str,
    word: int,
    temperature: int,
) -> None:
    """Reject unsafe temperatures and report the failing sensor and limits."""
    controller.set_words(**{sensor: word})
    with rejected(
        "maintenance_temperature_outside_limits",
        sensor_name=sensor,
        temperature=str(temperature),
        minimum="0",
        maximum="50",
    ):
        await controller.owner.async_set_control(reset_button)
    controller.write.assert_not_awaited()


@pytest.mark.usefixtures("_stub_temperature_names")
@pytest.mark.parametrize("model", [SENSO])
@pytest.mark.parametrize(
    ("entity_key", "name"),
    [("core_temperature", "core_temperature"), ("backup_probe", "Backup probe")],
)
async def test_maintenance_requires_valid_temperature(
    controller: Controller,
    reset_button: ControllerEntityMetadata,
    entity_key: str,
    name: str,
) -> None:
    """Name an invalid sensor even when no entity translation is available."""
    owner = controller.owner
    temperature = owner.catalog["core_temperature"]
    owner.catalog = {
        **owner.catalog,
        temperature.entity_key: replace(
            temperature, entity_key=entity_key, validate={"max": 100}
        ),
    }
    controller.set_words(core_temperature=0x7FFF)
    with rejected("maintenance_temperature_unavailable", sensor_name=name):
        await owner.async_set_control(reset_button)
    controller.write.assert_not_awaited()


@pytest.mark.parametrize("model", [AIR, SENSO])
@pytest.mark.parametrize("temperature", [0, 50])
async def test_maintenance_accepts_temperature_boundaries(
    controller: Controller, temperature: int
) -> None:
    """Keep both ends of the maintenance temperature range inclusive."""
    owner = controller.owner
    sensors = owner.profile.protocol["maintenance"]["temperature_entities"]
    controller.set_words(**dict.fromkeys(sensors, temperature))
    await owner.async_set_control(owner.catalog["reset_event_records"])
    controller.assert_writes((11022, 1))


@pytest.mark.parametrize(
    ("model", "entity_key", "value"),
    [(AIR, "reset_service_timer", None), (SENSO, "heat_output_reference", 12.3)],
)
async def test_read_only_access_refuses_maintenance(
    controller: Controller, entity_key: str, value: float | None
) -> None:
    """Reject a protected action before opening the write transaction."""
    owner = controller.owner
    owner.hass.config_entries.async_update_entry(
        owner.config_entry,
        options={CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY},
    )
    with rejected("write_access_disabled"):
        await owner.async_set_control(owner.catalog[entity_key], value)
    controller.guarded_read.assert_not_awaited()
    controller.write.assert_not_awaited()


@pytest.mark.parametrize("model", [SENSO])
@pytest.mark.parametrize("core_word", [63, 0x7FFF], ids=["hot", "invalid"])
async def test_heat_output_reference_skips_temperature_reads(
    controller: Controller, core_word: int
) -> None:
    """Allow the reporting setting without reading either live temperature."""
    owner = controller.owner
    owner.catalog = {
        **owner.catalog,
        "core_temperature": replace(
            owner.catalog["core_temperature"], validate={"max": 100}
        ),
    }
    controller.set_words(core_temperature=core_word, firebox_temperature=63)
    await owner.async_set_control(owner.catalog["heat_output_reference"], 12.3)
    controller.assert_writes((7696, 123))
    controller.guarded_read.assert_awaited_once_with(
        controller.write.await_args.args[0],
        (owner.catalog["status"].register, owner.catalog["sensor_error"].register),
    )


@pytest.mark.parametrize("model", [SENSO])
@pytest.mark.parametrize(
    ("readings", "value", "error"),
    [
        ({"status": 2}, 12.3, "maintenance_requires_standby"),
        ({"sensor_error": 1}, 12.3, "maintenance_requires_standby"),
        ({}, 50.1, "number_out_of_range"),
        ({}, 12.34, "number_step_mismatch"),
    ],
)
async def test_heat_output_reference_keeps_other_checks(
    controller: Controller, readings: dict[str, int], value: float, error: str
) -> None:
    """Keep the standby, fault, range and step checks for the reporting setting."""
    owner = controller.owner
    controller.set_words(**readings)
    with rejected(error):
        await owner.async_set_control(owner.catalog["heat_output_reference"], value)
    if not readings:
        controller.guarded_read.assert_not_awaited()
    controller.write.assert_not_awaited()


@pytest.mark.parametrize("model", [SENSO])
@pytest.mark.parametrize(
    ("entity_key", "value"),
    [("maximum_core_temperature", 100), ("actuator_test", "motor_1")],
)
async def test_senso_temperature_sensitive_controls_still_reject_heat(
    controller: Controller, entity_key: str, value: float | str
) -> None:
    """Keep live-temperature protection for Maximum core temperature and test starts."""
    owner = controller.owner
    controller.set_words(core_temperature=63)
    with rejected("maintenance_temperature_outside_limits"):
        await owner.async_set_control(owner.catalog[entity_key], value)
    controller.write.assert_not_awaited()


async def test_disconnected_reset_stops_after_first_attempt(
    controller: Controller, reset_button: ControllerEntityMetadata
) -> None:
    """Do not continue a command sequence after losing the connection."""
    controller.write.side_effect = TimeoutError
    with rejected("write_failed", HomeAssistantError, error="TimeoutError"):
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


async def test_unload_stops_running_actuator_test(controller: Controller) -> None:
    """Send the stop command before unloading closes the connection."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    started = asyncio.Event()
    stop = (word_frame(11268), word_frame(0))

    async def write_frames(_: BleakClient, *frames: bytes) -> None:
        if frames != stop:
            started.set()

    controller.write.side_effect = write_frames
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    async with asyncio.timeout(1):
        await started.wait()
        await owner.async_shutdown()
        await task
    assert owner.active_actuator_channel == 0
    controller.assert_writes((11268, 0x11F4), (11268, 0))
    with rejected("write_failed", HomeAssistantError):
        await owner.async_set_control(actuator, "motor_1")
    assert controller.write.await_count == 2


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
        with rejected(
            "actuator_test_stop_failed", HomeAssistantError, error="TimeoutError"
        ):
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
