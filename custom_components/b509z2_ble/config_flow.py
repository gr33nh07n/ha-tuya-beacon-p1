"""Config flow for Tuya Beacon P1 (B509Z2)."""

from __future__ import annotations

import asyncio
import time

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.exceptions import HomeAssistantError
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
from .esphome import check_node
from .protocol import (
    TUYA_BEACON_P1_COMPANY_ID,
    crc8,
    detect_adapters,
    format_mac,
    normalize_mac,
    parse_beacon_packet,
    prefix_from_mac,
)
from .settings import (
    CONF_AUTO_ADAPTER,
    CONF_BURST,
    CONF_COOL,
    CONF_ESPHOME_ENTRY,
    CONF_MERGE,
    CONF_NIGHT_KELVIN,
    CONF_NIGHT_LIMIT,
    CONF_POWER_RETURN,
    CONF_REAPPLY,
    CONF_RESTORE,
    CONF_REVERSE,
    CONF_SIBLING,
    CONF_TRANSITION,
    CONF_TRANSPORT,
    CONF_WARM,
    POWER_BEHAVIOURS,
    TRANSPORTS,
    Favourite,
    Settings,
)
from .shared_switch import sibling_entry


async def _detected_adapters(hass: HomeAssistant) -> tuple[int, ...]:
    try:
        return await hass.async_add_executor_job(detect_adapters)
    except (OSError, RuntimeError):
        return ()


def _key_field() -> selector.TextSelector:
    return selector.TextSelector(
        selector.TextSelectorConfig(
            type=selector.TextSelectorType.PASSWORD, autocomplete="new-password"
        )
    )


async def _verify_replacement(hass: HomeAssistant, mac: bytes, key: str) -> bool:
    """Check two distinct live replies from this bulb. Do not send a test command."""
    from homeassistant.components import bluetooth

    confirmed = asyncio.Event()
    first: int | None = None
    started = time.monotonic()

    @callback
    def receive(
        info: bluetooth.BluetoothServiceInfoBleak, _change: bluetooth.BluetoothChange
    ) -> None:
        nonlocal first
        if info.time < started or time.monotonic() - info.time >= 5:
            return
        data = info.manufacturer_data.get(TUYA_BEACON_P1_COMPANY_ID)
        if not data:
            return
        packet = parse_beacon_packet(data, key, crc8(mac), expected_mac=mac)
        if packet is not None:
            sequence = int(packet["recv_sn"])
            if first is not None and sequence != first:
                confirmed.set()
            first = sequence

    try:
        remove = bluetooth.async_register_callback(
            hass,
            receive,
            bluetooth.BluetoothCallbackMatcher(manufacturer_id=TUYA_BEACON_P1_COMPANY_ID),
            bluetooth.BluetoothScanningMode.PASSIVE,
        )
    except (KeyError, RuntimeError, HomeAssistantError):
        return False
    try:
        async with asyncio.timeout(75):
            await confirmed.wait()
    except TimeoutError:
        return False
    finally:
        remove()
    return True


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


def _transport_fields(transport: str) -> dict:
    return {
        vol.Required(CONF_TRANSPORT, default=transport): _choices(
            CONF_TRANSPORT, tuple(TRANSPORTS)
        ),
        vol.Optional(CONF_ESPHOME_ENTRY): selector.ConfigEntrySelector(
            selector.ConfigEntrySelectorConfig(integration="esphome")
        ),
    }


