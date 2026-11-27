"""Config flow for locally connected fireplace controllers."""

from collections.abc import Mapping
import logging
from typing import TYPE_CHECKING

import probatio

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS, CONF_MODEL
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.schema_config_entry_flow import (
    SchemaFlowFormStep,
    SchemaOptionsFlowHandlerWithReload,
)
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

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
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)
from .coordinator import async_read_startup_registers, create_register_connection
from .identity import entry_address
from .parameters import advertisement_models, load_profile
from .protocol import SERVICE_UUID

if TYPE_CHECKING:
    from . import FumisAirConfigEntry

_LOGGER = logging.getLogger(__name__)

_OPTIONS_SCHEMA = probatio.Schema(
    {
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
)
_OPTIONS_FLOW = {"init": SchemaFlowFormStep(_OPTIONS_SCHEMA)}


class FumisAirConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure a device found by Bluetooth discovery."""

    VERSION = CONFIG_ENTRY_VERSION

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
        advertisements = await self._async_advertisement_models()
        if not (models := advertisements.get(discovery_info.name)):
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
        advertisements = await self._async_advertisement_models()
        configured_ids = self._async_current_ids(include_ignore=False)
        discovered_devices: dict[str, tuple[str | None, list[str]]] = {}
        for info in async_discovered_service_info(self.hass, connectable=True):
            if info.address.lower() in configured_ids or not any(
                uuid.lower() == SERVICE_UUID for uuid in info.service_uuids
            ):
                continue
            address = info.address.upper()
            name = info.name if info.name and info.name.upper() != address else None
            if models := advertisements.get(name):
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
        if (error := await self._async_validate_model(self._address, model)) is None:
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
            async with entry.setup_lock:
                # Share the register lock with polling and controls when loaded.
                connection = (
                    entry.runtime_data.connection
                    if entry.state is ConfigEntryState.LOADED
                    else None
                )
                error = await self._async_validate_model(
                    entry_address(entry), model, connection
                )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_MODEL: model},
                    reload_even_if_entry_is_unchanged=False,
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
        self, address: str, model: str, connection: RegisterConnection | None = None
    ) -> str | None:
        """Return a form error if the selected profile cannot read the controller."""
        profile = await self.hass.async_add_executor_job(load_profile, model)
        probe = connection or create_register_connection(self.hass, address)
        try:
            await async_read_startup_registers(probe, profile.entities["status"])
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
