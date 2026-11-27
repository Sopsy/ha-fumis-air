"""Exercise live register guards and tiered polling without a physical controller."""

import asyncio
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
import logging
from unittest.mock import ANY as ANY_CLIENT, AsyncMock, Mock, call

from bleak import BleakClient
from bleak.exc import (
    BleakCharacteristicNotFoundError,
    BleakError,
    BleakGATTProtocolError,
    BleakGATTProtocolErrorCode,
)
from bleak_retry_connector import BleakClientWithServiceCache, BleakConnectionError
import pytest
import pytest_asyncio

from custom_components.fumis_air import ble, controls, coordinator, protocol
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
from custom_components.fumis_air.coordinator import (
    FumisAirCoordinator,
    RegisterSubscription,
)
from custom_components.fumis_air.parameters import (
    ControllerEntityMetadata,
    load_profile,
)
from custom_components.fumis_air.protocol import PackedReadBatch, packed_read_batches
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothCallbackReplay,
    BluetoothChange,
    BluetoothReachabilityIntent,
    BluetoothScanningMode,
)
from homeassistant.config_entries import ConfigEntryState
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

    async def read(
        self,
        addresses: Iterable[int],
        *,
        out: dict[int, int] | None = None,
        **_: object,
    ) -> dict[int, int]:
        """Return only the requested registers, populating out if supplied."""
        data = {address: self.registers.get(address, 0) for address in addresses}
        if out is not None:
            out.update(data)
            return out
        return data

    async def read_batches(
        self,
        batches: Sequence[PackedReadBatch],
        *,
        out: dict[int, int] | None = None,
        **_: object,
    ) -> dict[int, int]:
        """Return all registers in pre-packed frames, populating out if supplied."""
        return await self.read(
            (address for batch, _ in batches for address in batch), out=out
        )

    async def read_in_transaction(
        self, _: BleakClient, addresses: Iterable[int], **__: object
    ) -> dict[int, int]:
        """Serve a guarded command's reads from the same register buffer."""
        return await self.read(addresses)

    def assert_writes(self, *expected: tuple[int, int]) -> None:
        """Check the complete five-word frames and their order, not just the call count."""
        settle = self.owner.connection.settle_seconds
        assert self.write.await_args_list == [
            call(
                ANY_CLIENT,
                word_frame(address),
                word_frame(word),
                settle_seconds=settle,
                address_char=protocol.CHARACTERISTIC_ADDRESS_UUID,
                data_char=protocol.CHARACTERISTIC_DATA_UUID,
            )
            for address, word in expected
        ]


def connected_client() -> Mock:
    """Return a client whose disconnect closes its link, as a real backend does."""
    client = Mock(spec=BleakClientWithServiceCache, is_connected=True)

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
    owner.update_interval = None
    connection = owner.connection = RegisterConnection(
        AsyncMock(side_effect=connected_client),
        settle_seconds=owner.profile.protocol["register_settle_seconds"],
    )
    device = Controller(owner)
    device.set_words(status=owner.profile.protocol["maintenance"]["standby_status"])
    monkeypatch.setattr(
        connection, "async_read_registers", AsyncMock(side_effect=device.read)
    )
    monkeypatch.setattr(
        connection, "async_read_batches", AsyncMock(side_effect=device.read_batches)
    )
    device.guarded_read.side_effect = device.read_in_transaction
    monkeypatch.setattr(coordinator, "close_stale_connections_by_address", AsyncMock())
    monkeypatch.setattr(
        coordinator, "async_ble_device_from_address", Mock(return_value=Mock())
    )
    monkeypatch.setattr(ble, "read_registers", device.guarded_read)
    monkeypatch.setattr(ble, "write_encoded_register", device.write)
    try:
        yield device
    finally:
        await hass.async_block_till_done(wait_background_tasks=True)
        await owner.async_shutdown()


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
        (
            BleakCharacteristicNotFoundError("Missing FFF1"),
            "read_failed",
            "Characteristic Missing FFF1 was not found!",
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
            key, register, register, require_register=register, require_mask=1
        )
    # A second entity gated on the same register must not duplicate the register read.
    owner.catalog["linked_supported"] = ControllerEntityMetadata(
        "linked_supported", 997, 997, require_register=998, require_mask=1
    )
    read = owner.connection.async_read_registers
    read.side_effect = [unreadable, {status: 0, 998: 1, 999: 0}]
    await owner.async_setup()
    assert (
        "Startup read failed; retrying without optional firmware registers: "
        f"{detail or unreadable}"
    ) in caplog.messages
    assert read.await_args_list == [
        call((status, 999, 998, high, low), settle_seconds=None),
        call((status, 999, 998), settle_seconds=None),
    ]
    assert "supported" in owner.catalog
    assert "linked_supported" in owner.catalog
    assert "unsupported" not in owner.catalog
    assert owner.device_info is not None
    assert owner.device_info.name == owner.config_entry.title
    assert not isinstance(owner.device_info.sw_version, str)


@pytest.mark.parametrize("model", [SENSO])
async def test_senso_setup_gates_both_room_temperature_entities(
    controller: Controller,
) -> None:
    """Omit both room_temperature_control and room_temperature_setpoint when bit 0 is 0."""
    owner = controller.owner
    controller.set_words(status=0, room_temperature_control=0)
    await owner.async_setup()
    assert "room_temperature_control" not in owner.catalog
    assert "room_temperature_setpoint" not in owner.catalog


