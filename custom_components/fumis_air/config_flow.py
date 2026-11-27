"""Config flow for locally connected fireplace controllers."""

from collections.abc import Mapping
import logging
from typing import TYPE_CHECKING

from bleak_retry_connector import close_stale_connections_by_address
import probatio

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
    async_request_active_scan,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_ADDRESS,
    CONF_MODEL,
    Platform,
    UnitOfArea,
    UnitOfTime,
)
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.schema_config_entry_flow import (
    SchemaCommonFlowHandler,
    SchemaFlowFormStep,
    SchemaOptionsFlowHandlerWithReload,
)
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    EntityWithDeviceFilterSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import async_load_profile
from .ble import (
    CONTROLLER_ERRORS,
    RegisterConnection,
    error_detail,
    is_pairing_required,
)
from .const import (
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
    FIREBOX_GLASS_DOUBLE_IR,
    FIREBOX_GLASS_SINGLE,
)
from .coordinator import async_read_startup_registers, create_register_connection
from .identity import bluetooth_address
from .parameters import (
    ControllerProfile,
    advertisement_models,
    models_for_advertisement,
)
from .protocol import SERVICE_UUID

if TYPE_CHECKING:
    from . import FumisAirConfigEntry

_LOGGER = logging.getLogger(__name__)


async def _async_options_schema(handler: SchemaCommonFlowHandler) -> probatio.Schema:
    """Build the options schema, adding Senso heat-output inputs when supported."""
    parent = handler.parent_handler
    assert isinstance(parent, SchemaOptionsFlowHandlerWithReload)
    entry = parent.config_entry
    profile = await async_load_profile(parent.hass, entry.data[CONF_MODEL])
    fields: dict[probatio.Marker, object] = {
        probatio.Required(
            CONF_ADVANCED_CONTROLLER_ACCESS, default=ADVANCED_CONTROLLER_ACCESS_HIDDEN
        ): SelectSelector(
            SelectSelectorConfig(
                options=[
                    ADVANCED_CONTROLLER_ACCESS_HIDDEN,
                    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
                    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
                ],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_ADVANCED_CONTROLLER_ACCESS,
            )
        )
    }
    if "controller_heat_output" in profile.entities:
        registry = er.async_get(parent.hass)
        own_sensors = [
            entity_entry.entity_id
            for entity_entry in er.async_entries_for_config_entry(
                registry, entry.entry_id
            )
            if entity_entry.domain == Platform.SENSOR
        ]
        fields[probatio.Optional(CONF_ROOM_TEMPERATURE_ENTITY)] = EntitySelector(
            EntitySelectorConfig(
                filter=EntityWithDeviceFilterSelectorConfig(
                    domain=Platform.SENSOR,
                    device_class=SensorDeviceClass.TEMPERATURE,
                ),
                exclude_entities=own_sensors,
            )
        )
        fields[probatio.Optional(CONF_STONE_THERMAL_LAG, default=0.0)] = NumberSelector(
            NumberSelectorConfig(
                min=0.0,
                max=6.0,
                step=0.5,
                unit_of_measurement=UnitOfTime.HOURS,
                mode=NumberSelectorMode.BOX,
            )
        )
        fields[probatio.Optional(CONF_FIREBOX_GLASS_AREA, default=0.0)] = (
            NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=1.0,
                    step=0.01,
                    unit_of_measurement=UnitOfArea.SQUARE_METERS,
                    mode=NumberSelectorMode.BOX,
                )
            )
        )
        fields[
            probatio.Optional(CONF_FIREBOX_GLASS_TYPE, default=FIREBOX_GLASS_DOUBLE)
        ] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    FIREBOX_GLASS_SINGLE,
                    FIREBOX_GLASS_DOUBLE,
                    FIREBOX_GLASS_DOUBLE_IR,
                ],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_FIREBOX_GLASS_TYPE,
            )
        )
    return probatio.Schema(fields)


_OPTIONS_FLOW = {"init": SchemaFlowFormStep(_async_options_schema)}


class FumisAirConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure a device found by Bluetooth discovery."""

    def __init__(self) -> None:
        """Initialize transient discovery state."""
        self._address = ""
        self._models: list[str] = []

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the entry options flow, protected by Home Assistant's admin check."""
        return SchemaOptionsFlowHandlerWithReload(config_entry, _OPTIONS_FLOW)

    async def _async_advertisement_models(self) -> dict[str | None, list[str]]:
        """Return the model index without hopping threads once cached."""
        if advertisement_models.cache_info().currsize:
            return advertisement_models()
        return await self.hass.async_add_executor_job(advertisement_models)

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> config_entries.ConfigFlowResult:
        """Resolve the model for an advertisement matched by Home Assistant."""
        if not discovery_info.connectable:
            return self.async_abort(reason="not_supported")
        await self._async_advertisement_models()
        if not discovery_info.name or not (
            models := models_for_advertisement(discovery_info.name)
        ):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address.lower())
        self._abort_if_unique_id_configured()
        address = discovery_info.address.upper()
        label = models[0] if len(models) == 1 else discovery_info.name
        self.context["title_placeholders"] = {"name": f"{label} {address[-5:]}"}
        return await self._async_start_confirmation(address, models)

    async def async_step_user(
        self, user_input: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Select a named controller or unnamed FFF0 candidate."""
        if user_input is None:
            await async_request_active_scan(self.hass)
        await self._async_advertisement_models()
        configured_ids = self._async_current_ids(include_ignore=False)
        discovered_devices: dict[str, tuple[str | None, list[str]]] = {}
        for info in async_discovered_service_info(self.hass, connectable=True):
            if (
                info.address.lower() in configured_ids
                or SERVICE_UUID not in info.service_uuids
            ):
                continue
            address = info.address.upper()
            name = (
                info.name
                if info.name and info.name.upper().replace("-", ":") != address
                else None
            )
            if models := models_for_advertisement(name):
                discovered_devices[address] = (name, models)
        if not discovered_devices:
            return self.async_abort(reason="no_devices_found")
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            if device := discovered_devices.get(address):
                await self.async_set_unique_id(address.lower(), raise_on_progress=False)
                self._abort_if_unique_id_configured()
                return await self._async_start_confirmation(address, device[1])

        options = [
            SelectOptionDict(
                value=address,
                label=f"{label} ({address})" if label else address,
            )
            for address, (label, _) in sorted(discovered_devices.items())
        ]
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ADDRESS): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN
                        )
                    )
                }
            ),
            errors=None if user_input is None else {"base": "device_not_found"},
        )

    async def _async_start_confirmation(
        self,
        address: str,
        models: list[str],
    ) -> config_entries.ConfigFlowResult:
        """Route a selected device to confirmation or model selection."""
        self._address = address
        self._models = models
        if len(models) > 1:
            return await self.async_step_select_model()
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm a single matched model and verify communication."""
        model = self._models[0]
        errors: dict[str, str] = {}
        if user_input is not None and (
            entry := await self._async_create_if_valid(model, errors)
        ):
            return entry
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={"model": model},
            errors=errors,
        )

    async def async_step_select_model(
        self, user_input: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose among multiple candidate models and verify communication."""
        errors: dict[str, str] = {}
        if user_input is not None and (
            entry := await self._async_create_if_valid(user_input[CONF_MODEL], errors)
        ):
            return entry
        return self.async_show_form(
            step_id="select_model",
            data_schema=self._model_schema(self._models, user_input),
            errors=errors,
        )

    async def _async_create_if_valid(
        self, model: str, errors: dict[str, str]
    ) -> config_entries.ConfigFlowResult | None:
        profile = await async_load_profile(self.hass, model)
        if (error := await self._async_validate_model(self._address, profile)) is None:
            return self.async_create_entry(
                title=f"{model} {self._address[-5:]}",
                data={CONF_MODEL: model},
            )
        errors["base"] = error
        return None

    async def async_step_reconfigure(
        self, user_input: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Change the model without replacing the controller's entry."""
        entry: FumisAirConfigEntry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            model = user_input[CONF_MODEL]
            profile = await async_load_profile(self.hass, model)
            # Share the register lock with polling and controls when loaded.
            connection = (
                entry.runtime_data.connection
                if entry.state is ConfigEntryState.LOADED
                else None
            )
            error = await self._async_validate_model(
                bluetooth_address(entry),
                profile,
                connection,
                close_stale=entry.state is not ConfigEntryState.SETUP_IN_PROGRESS,
            )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_MODEL: model},
                    reload_even_if_entry_is_unchanged=entry.state
                    in {ConfigEntryState.SETUP_RETRY, ConfigEntryState.SETUP_ERROR},
                )
            errors["base"] = error

        models = await self._async_advertisement_models()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._model_schema(models[None], user_input or entry.data),
            errors=errors,
        )

    def _model_schema(
        self, models: list[str], suggested: Mapping[str, str] | None
    ) -> probatio.Schema:
        schema = probatio.Schema(
            {
                probatio.Required(CONF_MODEL): SelectSelector(
                    SelectSelectorConfig(
                        options=models, mode=SelectSelectorMode.DROPDOWN
                    )
                )
            }
        )
        return self.add_suggested_values_to_schema(schema, suggested)

    async def _async_validate_model(
        self,
        address: str,
        profile: ControllerProfile,
        connection: RegisterConnection | None = None,
        *,
        close_stale: bool = True,
    ) -> str | None:
        """Return a form error if the selected profile cannot read the controller."""
        settle_seconds = profile.protocol["register_settle_seconds"]
        if connection is None and close_stale:
            await close_stale_connections_by_address(address)
        probe = connection or create_register_connection(
            self.hass, address, settle_seconds=settle_seconds
        )
        try:
            await async_read_startup_registers(
                probe, profile.entities["status"], settle_seconds=settle_seconds
            )
        except ConfigEntryError:
            return "invalid_controller_status"
        except CONTROLLER_ERRORS as err:
            _LOGGER.debug(
                "Could not validate controller %s: %s", address, error_detail(err)
            )
            return "pairing_required" if is_pairing_required(err) else "cannot_connect"
        finally:
            if connection is None:
                await probe.async_shutdown()
        return None
