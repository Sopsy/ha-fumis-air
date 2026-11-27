"""Test Fumis AIR configuration using the Home Assistant flow engine."""

import json
import logging
import struct
from unittest.mock import AsyncMock, MagicMock, Mock

from aiohttp.web import Request
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError, BleakGATTProtocolError, BleakGATTProtocolErrorCode
import bleak_retry_connector
from bleak_retry_connector import BleakClientWithServiceCache
import pytest
import pytest_asyncio

from custom_components.fumis_air import (
    FumisAirConfigEntry,
    config_flow,
    coordinator,
    parameters,
    protocol,
)
from custom_components.fumis_air.const import (
    ADVANCED_CONTROLLER_ACCESS_HIDDEN,
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    CONF_FIREBOX_GLASS_AREA,
    CONF_FIREBOX_GLASS_TYPE,
    CONF_ROOM_TEMPERATURE_ENTITY,
    CONF_STONE_THERMAL_LAG,
    DOMAIN,
    FIREBOX_GLASS_DOUBLE,
    FIREBOX_GLASS_SINGLE,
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
from homeassistant.const import CONF_MODEL, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er, restore_state
from tests.homeassistant.conftest import async_load_registries
from tests.homeassistant.support import ADDRESS as ENTRY_ADDRESS, AIR, SENSO, word_frame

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
    monkeypatch.setattr(config_flow, "async_request_active_scan", AsyncMock())
    return discovered


@pytest_asyncio.fixture
async def client(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Mock the Bluetooth backend, leaving GATT validation and reads in place."""
    await async_load_registries(hass)
    device = Mock(spec=BLEDevice)
    device.name = "Senso"
    monkeypatch.setattr(
        coordinator, "async_ble_device_from_address", Mock(return_value=device)
    )
    monkeypatch.setattr(coordinator, "close_stale_connections_by_address", AsyncMock())
    monkeypatch.setattr(config_flow, "close_stale_connections_by_address", AsyncMock())
    for register in ("async_register_callback", "async_track_unavailable"):
        monkeypatch.setattr(
            coordinator, register, Mock(return_value=Mock(return_value=None))
        )
    client = Mock(spec=BleakClientWithServiceCache, is_connected=True)
    address_char = Mock(spec=BleakGATTCharacteristic)
    data_char = Mock(spec=BleakGATTCharacteristic)
    characteristics = {
        protocol.CHARACTERISTIC_ADDRESS_UUID: address_char,
        protocol.CHARACTERISTIC_DATA_UUID: data_char,
    }
    client.services.get_service.return_value.get_characteristic.side_effect = (
        characteristics.get
    )
    client.read_gatt_char.return_value = word_frame(0)
    monkeypatch.setattr(
        bleak_retry_connector, "establish_connection", AsyncMock(return_value=client)
    )
    monkeypatch.setattr(protocol.asyncio, "sleep", AsyncMock())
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
        config_flow.async_request_active_scan.assert_awaited_once_with(hass)
        assert form["type"] is FlowResultType.FORM
        assert form["step_id"] == "user"
        confirm = await _submit_form(hass, form, address=ADDRESS)
        config_flow.async_request_active_scan.assert_awaited_once_with(hass)
    else:
        advertisement_models.cache_clear()
        parameters._BASE_PROFILE_CACHE.clear()  # noqa: SLF001
        parameters._PROFILE_CACHE.clear()  # noqa: SLF001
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
    hass: HomeAssistant, confirmation: ConfigFlowResult, address: str = ADDRESS
) -> FumisAirConfigEntry:
    result = await _submit_form(hass, confirmation)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_MODEL: SENSO}
    assert result["result"].unique_id == address.lower()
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
    client.clear_cache.assert_awaited_once()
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
    assert result["result"].version == 1
    assert result["result"].unique_id == ENTRY_ADDRESS
    status = load_profile(model).entities["status"]
    assert client.write_gatt_char.await_count == 2
    address_char = client.services.get_service.return_value.get_characteristic(
        protocol.CHARACTERISTIC_ADDRESS_UUID
    )
    client.write_gatt_char.assert_awaited_with(
        address_char,
        word_frame(status.register),
        response=True,
    )
    assert client.read_gatt_char.await_count == 2
    assert client.disconnect.await_count == 2

    duplicate = await _discover(hass, discovery)
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "already_configured"
    assert client.read_gatt_char.await_count == 2


async def test_suffixed_advertised_names_discover_and_configure(
    hass: HomeAssistant, advertisements: list[Mock], client: Mock
) -> None:
    """Accept prefixed vendor names in both Bluetooth discovery and manual setup."""
    senso_addr = "AA:BB:CC:DD:EE:02"
    confirm = await _discover(hass, _advertisement("Senso 1", senso_addr))
    assert confirm["type"] is FlowResultType.FORM
    assert confirm["step_id"] == "confirm"
    assert confirm["description_placeholders"] == {"model": SENSO}
    await _confirm_senso(hass, confirm, senso_addr)

    airplus_addr = "AA:BB:CC:DD:EE:03"
    advertisements.append(_advertisement("Air+Control", airplus_addr))
    manual = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert manual["type"] is FlowResultType.FORM
    assert manual["step_id"] == "user"
    confirm_airplus = await _submit_form(hass, manual, address=airplus_addr)
    assert confirm_airplus["type"] is FlowResultType.FORM
    assert confirm_airplus["step_id"] == "confirm"
    assert confirm_airplus["description_placeholders"] == {
        "model": "Austroflamm Air+Control"
    }
    created = await _submit_form(hass, confirm_airplus)
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"] == {CONF_MODEL: "Austroflamm Air+Control"}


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
    created = await _confirm_senso(hass, confirm, waiting_address)
    assert created.unique_id == waiting_address.lower()
    # Finishing manual setup also dismisses the waiting background discovery flow.
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    none_left = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert none_left["type"] is FlowResultType.ABORT
    assert none_left["reason"] == "no_devices_found"


@pytest.mark.parametrize(
    ("name", "connectable"), [("Unknown", True), ("", True), ("Senso", False)]
)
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


@pytest.mark.parametrize(
    "unnamed",
    ["", "AA:BB:CC:DD:EE:00", "AA-BB-CC-DD-EE-00"],
    ids=["empty", "colon", "bluez"],
)
async def test_list_refreshes_if_selected_device_disappears(
    hass: HomeAssistant, advertisements: list[Mock], client: Mock, unnamed: str
) -> None:
    """Keep discovery open with a refreshed list and accept unnamed FFF0 devices."""
    remaining_address = "AA:BB:CC:DD:EE:00"
    advertisements.extend(
        [_advertisement(), _advertisement(unnamed, remaining_address)]
    )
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
    assert entry.options == {
        CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
        CONF_STONE_THERMAL_LAG: 0.0,
        CONF_FIREBOX_GLASS_AREA: 0.0,
        CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_DOUBLE,
    }
    await hass.async_block_till_done()
    reload.assert_awaited_once_with(entry.entry_id)
    client.read_gatt_char.assert_awaited_once()


async def test_senso_and_airmaster_options_fields(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expose optional heat-output fields on Senso only and exclude own sensors."""
    reload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    registry = er.async_get(hass)
    own_sensor = registry.async_get_or_create(
        Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_room_temperature", config_entry=entry
    )
    registry.async_get_or_create(
        Platform.NUMBER,
        DOMAIN,
        f"{ENTRY_ADDRESS}_manual_air_intake",
        config_entry=entry,
    )

    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert form["type"] is FlowResultType.FORM
    schema = form["data_schema"].schema
    keys = {marker.schema: value for marker, value in schema.items()}
    assert set(keys) == {
        CONF_ADVANCED_CONTROLLER_ACCESS,
        CONF_ROOM_TEMPERATURE_ENTITY,
        CONF_STONE_THERMAL_LAG,
        CONF_FIREBOX_GLASS_AREA,
        CONF_FIREBOX_GLASS_TYPE,
    }
    assert keys[CONF_ROOM_TEMPERATURE_ENTITY].config["exclude_entities"] == [
        own_sensor.entity_id
    ]

    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_HIDDEN,
            CONF_ROOM_TEMPERATURE_ENTITY: "sensor.living_room_temperature",
            CONF_STONE_THERMAL_LAG: 2.0,
            CONF_FIREBOX_GLASS_AREA: 0.25,
            CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_SINGLE,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_HIDDEN,
        CONF_ROOM_TEMPERATURE_ENTITY: "sensor.living_room_temperature",
        CONF_STONE_THERMAL_LAG: 2.0,
        CONF_FIREBOX_GLASS_AREA: 0.25,
        CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_SINGLE,
    }

    # Omitting the optional room sensor clears it from saved options.
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_HIDDEN,
            CONF_STONE_THERMAL_LAG: 0.0,
            CONF_FIREBOX_GLASS_AREA: 0.0,
            CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_DOUBLE,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_ROOM_TEMPERATURE_ENTITY not in entry.options

    # Non-Senso controllers only show advanced_controller_access.
    hass.config_entries.async_update_entry(entry, data={CONF_MODEL: AIR})
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert form["type"] is FlowResultType.FORM
    assert {marker.schema for marker in form["data_schema"].schema} == {
        CONF_ADVANCED_CONTROLLER_ACCESS
    }


@pytest.mark.parametrize("loaded", [False, True])
async def test_reconfigure_model(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    *,
    loaded: bool,
) -> None:
    """Validate a model change while keeping entry identity, title, and options."""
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
    protocol.asyncio.sleep.reset_mock()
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

    client.read_gatt_char.return_value = word_frame(0xFFFF)
    result = await _submit_form(hass, result, model=AIR)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_controller_status"}
    assert entry.data == {CONF_MODEL: SENSO}
    reload.assert_not_called()

    # Reconfigure uses the target profile's settle time (0.3 s for AIR) even when
    # reusing a loaded Senso connection (0.15 s) and never requires setup_lock.
    client.read_gatt_char.return_value = word_frame(0)
    async with entry.setup_lock:
        result = await _submit_form(hass, result, model=AIR)
    protocol.asyncio.sleep.assert_awaited_with(0.3)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.data == {CONF_MODEL: AIR}
    assert entry.title == "My fireplace"
    assert entry.options == options
    assert entry.unique_id == ADDRESS.lower()
    assert client.disconnect.await_count == (0 if loaded else 2)
    await hass.async_block_till_done()
    reload.assert_awaited_once_with(entry.entry_id)

    if loaded:
        assert await hass.config_entries.async_unload(entry.entry_id)
        client.disconnect.assert_awaited_once()


async def test_setup_prunes_stale_entities_on_reload(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prune entities removed by hiding access, capability loss, or model change."""
    await restore_state.async_load(hass, load_empty=True)
    hass.config.components.add(DOMAIN)
    monkeypatch.delattr(hass.config_entries, "async_setup")
    hass.config_entries.async_update_entry(
        entry,
        options={CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY},
    )
    room_switch = load_profile(SENSO).entities["room_temperature_control"].register
    words = {room_switch: 1}

    async def read_response(_: str) -> bytes:
        addresses = struct.unpack(">5H", client.write_gatt_char.await_args.args[1])
        return struct.pack(">5H", *(words.get(address, 0) for address in addresses))

    client.read_gatt_char.side_effect = read_response
    assert await hass.config_entries.async_setup(entry.entry_id)
    registry = er.async_get(hass)
    assert (
        registry.async_get_entity_id(
            Platform.BUTTON, DOMAIN, f"{ENTRY_ADDRESS}_reset_event_records"
        )
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SWITCH, DOMAIN, f"{ENTRY_ADDRESS}_room_temperature_control"
        )
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.NUMBER, DOMAIN, f"{ENTRY_ADDRESS}_room_temperature_setpoint"
        )
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_heat_charge"
        )
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_heat_output"
        )
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_total_heat_delivered"
        )
        is not None
    )

    # Hiding installer access and disabling an optional hardware feature prune both.
    words[room_switch] = 0
    hass.config_entries.async_update_entry(
        entry,
        options={CONF_ADVANCED_CONTROLLER_ACCESS: ADVANCED_CONTROLLER_ACCESS_HIDDEN},
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert (
        registry.async_get_entity_id(
            Platform.BUTTON, DOMAIN, f"{ENTRY_ADDRESS}_reset_event_records"
        )
        is None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SWITCH, DOMAIN, f"{ENTRY_ADDRESS}_room_temperature_control"
        )
        is None
    )
    assert (
        registry.async_get_entity_id(
            Platform.NUMBER, DOMAIN, f"{ENTRY_ADDRESS}_room_temperature_setpoint"
        )
        is None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_heat_charge"
        )
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_heat_output"
        )
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_total_heat_delivered"
        )
        is not None
    )

    # Changing models prunes Senso-only entities while preserving shared ones.
    hass.config_entries.async_update_entry(entry, data={CONF_MODEL: AIR})
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert (
        registry.async_get_entity_id(Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_status")
        is not None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_firebox_temperature"
        )
        is None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_heat_charge"
        )
        is None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_heat_output"
        )
        is None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_total_heat_delivered"
        )
        is None
    )
    assert (
        registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, f"{ENTRY_ADDRESS}_flue_gas_temperature"
        )
        is not None
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("state", "should_reload"),
    [
        (ConfigEntryState.LOADED, False),
        (ConfigEntryState.SETUP_RETRY, True),
    ],
)
async def test_reconfigure_unchanged_model_reloads_only_failed_entry(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    state: ConfigEntryState,
    *,
    should_reload: bool,
) -> None:
    """Avoid reloading a healthy unchanged entry, but retry a failed one."""
    if state is ConfigEntryState.LOADED:
        monkeypatch.setattr(
            hass.config_entries, "async_forward_entry_setups", AsyncMock()
        )
        monkeypatch.setattr(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        )
        async with entry.setup_lock:
            await entry.async_setup(hass)
    else:
        entry._async_set_state(hass, state, None)  # noqa: SLF001
    assert entry.state is state

    reload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await _submit_form(hass, result, model=SENSO)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert reload.await_count == (1 if should_reload else 0)
    if state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reconfigure_during_setup_in_progress_keeps_active_link(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not tear down stale connections while setup is actively connecting."""
    entry._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)  # noqa: SLF001
    config_flow.close_stale_connections_by_address.reset_mock()
    reload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await _submit_form(hass, result, model=AIR)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    config_flow.close_stale_connections_by_address.assert_not_awaited()


@pytest.mark.parametrize("firmware", [None, "1.2.3"])
async def test_entry_lifecycle_and_diagnostics(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    firmware: str | None,
) -> None:
    """Close failed and reloaded connections and report only safe diagnostic fields."""
    parameters._BASE_PROFILE_CACHE.clear()  # noqa: SLF001
    parameters._PROFILE_CACHE.clear()  # noqa: SLF001
    hass.config_entries.async_update_entry(entry, title="Private room name")
    hass.config.components.add(DOMAIN)
    # Use the real entry lifecycle instead of the flow fixture's setup stub.
    monkeypatch.delattr(hass.config_entries, "async_setup")
    forward = AsyncMock()
    unload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)

    address_present = Mock(return_value=True)
    monkeypatch.setattr(
        "custom_components.fumis_air.diagnostics.async_address_present",
        address_present,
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
    address_present.assert_called_once_with(hass, ADDRESS, connectable=True)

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
    data_char = client.services.get_service.return_value.get_characteristic(
        protocol.CHARACTERISTIC_DATA_UUID
    )
    client.read_gatt_char.assert_awaited_once_with(data_char)
    forward.assert_awaited_once()
    assert await async_get_config_entry_diagnostics(hass, entry) == {
        **safe_config,
        "state": "loaded",
        "bluetooth_reachable": True,
        "firmware_version": firmware,
        "supported_optional_features": (
            ["room_temperature_control", "room_temperature_setpoint"]
            if firmware
            else []
        ),
        "poll_last_update_success": True,
        "poll_last_error": None,
        "room_temperature_sensor_configured": False,
        CONF_STONE_THERMAL_LAG: 0.0,
        CONF_FIREBOX_GLASS_AREA: 0.0,
        CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_DOUBLE,
    }

    # Configuring a room sensor reports only a boolean, never its entity ID.
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_ROOM_TEMPERATURE_ENTITY: "sensor.private_living_room",
            CONF_STONE_THERMAL_LAG: 2.5,
            CONF_FIREBOX_GLASS_AREA: 0.2,
            CONF_FIREBOX_GLASS_TYPE: FIREBOX_GLASS_SINGLE,
        },
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["room_temperature_sensor_configured"] is True
    assert diag[CONF_STONE_THERMAL_LAG] == 2.5
    assert diag[CONF_FIREBOX_GLASS_AREA] == 0.2
    assert diag[CONF_FIREBOX_GLASS_TYPE] == FIREBOX_GLASS_SINGLE
    assert "private_living_room" not in json.dumps(diag)

    # Non-Senso controllers omit Senso heat-output diagnostic fields.
    hass.config_entries.async_update_entry(entry, data={CONF_MODEL: AIR})
    assert await hass.config_entries.async_reload(entry.entry_id)
    air_diag = await async_get_config_entry_diagnostics(hass, entry)
    assert "room_temperature_sensor_configured" not in air_diag
    hass.config_entries.async_update_entry(entry, data={CONF_MODEL: SENSO}, options={})
    assert await hass.config_entries.async_reload(entry.entry_id)
    client.disconnect.reset_mock()
    unload.reset_mock()

    owner = entry.runtime_data
    owner.last_update_success = False
    owner.last_exception = coordinator.UpdateFailed("offline")
    owner.last_exception.__cause__ = TimeoutError()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["poll_last_update_success"] is False
    assert diag["poll_last_error"] == "TimeoutError"

    connection = entry.runtime_data.connection
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.connection is not connection
    client.disconnect.assert_awaited_once()
    with pytest.raises(ConnectionError):
        await connection.async_read_registers((high,))
    shutdown_count = 0
    original_shutdown = entry.runtime_data.async_shutdown

    async def count_shutdown() -> None:
        nonlocal shutdown_count
        shutdown_count += 1
        await original_shutdown()

    entry._on_unload = [  # noqa: SLF001
        count_shutdown if cb == original_shutdown else cb
        for cb in (entry._on_unload or [])  # noqa: SLF001
    ]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert shutdown_count == 1
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert client.disconnect.await_count == 2
    assert unload.await_count == 2


async def test_homeassistant_stop_closes_retained_connection(
    hass: HomeAssistant,
    entry: FumisAirConfigEntry,
    client: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disconnect cleanly when Home Assistant stops instead of leaving a stale link."""
    hass.config.components.add(DOMAIN)
    monkeypatch.delattr(hass.config_entries, "async_setup")
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
    monkeypatch.setattr(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    )
    client.reset_mock()
    assert await hass.config_entries.async_setup(entry.entry_id)
    coordinator.close_stale_connections_by_address.assert_awaited_once_with(ADDRESS)
    client.disconnect.assert_not_awaited()

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    client.disconnect.assert_awaited_once()
    assert await hass.config_entries.async_unload(entry.entry_id)