async def test_tiered_coalesced_polling_and_targeted_dispatch(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Coalesce due tiers into one read and notify only affected listeners."""
    owner = controller.owner
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)

    status = owner.catalog["status"].register
    core = owner.catalog["core_temperature"].register
    air = owner.catalog["manual_air_intake"].register
    controller.set_words(status=2, core_temperature=45, manual_air_intake=50)

    fast_cb, medium_cb, slow_cb, always_cb, wildcard_cb = (Mock() for _ in range(5))
    owner.async_add_listener(fast_cb, context=RegisterSubscription("fast", (status,)))
    owner.async_add_listener(medium_cb, context=RegisterSubscription("medium", (core,)))
    owner.async_add_listener(slow_cb, context=RegisterSubscription("slow", (air,)))
    owner.async_add_listener(
        always_cb, context=RegisterSubscription("slow", (air,), always_notify=True)
    )
    owner.async_add_listener(wildcard_cb)

    # First refresh coalesces all three tiers in one read.
    await owner.async_refresh()
    owner.connection.async_read_batches.assert_awaited_once_with(
        packed_read_batches((status, core, air)), defer_reconnect=True, out=None
    )
    assert owner.data == {status: 2, core: 45, air: 50}
    for cb in (fast_cb, medium_cb, slow_cb, always_cb, wildcard_cb):
        cb.assert_called_once()
        cb.reset_mock()

    # 1 s later: only fast is due, and unchanged values notify no one.
    now += 1.0
    await owner.async_refresh()
    assert owner.connection.async_read_batches.await_args == call(
        packed_read_batches((status,)), defer_reconnect=True, out=None
    )
    for cb in (fast_cb, medium_cb, slow_cb, always_cb, wildcard_cb):
        cb.assert_not_called()

    # 1 s later with changed status: only fast and wildcard listeners fire.
    now += 1.0
    controller.set_words(status=3)
    await owner.async_refresh()
    fast_cb.assert_called_once()
    wildcard_cb.assert_called_once()
    medium_cb.assert_not_called()
    slow_cb.assert_not_called()
    always_cb.assert_not_called()
    fast_cb.reset_mock()
    wildcard_cb.reset_mock()

    # 28 s later (30 s total): fast and medium coalesce into one read.
    now += 28.0
    controller.set_words(core_temperature=46)
    await owner.async_refresh()
    assert owner.connection.async_read_batches.await_args == call(
        packed_read_batches((status, core)), defer_reconnect=True, out=None
    )
    medium_cb.assert_called_once()
    wildcard_cb.assert_called_once()
    fast_cb.assert_not_called()
    slow_cb.assert_not_called()
    always_cb.assert_not_called()
    medium_cb.reset_mock()
    wildcard_cb.reset_mock()

    # 270 s later (300 s total) with unchanged values: always_notify fires alone.
    now += 270.0
    await owner.async_refresh()
    assert owner.connection.async_read_batches.await_args == call(
        packed_read_batches((status, core, air)), defer_reconnect=True, out=None
    )
    always_cb.assert_called_once()
    wildcard_cb.assert_called_once()
    fast_cb.assert_not_called()
    medium_cb.assert_not_called()
    slow_cb.assert_not_called()
    always_cb.reset_mock()
    wildcard_cb.reset_mock()

    # 300 s later with status changed and slow unchanged: always_notify still fires once.
    now += 300.0
    controller.set_words(status=4)
    await owner.async_refresh()
    fast_cb.assert_called_once()
    always_cb.assert_called_once()
    wildcard_cb.assert_called_once()
    medium_cb.assert_not_called()
    slow_cb.assert_not_called()
    fast_cb.reset_mock()
    always_cb.reset_mock()
    wildcard_cb.reset_mock()

    # Immediate manual refresh when no tier is due polls only the fastest tier.
    await owner.async_refresh()
    assert owner.connection.async_read_batches.await_args == call(
        packed_read_batches((status,)), defer_reconnect=True, out=None
    )

    # A slow 0.9 s fetch must not pull slower tiers into the next 1 s tick.
    async def slow_fetch(
        batches: Sequence[PackedReadBatch], **_: object
    ) -> dict[int, int]:
        nonlocal now
        now += 0.9
        return await controller.read_batches(batches)

    owner.connection.async_read_batches.side_effect = slow_fetch
    now += 1.0
    await owner.async_refresh()
    assert owner.connection.async_read_batches.await_args == call(
        packed_read_batches((status,)), defer_reconnect=True, out=None
    )
    # Next tick arrives 0.1 s after completion (HA int(loop.time()) + _microsecond).
    now += 0.1
    await owner.async_refresh()
    assert owner.connection.async_read_batches.await_args == call(
        packed_read_batches((status,)), defer_reconnect=True, out=None
    )


async def test_disable_and_reenable_prunes_stale_data_and_refreshes_new_slow_entity(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prune unsubscribed registers and immediately refresh newly enabled slow entities."""
    entry = make_entry(model=SENSO, state=ConfigEntryState.LOADED)
    await hass.config_entries.async_add(entry)
    owner = FumisAirCoordinator(hass, entry, load_profile(SENSO))
    monkeypatch.setattr(owner._debounced_refresh, "cooldown", 0)  # noqa: SLF001
    try:
        slow_a = owner.catalog["burn_history_1"].register
        slow_b = owner.catalog["burn_history_2"].register
        values = {slow_a: 10, slow_b: 20}

        async def read_batches(
            batches: Sequence[PackedReadBatch], **_: object
        ) -> dict[int, int]:
            return {reg: values[reg] for batch, _ in batches for reg in batch}

        monkeypatch.setattr(
            owner.connection, "async_read_batches", AsyncMock(side_effect=read_batches)
        )
        unsub_a = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (slow_a,))
        )
        unsub_b = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (slow_b,))
        )
        await owner.async_refresh()
        assert owner.data == {slow_a: 10, slow_b: 20}
        assert owner._next_poll["slow"] > 0  # noqa: SLF001

        # Removing slow_b then immediately re-enabling it (before any poll) still
        # prunes stale data and triggers an immediate refresh.
        unsub_b()
        values[slow_b] = 99
        unsub_b2 = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (slow_b,))
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert owner.data[slow_b] == 99

        # Enabling a medium entity while only slow is active drops interval to 30 s
        # and triggers an immediate refresh instead of waiting 30 s.
        medium_reg = owner.catalog["core_temperature"].register
        values[medium_reg] = 55
        unsub_med = owner.async_add_listener(
            Mock(), context=RegisterSubscription("medium", (medium_reg,))
        )
        assert owner.update_interval == timedelta(seconds=30)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert owner.data[medium_reg] == 55

        # Removing all entities then enabling only a slow entity resets interval to 300 s.
        unsub_med()
        unsub_b2()
        unsub_a()
        unsub_a2 = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (slow_a,))
        )
        assert owner.update_interval == timedelta(seconds=300)
        unsub_a2()
    finally:
        await owner.async_shutdown()


async def test_disabling_last_fast_entity_skips_premature_slow_poll(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relaxing update_interval on a scheduled tick must not prematurely poll slow."""
    entry = make_entry(model=AIR, state=ConfigEntryState.LOADED)
    await hass.config_entries.async_add(entry)
    owner = FumisAirCoordinator(hass, entry, load_profile(AIR))
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    try:
        status = owner.catalog["status"].register
        air = owner.catalog["manual_air_intake"].register
        read_batches = AsyncMock(
            side_effect=lambda batches, **_: {
                reg: 0 for batch, _ in batches for reg in batch
            }
        )
        monkeypatch.setattr(owner.connection, "async_read_batches", read_batches)
        unsub_fast = owner.async_add_listener(
            Mock(), context=RegisterSubscription("fast", (status,))
        )
        unsub_slow = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (air,))
        )
        await owner.async_refresh()
        assert read_batches.await_count == 1

        # Remove the last fast listener; the already-scheduled 1 s tick should relax
        # update_interval to 300 s without reading the slow tier early.
        now += 1.0
        unsub_fast()
        await owner._handle_refresh_interval()  # noqa: SLF001
        assert owner.update_interval == timedelta(seconds=300)
        assert read_batches.await_count == 1
        assert status not in owner.data
        unsub_slow()
    finally:
        await owner.async_shutdown()


async def test_pref_disable_polling_skips_auto_refresh_when_enabling_entity(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not auto-poll newly enabled entities when pref_disable_polling is True."""
    entry = make_entry(model=SENSO, state=ConfigEntryState.LOADED)
    await hass.config_entries.async_add(entry)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    owner = FumisAirCoordinator(hass, entry, load_profile(SENSO))
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)
    try:
        slow_reg = owner.catalog["burn_history_1"].register
        owner._next_poll["slow"] = 9999.0  # noqa: SLF001
        unsub = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (slow_reg,))
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        refresh.assert_not_awaited()
        assert owner._next_poll["slow"] == 0.0  # noqa: SLF001
        unsub()
    finally:
        await owner.async_shutdown()