def _validate_transport(hass: HomeAssistant, values: dict, saved: str | None = None) -> str | None:
    """Require a compatible live transmitter for a new selection, never to deselect one."""
    if values.get(CONF_TRANSPORT, "bluez") == "bluez":
        values.pop(CONF_ESPHOME_ENTRY, None)
        return None
    node = values.get(CONF_ESPHOME_ENTRY)
    if not node:
        return "select_esphome"
    if node == saved:
        return None
    result = check_node(hass, node)
    return None if result == "ready" else result


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle Tuya Beacon P1 configuration."""

    VERSION = 1

    _verification: asyncio.Task[bool] | None = None
    _replacement: str | None = None

    async def async_step_reconfigure(self, user_input: dict | None = None) -> FlowResult:
        """Replace the key in the same config entry, after passive validation."""
        entry = self._get_reconfigure_entry()
        if not entry.data.get(CONF_MAC):
            return self.async_abort(reason="missing_mac")
        errors = {}
        if user_input is not None:
            value = user_input[CONF_KEY]
            if not value.isascii() or len(value) != 16:
                errors[CONF_KEY] = "invalid_key"
            else:
                self._replacement = value
                self._verification = self.hass.async_create_task(
                    _verify_replacement(self.hass, normalize_mac(entry.data[CONF_MAC]), value)
                )
                return await self.async_step_verify()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Required(CONF_KEY): _key_field()}),
            errors=errors,
        )

    async def async_step_verify(self, user_input: dict | None = None) -> FlowResult:
        assert self._verification is not None
        if self._verification.done():
            return self.async_show_progress_done(next_step_id="finish_reconfigure")
        return self.async_show_progress(
            step_id="verify", progress_action="verify_key", progress_task=self._verification
        )

    async def async_step_finish_reconfigure(self, user_input: dict | None = None) -> FlowResult:
        assert self._verification is not None and self._replacement is not None
        if not self._verification.result():
            return self.async_abort(reason="key_unverified")
        return self.async_update_and_abort(
            self._get_reconfigure_entry(), data_updates={CONF_KEY: self._replacement}
        )

    @callback
    def async_remove(self) -> None:
        if self._verification is not None:
            self._verification.cancel()
            self._verification = None
        self._replacement = None
        super().async_remove()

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
            elif error := _validate_transport(self.hass, user_input):
                errors[CONF_ESPHOME_ENTRY] = error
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
                options = {
                    k: user_input[k]
                    for k in (CONF_TRANSPORT, CONF_ESPHOME_ENTRY)
                    if k in user_input
                }
                return self.async_create_entry(title=title, data=entry_data, options=options)

        indexes = await _detected_adapters(self.hass)
        default = indexes[0] if indexes else DEFAULT_ADAPTER
        if user_input is not None:
            default = user_input.get(CONF_ADAPTER, default)
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
                vol.Required(CONF_MAC): str,
                vol.Required(CONF_KEY): _key_field(),
                **_transport_fields("bluez"),
                vol.Optional(CONF_ADAPTER, default=default): vol.Coerce(int),
                vol.Optional(CONF_COUNTER, default=str(DEFAULT_COUNTER)): str,
            }
        )
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(
                schema, {k: v for k, v in user_input.items() if k != CONF_KEY}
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


def _choices(key: str, options: tuple[str, ...]) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(options), translation_key=key, mode=selector.SelectSelectorMode.DROPDOWN
        )
    )


def _favourite_section(preset: Favourite) -> section:
    return section(
        vol.Schema(
            {
                vol.Required("mode", default=preset.mode): _choices(
                    "favourite_mode", ("white", "colour")
                ),
                vol.Required("brightness", default=preset.brightness): _number(1, 100, "%"),
                vol.Required("kelvin", default=preset.kelvin): _number(1000, 12000, "K"),
                vol.Required("rgb", default=list(preset.rgb)): selector.ColorRGBSelector(),
            }
        ),
        {"collapsed": True},
    )


class OptionsFlow(config_entries.OptionsFlow):
    """Configure the bulb, local radio and optional shared wall switch."""

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self.handler)
        if entry is None:
            return self.async_abort(reason="entry_missing")
        current = Settings.from_entry(entry)
        schema = vol.Schema(
            {
                **_transport_fields(current.transport),
                vol.Required(CONF_ADAPTER, default=current.adapter): _number(0, 65534),
                vol.Required(CONF_AUTO_ADAPTER, default=current.auto_adapter): bool,
                vol.Required(CONF_RESTORE, default=current.restore): bool,
                vol.Required(CONF_WARM, default=current.warm): _number(1000, 12000, "K"),
                vol.Required(CONF_COOL, default=current.cool): _number(1000, 12000, "K"),
                vol.Required(CONF_REVERSE, default=current.reverse): bool,
                vol.Required(CONF_MERGE, default=current.window_ms): _number(0, 300, "ms"),
                vol.Required(CONF_BURST, default=current.burst_ms): _number(300, 1500, "ms"),
                vol.Optional(CONF_SIBLING): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="light")
                ),
                vol.Required(CONF_POWER_RETURN, default=current.power_return): _choices(
                    "power_return", POWER_BEHAVIOURS
                ),
                vol.Required(CONF_REAPPLY, default=current.reapply): bool,
                vol.Required(CONF_NIGHT_LIMIT, default=current.night_limit): _number(1, 100, "%"),
                vol.Required(CONF_NIGHT_KELVIN, default=current.night_kelvin): _number(
                    1000, 12000, "K"
                ),
                vol.Required(CONF_TRANSITION, default=current.transition): _number(0, 300, "s"),
                **{
                    vol.Required(f"favourite_{i}", default=dict): _favourite_section(preset)
                    for i, preset in enumerate(current.favourites, 1)
                },
            }
        )
        errors = {}
        if user_input is not None:
            values = schema(user_input)
            if error := _validate_transport(self.hass, values, current.esphome_entry):
                errors[CONF_ESPHOME_ENTRY] = error
            for key in (
                CONF_ADAPTER,
                CONF_WARM,
                CONF_COOL,
                CONF_MERGE,
                CONF_BURST,
                CONF_NIGHT_LIMIT,
                CONF_NIGHT_KELVIN,
                CONF_TRANSITION,
            ):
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
            if values[CONF_REAPPLY] and not values.get(CONF_SIBLING):
                errors[CONF_REAPPLY] = "need_sibling"
            for i in range(1, len(current.favourites) + 1):
                preset = values[f"favourite_{i}"]
                for key in ("brightness", "kelvin"):
                    if not float(preset[key]).is_integer():
                        errors["base"] = "whole_number"
                    else:
                        preset[key] = int(preset[key])
                if preset["mode"] == "colour" and not any(preset["rgb"]):
                    errors["base"] = "black_colour"
            if not errors:
                return self.async_create_entry(title="", data=values)
            schema = self.add_suggested_values_to_schema(schema, user_input)
        else:
            # Optional suggestions let users clear these fields.
            suggestions = {}
            if current.sibling and (sibling := sibling_entry(self.hass, current.sibling)):
                suggestions[CONF_SIBLING] = sibling.entity_id
            if current.esphome_entry:
                suggestions[CONF_ESPHOME_ENTRY] = current.esphome_entry
            if suggestions:
                schema = self.add_suggested_values_to_schema(schema, suggestions)

        indexes = () if current.transport == "esphome" else await _detected_adapters(self.hass)
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={"adapters": ", ".join(f"hci{i}" for i in indexes) or "—"},
        )
