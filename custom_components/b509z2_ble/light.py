"""Light platform for B509Z2 BLE Beacon."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import B509Z2Device
from .const import DOMAIN

MIN_KELVIN = 2000
MAX_KELVIN = 6500


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the B509Z2 light."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2Light(entry, device)])


class B509Z2Light(LightEntity):
    """B509Z2 RGB+CCT light controlled by Tuya Beacon P1 advertisements."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.HS}
    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN
    _attr_assumed_state = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._entry = entry
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_light"
        self._attr_device_info = device.device_info
        self._is_on = False
        self._color_mode = ColorMode.COLOR_TEMP
        self._brightness = 255
        self._color_temp_kelvin = MAX_KELVIN
        self._hs_color: tuple[float, float] = (0.0, 100.0)
        self._unsub_dp: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to real DP upload updates from the bulb."""
        self._unsub_dp = self._device.add_dp_listener(self._handle_dp_update)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from DP upload updates."""
        if self._unsub_dp is not None:
            self._unsub_dp()
            self._unsub_dp = None

    @callback
    def _handle_dp_update(self, dp_id: int, dp_type: int, dp_data: bytes) -> None:
        """Apply a decoded Tuya P1 DP upload report to Home Assistant state."""
        updated = False
        if dp_id == 1 and dp_type == 1 and len(dp_data) == 1:
            self._is_on = dp_data[0] != 0
            updated = True
        elif dp_id == 2 and dp_type == 4 and len(dp_data) == 1:
            if dp_data[0] == 0:
                self._color_mode = ColorMode.COLOR_TEMP
                updated = True
            elif dp_data[0] == 1:
                self._color_mode = ColorMode.HS
                updated = True
        elif dp_id == 3 and dp_type == 2 and len(dp_data) == 4:
            raw = max(10, min(1000, int.from_bytes(dp_data, "big")))
            self._brightness = 1 + round((raw - 10) * 254 / 990)
            updated = True
        elif dp_id == 4 and dp_type == 2 and len(dp_data) == 4:
            raw = max(0, min(1000, int.from_bytes(dp_data, "big")))
            self._color_temp_kelvin = round(
                MIN_KELVIN + raw * (MAX_KELVIN - MIN_KELVIN) / 1000
            )
            updated = True
        elif dp_id == 11 and dp_type == 0 and len(dp_data) == 4:
            hue = int.from_bytes(dp_data[0:2], "big") % 360
            sat = max(0, min(100, dp_data[2]))
            val = max(0, min(100, dp_data[3]))
            self._hs_color = (float(hue), float(sat))
            self._brightness = round(val * 255 / 100)
            self._color_mode = ColorMode.HS
            updated = True
        if updated:
            self._attr_assumed_state = False
            self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        """Return power state."""
        return self._is_on

    @property
    def color_mode(self) -> ColorMode:
        """Return active color mode (color_temp or hs)."""
        return self._color_mode

    @property
    def brightness(self) -> int:
        """Return brightness (0..255)."""
        return self._brightness

    @property
    def color_temp_kelvin(self) -> int:
        """Return color temperature in Kelvin."""
        return self._color_temp_kelvin

    @property
    def hs_color(self) -> tuple[float, float]:
        """Return hue/saturation tuple (0..360, 0..100)."""
        return self._hs_color

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Apply one complete light request before publishing optimistic state."""
        async with self._device.operation():
            brightness = kwargs.get("brightness")
            kelvin = kwargs.get("color_temp_kelvin")
            hs = kwargs.get("hs_color")
            level = self._brightness if brightness is None else max(1, min(255, int(brightness)))
            if not self._is_on or (brightness is None and kelvin is None and hs is None):
                await self._device.send_frame("on")

            if hs is not None or (
                kelvin is None and brightness is not None and self._color_mode == ColorMode.HS
            ):
                hue, saturation = self._hs_color if hs is None else hs
                colour = (float(hue) % 360, max(0.0, min(100.0, float(saturation))))
                # Set the destination value before activating the mode. Switching
                # first can briefly display the bulb's previous colour.
                value = max(1, round(level * 100 / 255))
                await self._device.send_frame(
                    "color", (round(colour[0]) % 360, round(colour[1]), value)
                )
                if self._color_mode != ColorMode.HS:
                    await self._device.send_frame("work_mode", 1)
                self._hs_color = colour
                self._color_mode = ColorMode.HS
            else:
                if kelvin is not None:
                    kelvin = max(MIN_KELVIN, min(MAX_KELVIN, int(kelvin)))
                    raw = round((kelvin - MIN_KELVIN) * 1000 / (MAX_KELVIN - MIN_KELVIN))
                    await self._device.send_frame("temperature", raw)
                if brightness is not None:
                    await self._device.send_frame("brightness", round(10 + (level - 1) * 990 / 254))
                if kelvin is not None:
                    if self._color_mode != ColorMode.COLOR_TEMP:
                        await self._device.send_frame("work_mode", 0)
                    self._color_temp_kelvin = kelvin
                    self._color_mode = ColorMode.COLOR_TEMP
            if brightness is not None:
                self._brightness = level
            self._is_on = True
            self._attr_assumed_state = True
            self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light."""
        async with self._device.operation():
            await self._device.send_frame("off")
            self._is_on = False
            self._attr_assumed_state = True
            self.async_write_ha_state()