async def test_update_interval_tracks_shortest_active_tier(
    hass: HomeAssistant,
) -> None:
    """Adjust update_interval dynamically to the fastest subscribed tier."""
    entry = make_entry(model=AIR)
    await hass.config_entries.async_add(entry)
    owner = FumisAirCoordinator(hass, entry, load_profile(AIR))
    try:
        assert owner.update_interval == timedelta(seconds=1)
        unsub_slow = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (11265,))
        )
        assert owner.update_interval == timedelta(seconds=300)
        unsub_med = owner.async_add_listener(
            Mock(), context=RegisterSubscription("medium", (10245,))
        )
        assert owner.update_interval == timedelta(seconds=30)
        unsub_fast = owner.async_add_listener(
            Mock(), context=RegisterSubscription("fast", (10497,))
        )
        assert owner.update_interval == timedelta(seconds=1)
        # Adding a slower tier does not slow down an already-faster interval.
        unsub_extra = owner.async_add_listener(
            Mock(), context=RegisterSubscription("slow", (11265,))
        )
        assert owner.update_interval == timedelta(seconds=1)
        unsub_extra()
        unsub_fast()
        # Interval relaxes lazily on the next subscription sync (O(1) on remove).
        owner._ensure_subscriptions()  # noqa: SLF001
        assert owner.update_interval == timedelta(seconds=30)
        unsub_med()
        owner._ensure_subscriptions()  # noqa: SLF001
        assert owner.update_interval == timedelta(seconds=300)
        unsub_slow()
        # Removing the last listener leaves the interval intact while unscheduling timers.
        assert owner.update_interval == timedelta(seconds=300)
        # Adding a wildcard listener without register subscriptions stays at 300 s,
        # and adding a fast entity while it is active reschedules the timer to 1 s.
        unsub_wild = owner.async_add_listener(Mock())
        owner._ensure_subscriptions()  # noqa: SLF001
        assert owner.update_interval == timedelta(seconds=300)
        schedule_refresh = Mock(wraps=owner._schedule_refresh)  # noqa: SLF001
        owner._schedule_refresh = schedule_refresh  # type: ignore[method-assign]  # noqa: SLF001
        unsub_fast_after_wild = owner.async_add_listener(
            Mock(), context=RegisterSubscription("fast", (10497,))
        )
        assert owner.update_interval == timedelta(seconds=1)
        schedule_refresh.assert_called_once()
        unsub_fast_after_wild()
        unsub_wild()
    finally:
        await owner.async_shutdown()


