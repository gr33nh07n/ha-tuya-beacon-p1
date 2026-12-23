"""Optional warm-white brightness limit for each bulb."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import B509Z2Device
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the per-bulb night switch."""
    async_add_entities([NightModeSwitch(hass.data[DOMAIN][entry.entry_id])])


class NightModeSwitch(SwitchEntity):
    """Apply immediately to a lit bulb. Do not wake an off or unknown bulb."""

    _attr_has_entity_name = True
    _attr_translation_key = "night_mode"
    _attr_icon = "mdi:weather-night"
    _attr_should_poll = False

    def __init__(self, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{device.entry.entry_id}_night_mode"
        self._attr_device_info = device.device_info

    @property
    def is_on(self) -> bool:
        return self._device.activity.night_mode

    @property
    def extra_state_attributes(self) -> dict:
        settings = self._device.settings
        return {
            "max_brightness_pct": settings.night_limit,
            "color_temp_kelvin": settings.clamp(settings.night_kelvin),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        async with self._device.operation():
            if self._device.activity.is_on:
                with self._device.activity.measure("night_mode"):
                    await self._device.light.async_apply_night()
            self._set_mode(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        async with self._device.operation():
            self._set_mode(False)

    def _set_mode(self, enabled: bool) -> None:
        self._device.activity.night_mode = enabled
        self._device.save_settings()
        self.async_write_ha_state()
