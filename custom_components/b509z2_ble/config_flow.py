"""Config flow for Tuya Beacon P1 (B509Z2)."""

from __future__ import annotations

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .const import (
    CONF_ADAPTER,
    CONF_COUNTER,
    CONF_KEY,
    CONF_MAC,
    CONF_NAME,
    CONF_PREFIX,
    DEFAULT_ADAPTER,
    DEFAULT_COUNTER,
    DEFAULT_NAME,
    DOMAIN,
)
from .protocol import detect_adapters, format_mac, normalize_mac, prefix_from_mac
from .settings import (
    CONF_BURST,
    CONF_COOL,
    CONF_MERGE,
    CONF_RESTORE,
    CONF_REVERSE,
    CONF_SIBLING,
    CONF_WARM,
    Settings,
)
from .shared_switch import sibling_entry


def _validate(data: dict) -> str | None:
    try:
        normalize_mac(data[CONF_MAC])
    except ValueError:
        return "invalid_mac"
    try:
        if len(data[CONF_KEY].encode("ascii")) != 16:
            return "invalid_key"
        counter_raw = str(data.get(CONF_COUNTER, DEFAULT_COUNTER)).strip() or "0"
        if not 0 <= int(counter_raw, 0) <= 0xFFFFFF:
            return "invalid_counter"
        if not 0 <= int(data[CONF_ADAPTER]) < 65535:
            return "invalid_adapter"
    except (UnicodeEncodeError, ValueError):
        return "invalid_input"
    return None


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle Tuya Beacon P1 configuration."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> OptionsFlow:
        """Keep the Beacon key and the device identity out of the options form."""
        return OptionsFlow()

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if error := _validate(user_input):
                errors["base"] = error
            else:
                mac_bytes = normalize_mac(user_input[CONF_MAC])
                mac_str = format_mac(mac_bytes)
                prefix = prefix_from_mac(mac_bytes)
                unique_id = f"{user_input[CONF_ADAPTER]}:{mac_str}"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                title = user_input.pop(CONF_NAME)
                counter_raw = str(user_input.get(CONF_COUNTER, DEFAULT_COUNTER)).strip() or "0"
                entry_data = {
                    CONF_MAC: mac_str,
                    CONF_KEY: user_input[CONF_KEY],
                    CONF_PREFIX: prefix,
                    CONF_COUNTER: int(counter_raw, 0),
                    CONF_ADAPTER: int(user_input[CONF_ADAPTER]),
                }
                return self.async_create_entry(title=title, data=entry_data)

        try:
            indexes = await self.hass.async_add_executor_job(detect_adapters)
        except (OSError, RuntimeError):
            indexes = ()
        default = indexes[0] if indexes else DEFAULT_ADAPTER
        if user_input is not None:
            default = user_input.get(CONF_ADAPTER, default)
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(CONF_MAC): str,
                vol.Required(CONF_KEY): str,
                vol.Optional(CONF_ADAPTER, default=default): vol.Coerce(int),
                vol.Optional(CONF_COUNTER, default=str(DEFAULT_COUNTER)): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "adapters": ", ".join(f"hci{i}" for i in indexes) or "—",
            },
        )


def _number(low: int, high: int, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=low, max=high, step=1, mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


class OptionsFlow(config_entries.OptionsFlow):
    """Configure the bulb, local radio and optional shared wall switch."""

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self.handler)
        if entry is None:
            return self.async_abort(reason="entry_missing")
        current = Settings.from_entry(entry)
        schema = vol.Schema(
            {
                vol.Required(CONF_ADAPTER, default=current.adapter): _number(0, 65534),
                vol.Required(CONF_RESTORE, default=current.restore): bool,
                vol.Required(CONF_WARM, default=current.warm): _number(1000, 12000, "K"),
                vol.Required(CONF_COOL, default=current.cool): _number(1000, 12000, "K"),
                vol.Required(CONF_REVERSE, default=current.reverse): bool,
                vol.Required(CONF_MERGE, default=current.window_ms): _number(0, 300, "ms"),
                vol.Required(CONF_BURST, default=current.burst_ms): _number(300, 1500, "ms"),
                vol.Optional(CONF_SIBLING): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="light")
                ),
            }
        )
        errors = {}
        if user_input is not None:
            values = schema(user_input)
            for key in (CONF_ADAPTER, CONF_WARM, CONF_COOL, CONF_MERGE, CONF_BURST):
                if not float(values[key]).is_integer():
                    errors[key] = "whole_number"
                else:
                    values[key] = int(values[key])
            if values[CONF_WARM] >= values[CONF_COOL]:
                errors[CONF_COOL] = "invalid_range"
            if selected := values.get(CONF_SIBLING):
                if sibling := sibling_entry(self.hass, selected):
                    # Store the registry ID so a rename cannot redirect this setting.
                    values[CONF_SIBLING] = sibling.id
                else:
                    errors[CONF_SIBLING] = "invalid_sibling"
            if not errors:
                return self.async_create_entry(title="", data=values)
            schema = self.add_suggested_values_to_schema(schema, user_input)
        elif current.sibling and (sibling := sibling_entry(self.hass, current.sibling)):
            # An optional suggestion (not a default) lets the user clear the field.
            schema = self.add_suggested_values_to_schema(schema, {CONF_SIBLING: sibling.entity_id})

        try:
            indexes = await self.hass.async_add_executor_job(detect_adapters)
        except (OSError, RuntimeError):
            indexes = ()
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={"adapters": ", ".join(f"hci{i}" for i in indexes) or "—"},
        )