async def test_missing_ble_device_reports_reachability_diagnostics(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explain why no connectable Bluetooth device could be resolved."""
    monkeypatch.setattr(
        coordinator, "async_ble_device_from_address", Mock(return_value=None)
    )
    diagnose = Mock(return_value="No active connectable scanners available")
    monkeypatch.setattr(coordinator, "async_address_reachability_diagnostics", diagnose)
    connection = coordinator.create_register_connection(hass, ADDRESS)
    with pytest.raises(
        FumisAirUnavailableError, match="No active connectable scanners available"
    ):
        await connection.async_read_registers((1,))
    diagnose.assert_called_once_with(
        hass, ADDRESS.upper(), BluetoothReachabilityIntent.CONNECTION
    )


async def test_setup_waits_for_post_disconnect_advertisement(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wait briefly for a post-disconnect advertisement before failing setup."""
    owner = controller.owner
    monkeypatch.setattr(
        coordinator, "async_ble_device_from_address", Mock(return_value=None)
    )
    wait = AsyncMock()
    monkeypatch.setattr(coordinator, "async_process_advertisements", wait)

    await owner.async_setup()
    wait.assert_awaited_once()
    wait_args = wait.await_args.args
    assert wait_args[0] is owner.hass
    assert wait_args[1](Mock()) is True
    assert wait_args[2] == BluetoothCallbackMatcher(
        address=ADDRESS.upper(), connectable=True
    )
    assert wait_args[3] is BluetoothScanningMode.PASSIVE
    assert wait_args[4] == coordinator._STARTUP_ADVERTISEMENT_WAIT_SECONDS  # noqa: SLF001

    # Timeout during the wait falls through to the normal reachability error.
    wait.reset_mock(side_effect=TimeoutError)
    owner.connection.async_read_registers.side_effect = FumisAirUnavailableError(
        "unknown (never seen by any scanner)"
    )
    with rejected(
        "read_failed",
        ConfigEntryNotReady,
        error="unknown (never seen by any scanner)",
    ):
        await owner.async_setup()
    wait.assert_awaited_once()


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
    listener = Mock()
    owner.async_set_updated_data(initial.copy())
    owner.async_add_listener(listener, context=RegisterSubscription("fast", (status,)))

    read = owner.connection.async_read_batches

    async def read_status(
        batches: Sequence[PackedReadBatch], **_: object
    ) -> dict[int, int]:
        assert batches == packed_read_batches((status,))
        if read.await_count <= failures:
            raise error("Temporary read failure")
        return fresh

    async def check_during_delay(_: float) -> None:
        assert owner.last_update_success and owner.data == initial
        listener.assert_not_called()

    read.side_effect = read_status
    sleep = AsyncMock(side_effect=check_during_delay)
    monkeypatch.setattr(coordinator, "asyncio", Mock(wraps=asyncio, sleep=sleep))

    await owner.async_refresh()

    assert owner.last_update_success and owner.data == fresh
    assert read.await_count == failures + 1
    assert sleep.await_args_list == [call(1)] * failures
    listener.assert_called_once()


async def test_multi_batch_retry_preserves_completed_batches(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not re-read already-fetched batches when a later batch times out."""
    owner = controller.owner
    monkeypatch.setattr(coordinator, "_POLL_RETRY_DELAY_SECONDS", 0)
    regs = (10241, 10242, 10243, 10244, 10245, 10246)
    owner.async_add_listener(Mock(), context=RegisterSubscription("fast", regs))
    calls: list[tuple[int, ...]] = []

    async def read_partial(
        batches: Sequence[PackedReadBatch],
        *,
        out: dict[int, int] | None = None,
        **_: object,
    ) -> dict[int, int]:
        flat = tuple(reg for batch, _ in batches for reg in batch)
        calls.append(flat)
        assert out is not None
        if len(calls) == 1:
            for reg in batches[0][0]:
                out[reg] = reg
            raise TimeoutError("Batch 2 timed out")
        for reg in flat:
            out[reg] = reg
        return out

    owner.connection.async_read_batches.side_effect = read_partial
    await owner.async_refresh()
    assert owner.last_update_success
    assert calls == [regs, (10246,)]
    assert owner.data == {reg: reg for reg in regs}


async def test_poll_without_entities_reads_nothing(controller: Controller) -> None:
    """An empty subscription table skips BLE entirely."""
    owner = controller.owner
    await owner.async_refresh()
    assert owner.last_update_success and owner.data == {}
    owner.connection.async_read_batches.assert_not_awaited()


async def test_poll_fails_fast_on_protocol_error(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not retry deterministic protocol errors, and back off reconnects."""
    owner = controller.owner
    client = connected_client()
    client.read_gatt_char.return_value = b""
    owner.connection = RegisterConnection(
        AsyncMock(return_value=client), settle_seconds=0
    )
    owner.update_interval = timedelta(seconds=1)
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("fast", (owner.catalog["status"].register,)),
    )
    sleep = AsyncMock()
    monkeypatch.setattr(coordinator, "asyncio", Mock(wraps=asyncio, sleep=sleep))

    await owner.async_refresh()
    assert not owner.last_update_success
    assert isinstance(owner.last_exception, UpdateFailed)
    assert owner.last_exception.retry_after == 5
    assert owner.connection.reconnect_delay > 0
    client.read_gatt_char.assert_awaited_once()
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
    register = owner.catalog["status"].register
    owner.async_add_listener(Mock(), context=RegisterSubscription("fast", (register,)))
    data = {register: controller.registers[register]}
    for result, available, needs_repair in (
        (TimeoutError(), False, False),
        (FumisAirPairingError(), False, False),
        (data, True, False),
        (FumisAirPairingError(), False, False),
        (FumisAirPairingError(deferred=True), False, False),
        (FumisAirPairingError(), False, True),
        (data, True, False),
    ):
        owner.connection.async_read_batches.side_effect = (
            result if isinstance(result, Exception) else [result]
        )
        await owner.async_refresh()
        assert owner.last_update_success is available
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert (issue is not None) is needs_repair
        if issue is not None:
            assert issue.translation_key == "pairing_required"
            assert issue.config_entry_id == entry.entry_id
            assert not issue.translation_placeholders


@pytest.mark.usefixtures("skip_poll_retry_delay")
@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_connection_outage_and_recovery_notifies_all_tiers(
    controller: Controller, caplog: pytest.LogCaptureFixture, error: type[Exception]
) -> None:
    """An outage marks every tier unavailable and recovery refreshes all tiers."""
    owner = controller.owner
    caplog.set_level(logging.INFO, logger=coordinator.__name__)
    status = owner.catalog["status"].register
    air = owner.catalog["manual_air_intake"].register
    data = {status: 0, air: 50}
    controller.set_words(status=0, manual_air_intake=50)
    fast_cb, slow_cb = Mock(), Mock()
    owner.async_add_listener(fast_cb, context=RegisterSubscription("fast", (status,)))
    owner.async_add_listener(slow_cb, context=RegisterSubscription("slow", (air,)))
    await owner.async_refresh()
    fast_cb.reset_mock()
    slow_cb.reset_mock()

    read = owner.connection.async_read_batches
    read.side_effect = error("Bluetooth link lost")
    await owner.async_refresh()
    assert not owner.last_update_success
    assert isinstance(owner.last_exception, UpdateFailedUnreachable)
    assert owner.last_exception.translation_domain == DOMAIN
    assert owner.last_exception.translation_key == "read_failed"
    assert owner.last_exception.translation_placeholders == {
        "error": "Bluetooth link lost"
    }
    # Repeated timeouts/link errors also record reconnect backoff.
    assert owner.connection.reconnect_delay > 0
    fast_cb.assert_called_once()
    slow_cb.assert_called_once()

    # A final attempt that turns non-retryable does not record extra backoff.
    owner.connection.allow_reconnect()
    read.side_effect = [
        TimeoutError("transient 1"),
        TimeoutError("transient 2"),
        FumisAirUnavailableError("link gone"),
    ]
    await owner.async_refresh()
    assert not owner.last_update_success
    assert owner.connection.reconnect_delay == 0

    # Recovery refreshes all active tiers (including slow) and notifies all listeners.
    owner.connection.allow_reconnect()
    read.side_effect = controller.read_batches
    await owner.async_refresh()
    assert owner.last_update_success and owner.data == data
    assert read.await_args == call(
        packed_read_batches((status, air)), defer_reconnect=True, out=None
    )
    assert fast_cb.call_count == 2
    assert slow_cb.call_count == 2

    messages = [
        message
        for name, level, message in caplog.record_tuples
        if name == coordinator.__name__ and level == logging.INFO
    ]
    assert messages == [
        f"{owner.name} is unavailable: read_failed",
        f"Fetching {owner.name} data recovered",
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
        (
            None,
            BleakError(
                "Bluetooth GATT Error address=AA:BB:CC:DD:EE:FF "
                "handle=37 error=133 description=Error"
            ),
            True,
            UpdateFailedUnreachable,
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
    failed_links = [connect_error] if connect_error is not None else []
    connect = AsyncMock(side_effect=failed_links + [client] * 3)
    owner.connection = RegisterConnection(connect, settle_seconds=0)
    status = owner.catalog["status"].register
    owner.async_add_listener(Mock(), context=RegisterSubscription("fast", (status,)))
    if connect_error is not None:
        # The connector already retried, so the poll does not connect again.
        await owner.async_refresh()
        connect.assert_awaited_once()
        assert type(owner.last_exception) is UpdateFailedUnreachable
        assert owner.connection.reconnect_delay > 0
        owner.connection.allow_reconnect()
    if connect_error is None or expected is UpdateFailed:
        await owner.async_refresh()
        assert owner.connection.reconnect_delay > 0
    assert type(owner.last_exception) is expected
    levels = [
        level for name, level, _ in caplog.record_tuples if name == coordinator.__name__
    ]
    # On connect_error -> UpdateFailed, the coordinator was already unavailable.
    assert levels == (
        [logging.ERROR] if expected is UpdateFailed and connect_error is None else []
    )


async def test_failed_connection_delays_polls_and_sets_retry_after(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wait longer after each failed connection, while commands still connect."""
    owner = controller.owner
    now = 1000.0
    monkeypatch.setattr(ble, "monotonic", lambda: now)
    client = connected_client()
    client.read_gatt_char.return_value = word_frame(0)
    connect = AsyncMock(side_effect=BleakConnectionError("Could not connect"))
    owner.connection = RegisterConnection(connect, settle_seconds=0)
    status = owner.catalog["status"].register
    owner.async_add_listener(Mock(), context=RegisterSubscription("fast", (status,)))
    owner.update_interval = timedelta(seconds=1)

    for delay in (5, 10, 20, 40, 60, 60):
        await owner.async_refresh()
        assert type(owner.last_exception) is UpdateFailedUnreachable
        assert owner.last_exception.retry_after == delay
        # With a 30 s interval, retry_after is only set when delay exceeds 30 s.
        owner.update_interval = timedelta(seconds=30)
        await owner.async_refresh()
        assert owner.last_exception.translation_placeholders == {
            "error": f"Waiting {delay} s before reconnecting"
        }
        assert owner.last_exception.retry_after == (delay if delay > 30 else None)
        owner.update_interval = timedelta(seconds=1)
        now += delay - 0.5
    assert connect.await_count == 6

    owner.update_interval = None
    connect.side_effect = None
    connect.return_value = client
    async with owner.connection.async_transaction():
        pass
    assert connect.await_count == 7
    assert owner.connection.reconnect_delay == 0
    await owner.async_refresh()
    assert owner.last_update_success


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
    (_, advertised, matcher, mode), kwargs = register_callback.call_args
    (_, missing, address), _ = track_unavailable.call_args
    assert address == matcher["address"] == ADDRESS.upper()
    assert matcher["connectable"]
    assert mode is BluetoothScanningMode.PASSIVE
    assert kwargs == {"replay": BluetoothCallbackReplay.DISABLED}

    client = connected_client()
    client.read_gatt_char.return_value = word_frame(0)
    unavailable = FumisAirUnavailableError("No connectable Bluetooth device")
    connect = AsyncMock(side_effect=[unavailable, client])
    owner.connection = RegisterConnection(connect, settle_seconds=0)
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("fast", (owner.catalog["status"].register,)),
    )
    await owner.async_refresh()
    assert not owner.last_update_success

    # A changed advertisement while the controller was never missing keeps the wait.
    advertised(Mock(), BluetoothChange.ADVERTISEMENT)
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    assert owner.connection.reconnect_delay > 0
    connect.assert_awaited_once()

    missing(Mock())
    advertised(Mock(), BluetoothChange.ADVERTISEMENT)
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    assert connect.await_count == 2
    assert owner.last_update_success

    # When already healthy, re-advertisement does not poll.
    missing(Mock())
    advertised(Mock(), BluetoothChange.ADVERTISEMENT)
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    assert connect.await_count == 2

    # Pairing failures also recover immediately on re-advertisement.
    client.read_gatt_char.side_effect = [
        BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION),
        word_frame(0),
    ]
    client.pair.side_effect = [BleakError("No passkey"), None]
    connect.side_effect = [client, client]
    await owner.async_refresh()
    assert not owner.last_update_success
    assert owner._needs_recovery()  # noqa: SLF001
    missing(Mock())
    advertised(Mock(), BluetoothChange.ADVERTISEMENT)
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    assert owner.last_update_success

    # A non-pairing protocol error is not treated as recoverable on re-advertisement.
    client.read_gatt_char.side_effect = None
    client.read_gatt_char.return_value = b""
    await owner.async_refresh()
    assert not owner.last_update_success
    assert not owner._needs_recovery()  # noqa: SLF001


async def test_controller_return_during_in_flight_poll_triggers_recovery(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-advertisement arriving during a failing in-flight poll still recovers immediately."""
    owner = controller.owner
    register_callback = Mock(return_value=Mock(return_value=None))
    track_unavailable = Mock(return_value=Mock(return_value=None))
    monkeypatch.setattr(coordinator, "async_register_callback", register_callback)
    monkeypatch.setattr(coordinator, "async_track_unavailable", track_unavailable)
    owner.async_track_advertisements()
    (_, advertised, _, _), _ = register_callback.call_args
    (_, missing, _), _ = track_unavailable.call_args

    status = owner.catalog["status"].register
    owner.async_add_listener(Mock(), context=RegisterSubscription("fast", (status,)))
    in_flight = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def read_batches(
        batches: Sequence[PackedReadBatch], **_: object
    ) -> dict[int, int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            in_flight.set()
            await release.wait()
            owner.connection.record_backoff()
            raise FumisAirUnavailableError("link dropped")
        return {status: 0}

    owner.connection.async_read_batches.side_effect = read_batches
    poll = asyncio.create_task(owner.async_refresh())
    async with asyncio.timeout(2):
        await in_flight.wait()
        missing(Mock())
        advertised(Mock(), BluetoothChange.ADVERTISEMENT)
        release.set()
        await poll
        await owner.hass.async_block_till_done(wait_background_tasks=True)
    assert calls == 2
    assert owner.last_update_success
    assert owner.connection.reconnect_delay == 0.0


async def test_quick_second_refresh_waits_only_briefly(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refresh again after the short cooldown as a background task."""
    owner = controller.owner
    assert owner._debounced_refresh.cooldown == 1  # noqa: SLF001
    assert owner._debounced_refresh._background is True  # noqa: SLF001
    monkeypatch.setattr(owner._debounced_refresh, "cooldown", 0.02)  # noqa: SLF001
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("slow", (owner.catalog["status"].register,)),
    )
    read = owner.connection.async_read_batches
    await owner.async_request_refresh()
    await owner.async_request_refresh()
    assert read.await_count == 1
    async with asyncio.timeout(1):
        while read.await_count < 2:
            await asyncio.sleep(0.01)


async def test_unload_cancels_debounced_refresh_stuck_in_connect(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel an in-flight debounced reconnect on unload without hanging."""
    owner = controller.owner
    entry = owner.config_entry
    monkeypatch.setattr(owner._debounced_refresh, "cooldown", 0.01)  # noqa: SLF001
    monkeypatch.setattr(protocol, "REGISTER_SETTLE_SECONDS", 0)
    connecting = asyncio.Event()
    cancelled = False
    first_client = connected_client()
    first_client.read_gatt_char.return_value = word_frame(0)
    connect_calls = 0

    async def connect() -> BleakClientWithServiceCache:
        nonlocal connect_calls, cancelled
        connect_calls += 1
        if connect_calls == 1:
            return first_client
        connecting.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled = True
            raise
        raise AssertionError("unreachable")

    owner.connection = RegisterConnection(connect, settle_seconds=0)
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("slow", (owner.catalog["status"].register,)),
    )
    await owner.async_request_refresh()
    # Passive drop forces the debounced second refresh into connect().
    first_client.is_connected = False
    await owner.async_request_refresh()
    async with asyncio.timeout(2):
        await connecting.wait()
        await entry._async_process_on_unload(owner.hass)  # noqa: SLF001
    assert cancelled
    first_client.disconnect.assert_awaited_once()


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
    """Reject invalid values; show the read-back value, then refresh slower tiers."""
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    owner.async_add_listener(
        Mock(), context=RegisterSubscription("slow", (item.register,))
    )
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)
    if error is None:
        controller.write.side_effect = lambda *_, **__: controller.registers.update(
            {item.register: 3}
        )
        await owner.async_set_control(item, value)
        controller.assert_writes((1, 3))
        assert controller.guarded_read.await_args == call(
            controller.write.await_args.args[0],
            {item.register},
            settle_seconds=owner.connection.settle_seconds,
            address_char=protocol.CHARACTERISTIC_ADDRESS_UUID,
            data_char=protocol.CHARACTERISTIC_DATA_UUID,
        )
        assert owner.data == {item.register: 3}
        await owner.hass.async_block_till_done(wait_background_tasks=True)
        # Standalone settings already read back their register; no full refresh needed.
        refresh.assert_not_called()
    else:
        with rejected(error):
            await owner.async_set_control(item, value)
        controller.write.assert_not_awaited()
        refresh.assert_not_called()


async def test_read_back_overrides_an_earlier_reading_of_a_running_poll(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write interleaving between poll batches keeps its read-back and lock safety."""
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    # Six registers force a two-frame poll so the write can acquire the real lock
    # between frame 1 (which already read item.register) and frame 2.
    extra_registers = (10, 11, 12, 13, 14)
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("slow", (item.register, *extra_registers)),
    )
    words = {item.register: 1, **dict.fromkeys(extra_registers, 0)}
    first_batch_done, release_second_batch = asyncio.Event(), asyncio.Event()
    in_flight = 0
    max_concurrent = 0
    batches_read = 0

    client = connected_client()
    owner.connection = RegisterConnection(
        AsyncMock(return_value=client), settle_seconds=0
    )

    async def read_batch(
        _: BleakClient,
        registers: Iterable[int],
        frame: bytes,
        *,
        out: dict[int, int] | None = None,
        **__: object,
    ) -> dict[int, int]:
        nonlocal batches_read, in_flight, max_concurrent
        in_flight += 1
        max_concurrent = max(max_concurrent, in_flight)
        try:
            batches_read += 1
            batch_data = {reg: words.get(reg, 0) for reg in registers}
            if out is not None:
                out.update(batch_data)
                return out
            return batch_data
        finally:
            in_flight -= 1
            if batches_read == 1:
                first_batch_done.set()

    async def read_registers_guarded(
        _: BleakClient, registers: Iterable[int], **__: object
    ) -> dict[int, int]:
        nonlocal in_flight, max_concurrent
        in_flight += 1
        max_concurrent = max(max_concurrent, in_flight)
        try:
            return {reg: words.get(reg, 0) for reg in registers}
        finally:
            in_flight -= 1

    async def write_guarded(
        _: BleakClient, address: bytes, value: bytes, **__: object
    ) -> None:
        nonlocal in_flight, max_concurrent
        in_flight += 1
        max_concurrent = max(max_concurrent, in_flight)
        try:
            words[int.from_bytes(address[:2])] = int.from_bytes(value[:2])
        finally:
            in_flight -= 1

    real_read_batch = owner.connection._async_read_batch  # noqa: SLF001

    async def paced_read_batch(
        batch: tuple[int, ...], frame: bytes, **kwargs: object
    ) -> dict[int, int]:
        if batches_read == 1:
            await release_second_batch.wait()
        return await real_read_batch(batch, frame, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ble, "read_encoded_batch", read_batch)
    monkeypatch.setattr(owner.connection, "_async_read_batch", paced_read_batch)
    monkeypatch.setattr(ble, "read_registers", read_registers_guarded)
    monkeypatch.setattr(ble, "write_encoded_register", write_guarded)

    poll = asyncio.create_task(owner.async_refresh())
    async with asyncio.timeout(2):
        await first_batch_done.wait()
        await owner.async_set_control(item, 0.3)
        # Mid-poll invalidation must survive the in-flight poll finishing.
        owner.async_mark_tier_due("slow")
        # Apply a second read-back while the same poll is still in flight.
        owner._async_apply_read_back({item.register: 4})  # noqa: SLF001
        owner._async_apply_read_back({item.register: 4})  # noqa: SLF001
        assert owner.data == {item.register: 4}
        release_second_batch.set()
        await poll
        await owner.hass.async_block_till_done(wait_background_tasks=True)
    assert max_concurrent == 1
    assert owner.last_update_success
    assert owner.data[item.register] == 4
    assert owner._next_poll["slow"] == 0.0  # noqa: SLF001

    # The next poll publishes its own reading again.
    words[item.register] = 5
    await owner.async_refresh()
    assert owner.data[item.register] == 5


@pytest.mark.parametrize(
    ("model", "entity_key", "value", "expected_write", "read_encrypted"),
    [
        (SENSO, "display_brightness", "high", (7694, 75), False),
        (AIR, "primary_air_flap_position_off", 0.3, (1, 3), False),
        (AIR, "primary_air_flap_position_off", 0.3, (1, 3), True),
    ],
)
async def test_control_write_pairs_once_on_unencrypted_link(
    controller: Controller,
    entity_key: str,
    value: float | str,
    expected_write: tuple[int, int],
    *,
    read_encrypted: bool,
) -> None:
    """Pair and retry when a write transaction hits INSUFFICIENT_ENCRYPTION."""
    owner = controller.owner
    item = owner.catalog[entity_key]
    encrypted = False
    error = BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION)
    client = connected_client()

    async def do_pair() -> None:
        nonlocal encrypted
        encrypted = True

    client.pair = AsyncMock(side_effect=do_pair)
    owner.connection = RegisterConnection(
        AsyncMock(return_value=client), settle_seconds=0
    )

    async def guarded_read(
        c: BleakClient, regs: Iterable[int], **__: object
    ) -> dict[int, int]:
        if not encrypted and not read_encrypted:
            raise error
        return await controller.read(regs)

    async def guarded_write(
        c: BleakClient, address: bytes, val: bytes, **__: object
    ) -> None:
        if not encrypted:
            raise error

    controller.guarded_read.side_effect = guarded_read
    controller.write.side_effect = guarded_write

    await owner.async_set_control(item, value)
    client.pair.assert_awaited_once()
    assert controller.write.await_args == call(
        client,
        word_frame(expected_write[0]),
        word_frame(expected_write[1]),
        settle_seconds=0,
        address_char=protocol.CHARACTERISTIC_ADDRESS_UUID,
        data_char=protocol.CHARACTERISTIC_DATA_UUID,
    )

    # A non-pairing BleakError propagates directly without calling pair() again.
    client.pair.reset_mock()
    non_pairing = BleakError("GATT write rejected")
    controller.guarded_read.side_effect = non_pairing
    controller.write.side_effect = non_pairing
    with rejected("write_failed", HomeAssistantError, error="GATT write rejected"):
        await owner.async_set_control(item, value)
    client.pair.assert_not_awaited()


async def test_mid_poll_unsubscribe_updates_interval_and_drops_stale_data(
    controller: Controller,
) -> None:
    """Syncing mid-poll subscription removals keeps interval and data consistent."""
    owner = controller.owner
    owner.update_interval = timedelta(seconds=1)
    status = owner.catalog["status"].register
    air = owner.catalog["manual_air_intake"].register
    controller.set_words(status=2, manual_air_intake=50)
    unsub_fast = owner.async_add_listener(
        Mock(), context=RegisterSubscription("fast", (status,))
    )
    owner.async_add_listener(Mock(), context=RegisterSubscription("slow", (air,)))
    await owner.async_refresh()
    assert owner.update_interval == timedelta(seconds=1)
    assert status in owner.data

    async def read_while_unsubscribing(
        batches: Sequence[PackedReadBatch], **kwargs: object
    ) -> dict[int, int]:
        result = await controller.read_batches(batches, **kwargs)
        unsub_fast()
        return result

    owner.connection.async_read_batches.side_effect = read_while_unsubscribing
    await owner.async_refresh()
    assert owner.update_interval == timedelta(seconds=300)
    assert status not in owner.data
    assert owner.data == {air: 50}


async def test_notify_registers_isolates_listener_errors_and_stale_always(
    controller: Controller, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing listener must not block sibling notifications or crash dispatch."""
    caplog.set_level(logging.ERROR, logger=coordinator.__name__)
    owner = controller.owner
    status = owner.catalog["status"].register
    failing = Mock(side_effect=RuntimeError("Listener exploded"))
    healthy = Mock()
    owner.async_add_listener(failing, context=RegisterSubscription("fast", (status,)))
    owner.async_add_listener(healthy, context=RegisterSubscription("fast", (status,)))

    owner._async_notify_registers((status,), polled_always=(99999,))  # noqa: SLF001
    failing.assert_called_once()
    healthy.assert_called_once()
    assert any("Unexpected error updating listener" in msg for msg in caplog.messages)


async def test_post_write_refresh_targets_affected_tier_and_packs_fast(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refresh only affected tiers after a write, packing fast only when free."""
    owner = controller.owner
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    status = owner.catalog["status"].register
    draft = owner.catalog["draft"].register
    core = owner.catalog["core_temperature"].register
    air = owner.catalog["manual_air_intake"]
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)

    # 1 medium + 2 fast = 3 regs (1 frame) -> fast resets to 0.0; slow stays untouched.
    owner.async_add_listener(
        Mock(), context=RegisterSubscription("fast", (status, draft))
    )
    owner.async_add_listener(Mock(), context=RegisterSubscription("medium", (core,)))
    owner.async_add_listener(
        Mock(), context=RegisterSubscription("slow", (air.register,))
    )
    owner._next_poll["fast"] = now + 1.0  # noqa: SLF001
    owner._next_poll["slow"] = now + 300.0  # noqa: SLF001
    await owner.async_set_control(air, 50)
    assert owner._next_poll["medium"] == 0.0  # noqa: SLF001
    assert owner._next_poll["fast"] == 0.0  # noqa: SLF001
    assert owner._next_poll["slow"] == now + 300.0  # noqa: SLF001

    # 5 medium regs (1 frame) + 2 fast (7 = 2 frames) must NOT pull fast in.
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("medium", (10241, 10242, 10244, 10248)),
    )
    owner._next_poll["fast"] = now + 1.0  # noqa: SLF001
    await owner.async_set_control(air, 60)
    assert owner._next_poll["fast"] == now + 1.0  # noqa: SLF001


async def test_unload_cancels_background_refresh_and_shuts_down(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Background post-write refreshes cancel on unload without hanging."""
    owner = controller.owner
    entry = owner.config_entry
    air = owner.catalog["manual_air_intake"]
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription(
            "medium", (owner.catalog["core_temperature"].register,)
        ),
    )

    refresh_started = asyncio.Event()
    cancelled = False

    async def stuck_refresh() -> None:
        nonlocal cancelled
        refresh_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.setattr(owner, "async_request_refresh", stuck_refresh)
    await owner.async_set_control(air, 50)
    async with asyncio.timeout(2):
        await refresh_started.wait()
        await entry._async_process_on_unload(owner.hass)  # noqa: SLF001
    assert cancelled
    assert owner._shutdown_requested  # noqa: SLF001


async def test_failed_read_back_keeps_the_write(
    controller: Controller,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Report a sent write as done and leave its value to the following refresh."""
    caplog.set_level(logging.DEBUG, logger=coordinator.__name__)
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    owner.async_add_listener(
        Mock(), context=RegisterSubscription("slow", (item.register,))
    )
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)

    async def read(
        client: BleakClient, registers: Iterable[int], **__: object
    ) -> dict[int, int]:
        if item.register in registers:
            raise BleakError("Read back failed")
        return await controller.read(registers)

    controller.guarded_read.side_effect = read
    await owner.async_set_control(item, 0.3)
    controller.assert_writes((1, 3))
    controller.write.await_args.args[0].disconnect.assert_awaited_once()
    assert (
        "Could not read back primary_air_flap_position_off after writing it: "
        "Read back failed"
    ) in caplog.messages
    assert owner.data == {}
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()

    # When a button's read-back fails, all tiers holding its mirror registers mark due.
    reset_events = owner.catalog["reset_event_records"]
    overheat_count = owner.catalog["overheating_event_count"].register
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("fast", (owner.catalog["status"].register,)),
    )
    owner.async_add_listener(
        Mock(), context=RegisterSubscription("slow", (overheat_count,))
    )
    owner._next_poll["slow"] = 9999.0  # noqa: SLF001
    refresh.reset_mock()

    async def fail_mirror_read(
        client: BleakClient, registers: Iterable[int], **__: object
    ) -> dict[int, int]:
        if overheat_count in registers:
            raise BleakError("Mirror read-back failed")
        return await controller.read(registers)

    controller.guarded_read.side_effect = fail_mirror_read
    await owner.async_set_control(reset_events)
    assert owner._next_poll["slow"] == 0.0  # noqa: SLF001
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()


async def test_read_back_does_not_restore_a_failed_coordinator(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep a failed coordinator unavailable and still schedule recovery refresh."""
    owner = controller.owner
    item = owner.catalog["primary_air_flap_position_off"]
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("fast", (owner.catalog["status"].register,)),
    )
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)
    owner.async_set_update_error(UpdateFailed("Controller offline"))
    await owner.async_set_control(item, 0.3)
    assert not owner.last_update_success
    assert owner.data == {}
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()
    # Unsubscribed read-back registers are ignored cleanly.
    owner._async_apply_read_back({9999: 1})  # noqa: SLF001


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
    ("model", "control", "value", "current", "expected", "needs_pre_read"),
    [
        (SENSO, "automatic_air_intake", False, 0x100 | 60, 60, True),
        (SENSO, "automatic_air_intake", False, 0x100, 20, True),
        (SENSO, "automatic_air_intake", False, 0xFFFF, 20, True),
        (AIR, "automatic_air_intake", False, 60, 0, False),
        (SENSO, "automatic_air_intake", True, 60, 0x100 | 20, False),
        (SENSO, "automatic_air_intake", True, 0xFFFF, 0x100 | 20, False),
        (SENSO, "manual_air_intake", 25, 0xFFFF, 40, False),
        (AIR, "manual_air_intake", 25, 60, 25, False),
    ],
)
async def test_air_control(
    controller: Controller,
    control: str,
    value: float,
    current: int,
    expected: int,
    *,
    needs_pre_read: bool,
) -> None:
    """Encode air-control writes permissively and skip unnecessary pre-reads."""
    owner = controller.owner
    item = owner.catalog[control]
    controller.registers[item.register] = current
    await owner.async_set_control(item, value)
    controller.assert_writes((11265, expected))
    if needs_pre_read:
        controller.guarded_read.assert_awaited_once()
    else:
        controller.guarded_read.assert_not_awaited()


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
    owner.async_add_listener(
        Mock(), context=RegisterSubscription("medium", (remaining.register,))
    )
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)
    await owner.async_set_control(reset_button)
    controller.assert_writes((11020, 72), (11022, 2))
    controller.write.await_args.args[0].disconnect.assert_not_awaited()
    settle = owner.connection.settle_seconds
    assert controller.guarded_read.await_args_list == [
        call(
            controller.write.await_args.args[0],
            (
                owner.catalog["status"].register,
                owner.catalog["sensor_error"].register,
                owner.catalog["flue_gas_temperature"].register,
                reset_button.register,
            ),
            settle_seconds=settle,
            address_char=protocol.CHARACTERISTIC_ADDRESS_UUID,
            data_char=protocol.CHARACTERISTIC_DATA_UUID,
        ),
        call(
            controller.write.await_args.args[0],
            {remaining.register},
            settle_seconds=settle,
            address_char=protocol.CHARACTERISTIC_ADDRESS_UUID,
            data_char=protocol.CHARACTERISTIC_DATA_UUID,
        ),
    ]
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    # Read-back already updated service_time_remaining; no extra poll needed.
    refresh.assert_not_called()


@pytest.mark.parametrize("model", [SENSO])
async def test_mirror_register_read_back_updates_linked_entities(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Controls with refresh_registers read back mirrored registers in one frame."""
    owner = controller.owner
    fuel = owner.catalog["fuel_type"]
    selected = owner.catalog["selected_fuel_profile"]
    controller.set_words(fuel_profile_count=3, fuel_type=1, selected_fuel_profile=1)
    owner.async_add_listener(
        Mock(), context=RegisterSubscription("slow", (fuel.register, selected.register))
    )
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)

    def apply_write(_: object, address: bytes, value: bytes, **__: object) -> None:
        if int.from_bytes(address[:2]) == fuel.write_command:
            word = int.from_bytes(value[:2])
            controller.registers[fuel.register] = word
            controller.registers[selected.register] = word

    controller.write.side_effect = apply_write
    await owner.async_set_control(fuel, "hard_wood")
    assert owner.data == {fuel.register: 2, selected.register: 2}
    refresh.assert_not_called()


@pytest.mark.parametrize("model", [SENSO])
async def test_factory_reset_disconnects_without_reconnecting(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release the link after factory reset and mark all tiers due for the next poll."""
    owner = controller.owner
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription(
            "medium", (owner.catalog["core_temperature"].register,)
        ),
    )
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription(
            "slow", (owner.catalog["controller_heat_output"].register,)
        ),
    )
    for tier in coordinator.POLL_INTERVALS:
        owner._next_poll[tier] = 9999.0  # noqa: SLF001
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)
    await owner.async_set_control(owner.catalog["factory_reset"])
    controller.assert_writes((11023, 1))
    controller.write.await_args.args[0].disconnect.assert_awaited_once()
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_not_awaited()
    owner.connection.async_read_batches.assert_not_awaited()
    assert all(
        owner._next_poll[tier] == 0.0  # noqa: SLF001
        for tier in coordinator.POLL_INTERVALS
    )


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
        controls,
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
async def test_maintenance_temperature_fallback_name_when_untranslated(
    controller: Controller,
    reset_button: ControllerEntityMetadata,
) -> None:
    """Fall back to a formatted entity key when no entity translation exists."""
    owner = controller.owner
    temperature = owner.catalog["core_temperature"]
    owner.catalog = {
        **owner.catalog,
        temperature.entity_key: replace(temperature, entity_key="backup_probe"),
    }
    controller.set_words(core_temperature=63)
    with rejected(
        "maintenance_temperature_outside_limits",
        sensor_name="Backup probe",
        temperature="63",
        minimum="0",
        maximum="50",
    ):
        await controller.owner.async_set_control(reset_button)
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
async def test_heat_output_reference_skips_temperature_reads(
    controller: Controller,
) -> None:
    """Allow the reporting setting without reading either live temperature."""
    owner = controller.owner
    controller.set_words(core_temperature=63, firebox_temperature=63)
    await owner.async_set_control(owner.catalog["heat_output_reference"], 12.3)
    controller.assert_writes((7696, 123))
    controller.guarded_read.assert_awaited_once_with(
        controller.write.await_args.args[0],
        (owner.catalog["status"].register, owner.catalog["sensor_error"].register),
        settle_seconds=owner.connection.settle_seconds,
        address_char=protocol.CHARACTERISTIC_ADDRESS_UUID,
        data_char=protocol.CHARACTERISTIC_DATA_UUID,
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

    async def write_frames(_: BleakClient, *frames: bytes, **__: object) -> None:
        if frames != stop:
            started.set()

    controller.write.side_effect = write_frames
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription("fast", (owner.catalog["status"].register,)),
    )
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    async with asyncio.timeout(2):
        await started.wait()
        assert owner.active_actuator_channel == 1
        controller.set_words(flue_gas_temperature=80)
        await owner.async_refresh()
        assert owner.last_update_success
        await owner.async_set_control(actuator, "off")
        await task
    assert owner.active_actuator_channel == 0
    controller.assert_writes((11268, 0x11F4), (11268, 0))


