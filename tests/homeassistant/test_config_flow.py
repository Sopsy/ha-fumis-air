"""Test Fumis AIR configuration using the Home Assistant flow engine."""

import json
import logging
import struct
from unittest.mock import AsyncMock, MagicMock, Mock

from aiohttp.web import Request
from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError, BleakGATTProtocolError, BleakGATTProtocolErrorCode
import pytest
import pytest_asyncio

from custom_components.fumis_air import (
    FumisAirConfigEntry,
    ble,
    config_flow,
    coordinator,
    protocol,
)
from custom_components.fumis_air.const import (
    ADVANCED_CONTROLLER_ACCESS_HIDDEN,
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)
from custom_components.fumis_air.diagnostics import async_get_config_entry_diagnostics
from custom_components.fumis_air.parameters import advertisement_models, load_profile
from homeassistant.auth.models import User
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.components.config.config_entries import (
    OptionManagerFlowIndexView,
    OptionManagerFlowResourceView,
)
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_MODEL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import Unauthorized
from tests.homeassistant.support import ADDRESS as ENTRY_ADDRESS, SENSO, word_frame

ADDRESS = ENTRY_ADDRESS.upper()

pytestmark = pytest.mark.asyncio


def _advertisement(
    name: str = "Senso",
    address: str = ADDRESS,
    *,
    connectable: bool = True,
    service_uuids: tuple[str, ...] = (protocol.SERVICE_UUID,),
) -> Mock:
    """Build a simulated Bluetooth advertisement."""
    advertisement = Mock(
        spec=BluetoothServiceInfoBleak,
        address=address,
        service_uuids=list(service_uuids),
        connectable=connectable,
    )
    advertisement.name = name
    return advertisement


