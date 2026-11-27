"""Config flow for locally connected fireplace controllers."""

from __future__ import annotations

import probatio
from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.core import callback
from homeassistant.helpers.schema_config_entry_flow import (
    SchemaFlowFormStep,
    SchemaOptionsFlowHandlerWithReload,
)
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    ADVANCED_CONTROLLER_ACCESS_HIDDEN,
    ADVANCED_CONTROLLER_ACCESS_VIEW_EDIT,
    ADVANCED_CONTROLLER_ACCESS_VIEW_ONLY,
    CONF_ADVANCED_CONTROLLER_ACCESS,
    DOMAIN,
)
from .parameters import advertisement_models
from .protocol import SERVICE_UUID

_OPTIONS_FLOW = {
    "init": SchemaFlowFormStep(
        probatio.Schema(
            {
                probatio.Required(
                    CONF_ADVANCED_CONTROLLER_ACCESS,
                    default=ADVANCED_CONTROLLER_ACCESS_HIDDEN,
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
    )
}


class FumisAirConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure a device found by Bluetooth discovery."""

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the per-controller access options flow."""
        return SchemaOptionsFlowHandlerWithReload(config_entry, _OPTIONS_FLOW)

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> config_entries.ConfigFlowResult:
        """Resolve the model for an advertisement matched by Home Assistant."""
        advertisements = await self.hass.async_add_executor_job(advertisement_models)
        return await self._async_confirm_device(
            discovery_info.address, advertisements[discovery_info.name]
        )

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> config_entries.ConfigFlowResult:
        """Select a named controller or unnamed FFF0 candidate."""
        advertisements = await self.hass.async_add_executor_job(advertisement_models)
        discovered_devices: dict[str, tuple[str, list[str]]] = {}
        for info in async_discovered_service_info(self.hass, connectable=True):
            if not any(uuid.lower() == SERVICE_UUID for uuid in info.service_uuids):
                continue
            address = info.address.upper()
            name = info.name if info.name and info.name.upper() != address else None
            if models := advertisements.get(name):
                discovered_devices[address] = (name or "Unnamed controller", models)
        if not discovered_devices:
            return self.async_abort(reason="no_devices_found")
        if user_input is not None:
            address = user_input["address"]
            if device := discovered_devices.get(address):
                return await self._async_confirm_device(address, device[1])

        devices = {
            address: f"{label} ({address})"
            for address, (label, _) in sorted(discovered_devices.items())
        }
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {probatio.Required("address"): probatio.In(devices)}
            ),
            errors=None if user_input is None else {"base": "device_not_found"},
        )

    async def _async_confirm_device(
        self,
        address: str,
        models: list[str],
    ) -> config_entries.ConfigFlowResult:
        """Use the shared confirmation flow for either discovery path."""
        await self.async_set_unique_id(address.lower())
        self._abort_if_unique_id_configured()
        self._models = models
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm the controller and ask for its model if ambiguous."""
        choose_model = len(self._models) > 1
        if user_input is None:
            schema = (
                probatio.Schema({probatio.Required("model"): probatio.In(self._models)})
                if choose_model else None
            )
            return self.async_show_form(step_id="confirm", data_schema=schema)
        model = user_input["model"] if choose_model else self._models[0]
        return self.async_create_entry(
            title=f"{model} {self.unique_id[-5:].upper()}",
            data={"model": model},
        )