async def test_actuator_off_surfaces_failed_stop_error(
    controller: Controller,
) -> None:
    """Surface stop failures to an interrupting Off caller as well as the starter."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    started = asyncio.Event()
    stop = (word_frame(11268), word_frame(0))

    async def write_frames(_: BleakClient, *frames: bytes, **__: object) -> None:
        if frames == stop:
            assert owner.active_actuator_channel == 1
            raise TimeoutError("Stop failed")
        started.set()

    controller.write.side_effect = write_frames
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    async with asyncio.timeout(2):
        await started.wait()
        with rejected("actuator_test_stop_failed", HomeAssistantError):
            await owner.async_set_control(actuator, "off")
        with rejected("actuator_test_stop_failed", HomeAssistantError):
            await task
    assert owner.active_actuator_channel == 0

    # A later standalone Off must not leak the earlier test's failed stop error.
    first_off_started, release_off = asyncio.Event(), asyncio.Event()

    async def slow_standalone_stop(
        _: BleakClient, *frames: bytes, **__: object
    ) -> None:
        if not first_off_started.is_set():
            first_off_started.set()
            await release_off.wait()

    controller.write.side_effect = slow_standalone_stop
    first_off = asyncio.create_task(owner.async_set_control(actuator, "off"))
    async with asyncio.timeout(2):
        await first_off_started.wait()
        second_off = asyncio.create_task(owner.async_set_control(actuator, "off"))
        await asyncio.sleep(0)
        release_off.set()
        await asyncio.gather(first_off, second_off)


async def test_actuator_stops_even_if_status_listener_raises_on_start(
    controller: Controller,
) -> None:
    """A broken status listener must not prevent the actuator test stop command."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    settings = {**owner.profile.protocol["actuator_test"], "duration_seconds": 0}
    owner.profile = replace(
        owner.profile, protocol={**owner.profile.protocol, "actuator_test": settings}
    )
    owner.async_add_listener(
        Mock(side_effect=RuntimeError("Broken status listener")),
        context=RegisterSubscription("fast", (owner.catalog["status"].register,)),
    )
    await owner.async_set_control(actuator, "motor_1")
    assert owner.active_actuator_channel == 0
    controller.assert_writes((11268, 0x11F4), (11268, 0))