@pytest.fixture
def advertisements(monkeypatch: pytest.MonkeyPatch) -> list[Mock]:
    """Return the mutable list of currently visible advertisements."""
    discovered: list[Mock] = []
    monkeypatch.setattr(
        config_flow, "async_discovered_service_info", lambda *_, **__: discovered
    )
    return discovered


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Mock the Bluetooth backend, leaving GATT validation and reads in place."""
    device = Mock(spec=BLEDevice)
    monkeypatch.setattr(
        coordinator, "async_ble_device_from_address", Mock(return_value=device)
    )
    for register in ("async_register_callback", "async_track_unavailable"):
        monkeypatch.setattr(
            coordinator, register, Mock(return_value=Mock(return_value=None))
        )
    client = Mock(spec=BleakClient, is_connected=True)
    client.read_gatt_char.return_value = word_frame(0)
    monkeypatch.setattr(ble, "establish_connection", AsyncMock(return_value=client))
    monkeypatch.setattr(protocol, "REGISTER_SETTLE_SECONDS", 0)
    return client


async def _submit_form(
    hass: HomeAssistant, form: ConfigFlowResult, **data: str
) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_configure(form["flow_id"], data)


async def _discover(hass: HomeAssistant, advertisement: Mock) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=advertisement
    )


@pytest_asyncio.fixture(params=[SOURCE_USER, SOURCE_BLUETOOTH])
async def confirmation(
    hass: HomeAssistant, advertisements: list[Mock], request: pytest.FixtureRequest
) -> ConfigFlowResult:
    """Reach the same model confirmation from manual setup or Bluetooth discovery."""
    advertisement = _advertisement()
    if request.param == SOURCE_USER:
        advertisements.append(advertisement)
        form = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert form["type"] is FlowResultType.FORM
        assert form["step_id"] == "user"
        confirm = await _submit_form(hass, form, address=ADDRESS)
    else:
        advertisement_models.cache_clear()
        confirm = await _discover(hass, advertisement)
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert flows[0]["context"]["title_placeholders"] == {
            "name": f"{SENSO} {ADDRESS[-5:]}"
        }
    assert confirm["type"] is FlowResultType.FORM
    assert confirm["step_id"] == "confirm"
    assert confirm["data_schema"] is None
    assert confirm["description_placeholders"] == {"model": SENSO}
    return confirm


async def _confirm_senso(
    hass: HomeAssistant, confirmation: ConfigFlowResult
) -> FumisAirConfigEntry:
    result = await _submit_form(hass, confirmation)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_MODEL: SENSO}
    assert result["result"].unique_id == ADDRESS.lower()
    return result["result"]


async def _assert_confirmation_error(
    hass: HomeAssistant, confirm: ConfigFlowResult, client: Mock, error: str
) -> ConfigFlowResult:
    result = await _submit_form(hass, confirm)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {"base": error}
    assert not hass.config_entries.async_entries(DOMAIN)
    client.disconnect.assert_awaited_once()
    return result


@pytest_asyncio.fixture
async def entry(hass: HomeAssistant, client: Mock) -> FumisAirConfigEntry:
    """A confirmed Senso entry with the simulated Bluetooth backend."""
    confirm = await _discover(hass, _advertisement())
    return await _confirm_senso(hass, confirm)


@pytest.mark.parametrize(
    ("read_error", "expected_error"),
    [
        (TimeoutError(), "cannot_connect"),
        (None, "invalid_controller_status"),
        (
            BleakGATTProtocolError(BleakGATTProtocolErrorCode.INSUFFICIENT_ENCRYPTION),
            "pairing_required",
        ),
    ],
)
async def test_confirmation_errors_disconnect(
    hass: HomeAssistant,
    confirmation: ConfigFlowResult,
    client: Mock,
    caplog: pytest.LogCaptureFixture,
    read_error: Exception | None,
    expected_error: str,
) -> None:
    """Show the specific reason confirmation failed and release the adapter slot."""
    caplog.set_level(logging.DEBUG, logger=config_flow.__name__)
    client.read_gatt_char.return_value = word_frame(0xFFFF)
    client.read_gatt_char.side_effect = read_error
    client.pair.side_effect = BleakError("Pairing failed")

    result = await _assert_confirmation_error(
        hass, confirmation, client, expected_error
    )
    if isinstance(read_error, TimeoutError):
        # An error without a message still names its type.
        assert f"Could not validate controller {ADDRESS}: TimeoutError" in (
            caplog.messages
        )

    client.read_gatt_char.return_value = word_frame(0)
    client.read_gatt_char.side_effect = None
    await _confirm_senso(hass, result)
    assert client.disconnect.await_count == 2


@pytest.mark.parametrize(
    "missing",
    [
        protocol.SERVICE_UUID,
        protocol.CHARACTERISTIC_ADDRESS_UUID,
        protocol.CHARACTERISTIC_DATA_UUID,
    ],
)
async def test_incomplete_register_service_disconnects(
    hass: HomeAssistant, client: Mock, missing: str
) -> None:
    """Refuse the link if the service or either register characteristic is absent."""
    confirm = await _discover(hass, _advertisement())
    get_service = client.services.get_service
    if missing == protocol.SERVICE_UUID:
        get_service.return_value = None
    else:
        get_service.return_value.get_characteristic.side_effect = lambda uuid: (
            None if uuid == missing else object()
        )

    result = await _assert_confirmation_error(hass, confirm, client, "cannot_connect")
    client.read_gatt_char.assert_not_called()

    get_service.reset_mock(return_value=True)
    await _confirm_senso(hass, result)
    assert client.disconnect.await_count == 2


async def test_discovery_saves_selected_model_and_rejects_duplicate(
    hass: HomeAssistant, client: Mock
) -> None:
    """Read the selected model and create exactly one entry for the address."""
    discovery = _advertisement("AirMaster", ADDRESS.lower())
    result = await _discover(hass, discovery)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "select_model"
    assert result["data_schema"] is not None
    client.read_gatt_char.assert_not_called()

    model = "Barbas Opti-Air"
    client.read_gatt_char.return_value = word_frame(0xFFFF)
    result = await _submit_form(hass, result, model=model)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "select_model"
    assert result["errors"] == {"base": "invalid_controller_status"}
    client.disconnect.assert_awaited_once()

    client.read_gatt_char.return_value = word_frame(0)
    result = await _submit_form(hass, result, model=model)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_MODEL: model}
    assert result["title"] == "Barbas Opti-Air EE:FF"
    assert result["result"].version == CONFIG_ENTRY_VERSION
    assert result["result"].unique_id == ENTRY_ADDRESS
    status = load_profile(model).entities["status"]
    assert client.write_gatt_char.await_count == 2
    client.write_gatt_char.assert_awaited_with(
        protocol.CHARACTERISTIC_ADDRESS_UUID,
        word_frame(status.register),
        response=True,
    )
    assert client.read_gatt_char.await_count == 2
    assert client.disconnect.await_count == 2

    duplicate = await _discover(hass, discovery)
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "already_configured"
    assert client.read_gatt_char.await_count == 2


async def test_manual_setup_takes_over_discovery_and_skips_configured(
    hass: HomeAssistant, advertisements: list[Mock], client: Mock
) -> None:
    """Let Add integration take over a waiting discovery card and hide configured ones."""
    waiting_address = "AA:BB:CC:DD:EE:01"
    configured = await _confirm_senso(hass, await _discover(hass, _advertisement()))
    assert configured.unique_id == ENTRY_ADDRESS

    waiting = await _discover(hass, _advertisement("Senso", waiting_address))
    assert waiting["type"] is FlowResultType.FORM
    assert len(hass.config_entries.flow.async_progress_by_handler(DOMAIN)) == 1

    advertisements.extend([_advertisement(), _advertisement("Senso", waiting_address)])
    manual = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert manual["type"] is FlowResultType.FORM
    assert manual["step_id"] == "user"
    confirm = await _submit_form(hass, manual, address=waiting_address)
    assert confirm["type"] is FlowResultType.FORM
    assert confirm["step_id"] == "confirm"
    created = await _confirm_senso_at(hass, confirm, waiting_address)
    assert created.unique_id == waiting_address.lower()
    # Finishing manual setup also dismisses the waiting background discovery flow.
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    none_left = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert none_left["type"] is FlowResultType.ABORT
    assert none_left["reason"] == "no_devices_found"


async def _confirm_senso_at(
    hass: HomeAssistant, confirmation: ConfigFlowResult, address: str
) -> FumisAirConfigEntry:
    result = await _submit_form(hass, confirmation)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == address.lower()
    return result["result"]


@pytest.mark.parametrize(("name", "connectable"), [("Unknown", True), ("Senso", False)])
async def test_unsupported_bluetooth_discovery(
    hass: HomeAssistant, name: str, *, connectable: bool
) -> None:
    """Ignore unsupported or non-connectable Bluetooth discovery events."""
    result = await _discover(hass, _advertisement(name, connectable=connectable))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_no_supported_advertisements(
    hass: HomeAssistant, advertisements: list[Mock]
) -> None:
    """Report when no supported controller is currently advertising."""
    advertisements.extend([_advertisement(service_uuids=()), _advertisement("Unknown")])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_list_refreshes_if_selected_device_disappears(
    hass: HomeAssistant, advertisements: list[Mock], client: Mock
) -> None:
    """Keep discovery open with a refreshed list when a candidate disappears."""
    remaining_address = "AA:BB:CC:DD:EE:00"
    advertisements.extend([_advertisement(), _advertisement("", remaining_address)])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"
    advertisements.pop(0)

    result = await _submit_form(hass, result, address=ADDRESS)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "device_not_found"}

    result = await _submit_form(hass, result, address=remaining_address)
    assert result["step_id"] == "select_model"
    result = await _submit_form(hass, result, model=SENSO)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_MODEL: SENSO}
    assert result["result"].unique_id == remaining_address.lower()
    client.disconnect.assert_awaited_once()


async def test_advanced_access_options(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Let only an administrator change advanced access through the options API."""
    reload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)

    def request(data: dict[str, str], *, admin: bool) -> Request:
        req = MagicMock(spec=Request, json=AsyncMock(return_value=data))
        req.__getitem__.side_effect = {
            "hass_user": Mock(spec=User, is_admin=admin)
        }.__getitem__
        return req

    start = OptionManagerFlowIndexView(hass.config_entries.options)
    submit = OptionManagerFlowResourceView(hass.config_entries.options)
    handler = {"handler": entry.entry_id}
    options = {CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT}
    with pytest.raises(Unauthorized):
        await start.post(request(handler, admin=False))
    response = await start.post(request(handler, admin=True))
    form = json.loads(response.body)
    assert form["type"] == FlowResultType.FORM

    flow_id = form["flow_id"]
    with pytest.raises(Unauthorized):
        await submit.post(request(options, admin=False), flow_id)
    assert not entry.options
    reload.assert_not_awaited()

    response = await submit.post(request(options, admin=True), flow_id)
    assert json.loads(response.body)["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options == options
    await hass.async_block_till_done()
    reload.assert_awaited_once_with(entry.entry_id)
    client.read_gatt_char.assert_awaited_once()


@pytest.mark.parametrize("loaded", [False, True])
async def test_reconfigure_model(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    loaded: bool,
) -> None:
    """Validate a model change on the same controller without replacing its entry."""
    options = {CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY}
    hass.config_entries.async_update_entry(entry, options=options, title="My fireplace")
    if loaded:
        monkeypatch.setattr(
            hass.config_entries, "async_forward_entry_setups", AsyncMock()
        )
        monkeypatch.setattr(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        )
        async with entry.setup_lock:
            await entry.async_setup(hass)
        assert entry.state is ConfigEntryState.LOADED

    client.reset_mock()
    reload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert next(iter(result["data_schema"].schema)).description == {
        "suggested_value": SENSO
    }
    client.read_gatt_char.assert_not_called()

    model = "Fumis AIR"
    client.read_gatt_char.return_value = word_frame(0xFFFF)
    result = await _submit_form(hass, result, model=model)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_controller_status"}
    assert entry.data == {CONF_MODEL: SENSO}
    reload.assert_not_called()

    client.read_gatt_char.return_value = word_frame(0)
    result = await _submit_form(hass, result, model=model)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.data == {CONF_MODEL: model}
    assert entry.title == "My fireplace"
    assert entry.options == options
    assert entry.unique_id == ADDRESS.lower()
    assert client.disconnect.await_count == (0 if loaded else 2)
    await hass.async_block_till_done()
    reload.assert_awaited_once_with(entry.entry_id)
    if loaded:
        assert await hass.config_entries.async_unload(entry.entry_id)
        client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("firmware", [None, "1.2.3"])
async def test_entry_lifecycle_and_diagnostics(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    firmware: str | None,
) -> None:
    """Close failed and reloaded connections and report only safe diagnostic fields."""
    hass.config_entries.async_update_entry(entry, title="Private room name")
    hass.config.components.add(DOMAIN)
    # Use the real entry lifecycle instead of the flow fixture's setup stub.
    monkeypatch.delattr(hass.config_entries, "async_setup")
    forward = AsyncMock()
    unload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)

    monkeypatch.setattr(
        "custom_components.fumis_air.diagnostics.async_address_present",
        Mock(return_value=True),
    )
    client.reset_mock()
    client.read_gatt_char.side_effect = TimeoutError
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    # A timeout is not retried by a second startup read without the firmware.
    client.disconnect.assert_awaited_once()
    forward.assert_not_awaited()
    safe_config = {
        CONF_MODEL: SENSO,
        CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_HIDDEN,
    }
    assert await async_get_config_entry_diagnostics(hass, entry) == {
        **safe_config,
        "state": "setup_retry",
        "bluetooth_reachable": True,
    }

    high, low = load_profile(SENSO).protocol["firmware_registers"]
    room_switch = load_profile(SENSO).entities["room_temperature_control"].register
    words = {room_switch: 1, high: 1, low: (2 << 7) | 3} if firmware else {}

    async def read_response(_: str) -> bytes:
        addresses = struct.unpack(">5H", client.write_gatt_char.await_args.args[1])
        return struct.pack(">5H", *(words.get(address, 0) for address in addresses))

    client.reset_mock()
    client.read_gatt_char.side_effect = read_response
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    client.write_gatt_char.assert_awaited_once()
    client.read_gatt_char.assert_awaited_once_with(protocol.CHARACTERISTIC_DATA_UUID)
    forward.assert_awaited_once()
    assert await async_get_config_entry_diagnostics(hass, entry) == {
        **safe_config,
        "state": "loaded",
        "bluetooth_reachable": True,
        "firmware_version": firmware,
        "supported_optional_features": (
            ["room_temperature_control"] if firmware else []
        ),
        "poll_last_update_success": dict.fromkeys(("fast", "medium", "slow"), True),
        "poll_last_error": dict.fromkeys(("fast", "medium", "slow"), None),
    }

    fast = entry.runtime_data.coordinators["fast"]
    fast.last_update_success = False
    fast.last_exception = coordinator.UpdateFailed("offline")
    fast.last_exception.__cause__ = TimeoutError()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["poll_last_error"] == {
        "fast": "TimeoutError",
        "medium": None,
        "slow": None,
    }

    connection = entry.runtime_data.connection
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.connection is not connection
    client.disconnect.assert_awaited_once()
    with pytest.raises(ConnectionError):
        await connection.async_read_registers((high,))
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert client.disconnect.await_count == 2
    assert unload.await_count == 2