async def test_unload_stops_running_actuator_test(controller: Controller) -> None:
    """Send the stop command before unloading closes the connection."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    started = asyncio.Event()
    stop = (word_frame(11268), word_frame(0))

    async def write_frames(_: BleakClient, *frames: bytes, **__: object) -> None:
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


async def test_unload_cancels_pre_start_actuator_connect(
    controller: Controller,
) -> None:
    """Cancel a stuck pre-start connect on unload instead of waiting on _lock."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    connecting = asyncio.Event()

    async def stuck_connect() -> BleakClientWithServiceCache:
        connecting.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    owner.connection = RegisterConnection(stuck_connect, settle_seconds=0)
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    async with asyncio.timeout(2):
        await connecting.wait()
        await owner.async_shutdown()
        with pytest.raises(asyncio.CancelledError):
            await task
    controller.write.assert_not_awaited()
    assert owner.active_actuator_channel == 0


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
    controller.guarded_read.assert_awaited_once()


async def test_actuator_stop_before_start_skips_energizing(
    controller: Controller,
) -> None:
    """Do not energize an output if Off or unload arrives during pre-start reads."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    reading, release = asyncio.Event(), asyncio.Event()

    async def slow_read(
        client: BleakClient, registers: Iterable[int], **__: object
    ) -> dict[int, int]:
        reading.set()
        await release.wait()
        return await controller.read_in_transaction(client, registers)

    controller.guarded_read.side_effect = slow_read
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    async with asyncio.timeout(2):
        await reading.wait()
        stop = asyncio.create_task(owner.async_set_control(actuator, "off"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(task, stop)
    controller.write.assert_not_awaited()
    assert owner.active_actuator_channel == 0


async def test_actuator_cancellation_still_stops_output(
    controller: Controller,
) -> None:
    """Reject a second test and let the active output stop across repeated cancels."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    started, stopping, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    stop = (word_frame(11268), word_frame(0))

    async def write_frames(_: BleakClient, *frames: bytes, **__: object) -> None:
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
            await asyncio.sleep(0)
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
    assert controller.write.await_args == call(
        ANY_CLIENT,
        *stop,
        settle_seconds=owner.connection.settle_seconds,
        address_char=protocol.CHARACTERISTIC_ADDRESS_UUID,
        data_char=protocol.CHARACTERISTIC_DATA_UUID,
    )


@pytest.mark.parametrize(
    "start_error",
    [TimeoutError("Lost ACK"), asyncio.CancelledError()],
    ids=["timeout", "cancelled"],
)
async def test_actuator_start_write_failure_still_sends_stop(
    controller: Controller, start_error: BaseException
) -> None:
    """Attempt a stop command if start fails after the frame may have been sent."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    controller.write.side_effect = [start_error, None]

    if isinstance(start_error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await owner.async_set_control(actuator, "motor_1")
    else:
        with rejected("write_failed", HomeAssistantError, error="Lost ACK"):
            await owner.async_set_control(actuator, "motor_1")

    assert owner.active_actuator_channel == 0
    controller.assert_writes((11268, 0x11F4), (11268, 0))


async def test_actuator_deterministic_errors_skip_unnecessary_stop_retries(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skip stop on deterministic start rejection, and fail fast on non-retryable stop."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    settings = {**owner.profile.protocol["actuator_test"], "duration_seconds": 0}
    owner.profile = replace(
        owner.profile, protocol={**owner.profile.protocol, "actuator_test": settings}
    )

    # Deterministic GATT error on start must not trigger stop or mask the real error.
    gatt_error = BleakGATTProtocolError(BleakGATTProtocolErrorCode.WRITE_NOT_PERMITTED)
    controller.write.side_effect = gatt_error
    with rejected("write_failed", HomeAssistantError):
        await owner.async_set_control(actuator, "motor_1")
    controller.assert_writes((11268, 0x11F4))

    # Non-retryable error during stop breaks after 1 attempt and still schedules medium refresh.
    controller.write.reset_mock()
    owner.async_add_listener(
        Mock(),
        context=RegisterSubscription(
            "medium", (owner.catalog["core_temperature"].register,)
        ),
    )
    owner._next_poll["medium"] = 9999.0  # noqa: SLF001
    refresh = AsyncMock()
    monkeypatch.setattr(owner, "async_request_refresh", refresh)
    controller.write.side_effect = [None, gatt_error]
    with rejected("actuator_test_stop_failed", HomeAssistantError):
        await owner.async_set_control(actuator, "motor_1")
    controller.assert_writes((11268, 0x11F4), (11268, 0))
    assert owner._next_poll["medium"] == 0.0  # noqa: SLF001
    await owner.hass.async_block_till_done(wait_background_tasks=True)
    refresh.assert_awaited_once()


async def test_actuator_shutdown_bounds_stuck_stop_reconnect(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cap shutdown wait for a stuck stop reconnect so entry unload stays under 10 s."""
    owner = controller.owner
    actuator = owner.catalog["actuator_test"]
    monkeypatch.setattr(controls, "_SHUTDOWN_STOP_TIMEOUT_SECONDS", 0.02)
    started = asyncio.Event()
    reconnecting = asyncio.Event()
    first = connected_client()
    connect_calls = 0

    async def connect() -> BleakClientWithServiceCache:
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            return first
        reconnecting.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    owner.connection = RegisterConnection(connect, settle_seconds=0)

    async def write_frames(_: BleakClient, *frames: bytes, **__: object) -> None:
        if frames != (word_frame(11268), word_frame(0)):
            first.is_connected = False
            started.set()

    controller.write.side_effect = write_frames
    task = asyncio.create_task(owner.async_set_control(actuator, "motor_1"))
    async with asyncio.timeout(2):
        await started.wait()
        await owner.async_shutdown()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert reconnecting.is_set()
    assert owner.active_actuator_channel == 0
