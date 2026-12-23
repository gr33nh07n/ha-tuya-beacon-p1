"""Light platform for B509Z2 BLE Beacon."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from math import isfinite
from typing import Any

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import B509Z2Device
from .const import DOMAIN
from .shared_switch import PowerEvent

# The device serialises actions. Let overlapping slider services enter together.
PARALLEL_UPDATES = 0


@dataclass
class _Adjustments:
    """The requests that arrived before this bulb could start its next adjustment."""

    sequence: int
    ready_at: float
    requests: dict[object, dict[str, Any]] = field(default_factory=dict)
    started: bool = False
    error: BaseException | None = None

    def merged(self) -> dict[str, Any]:
        """Keep the latest brightness and only the last requested colour mode."""
        result = {}
        for change in self.requests.values():
            if "hs_color" in change:
                result.pop("color_temp_kelvin", None)
            elif "color_temp_kelvin" in change:
                result.pop("hs_color", None)
            result.update(change)
        return result


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the B509Z2 light."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2Light(entry, device)])


class B509Z2Light(LightEntity, RestoreEntity):
    """B509Z2 RGB+CCT light controlled by Tuya Beacon P1 advertisements."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.HS}
    _attr_should_poll = False
    _attr_assumed_state = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._settings = device.settings
        self._attr_min_color_temp_kelvin = self._settings.warm
        self._attr_max_color_temp_kelvin = self._settings.cool
        self._pending: _Adjustments | None = None
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_light"
        self._attr_device_info = device.device_info
        self._is_on = False
        self._power_source = "initial"
        self._before_loss: bool | None = None
        self._color_mode = ColorMode.COLOR_TEMP
        self._brightness = 255
        self._color_temp_kelvin = self._settings.cool
        self._hs_color: tuple[float, float] = (0.0, 100.0)

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Preserve the inactive mode and brightness even when the bulb is off."""
        return RestoredExtraData(
            {
                "color_mode": self._color_mode.value,
                "brightness": self._brightness,
                "color_temp_kelvin": self._color_temp_kelvin,
                "hs_color": list(self._hs_color),
            }
        )

    async def async_added_to_hass(self) -> None:
        """Restore the display without transmitting to the bulb."""
        if self._settings.restore:
            previous = await self.async_get_last_state()
            if previous and previous.state in (STATE_ON, STATE_OFF):
                extra = await self.async_get_last_extra_data()
                values = extra.as_dict() if extra else previous.attributes
                self._restore_values(values)
                self._is_on = previous.state == STATE_ON and not self._device.timer.expired
                self._power_source = "timer" if self._device.timer.expired else "restored"
        if self._settings.sibling:
            self.async_on_remove(self._device.mains.subscribe(self._mains_changed))
        self.async_on_remove(self._device.add_dp_listener(self._handle_dp_update))
        self.async_on_remove(self._device.timer.subscribe(self._timer_changed))

    def _restore_values(self, values: dict[str, Any]) -> None:
        """Ignore incomplete or invalid preferences from an older install."""
        brightness = values.get("brightness")
        if isinstance(brightness, int) and 1 <= brightness <= 255:
            self._brightness = brightness
        kelvin = values.get("color_temp_kelvin")
        if isinstance(kelvin, int):
            self._color_temp_kelvin = self._settings.clamp(kelvin)
        hs = values.get("hs_color")
        if (
            isinstance(hs, (list, tuple))
            and len(hs) == 2
            and all(isinstance(v, (int, float)) and isfinite(v) for v in hs)
            and 0 <= hs[0] <= 360
            and 0 <= hs[1] <= 100
        ):
            self._hs_color = (float(hs[0]) % 360, float(hs[1]))
            if values.get("color_mode") == ColorMode.HS:
                self._color_mode = ColorMode.HS

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        if self._settings.sibling:
            return {"power_source": self._power_source}
        return None

    @callback
    def _mains_changed(self, event: PowerEvent | None) -> None:
        """Change the estimate only. Never send frames or copy another light's settings."""
        if event is None:
            return
        if event == "lost":
            self._before_loss = self._is_on
            self._is_on = False
        elif event == "resume":
            if self._before_loss is None:
                return
            self._is_on = self._before_loss
        else:
            self._is_on = True
        self._power_source = "shared_switch" if event != "resume" else "previous"
        self._attr_assumed_state = True
        self.async_write_ha_state()

    def _set_power(self, on: bool, source: str) -> None:
        self._device.mains.override(reset=source != "command")
        self._before_loss = None
        self._is_on = on
        self._power_source = source
        self._attr_assumed_state = source != "bulb"
        self.async_write_ha_state()

    @callback
    def _timer_changed(self, expired: bool) -> None:
        if expired:
            self._set_power(False, "timer")

    @callback
    def _handle_dp_update(self, dp_id: int, dp_type: int, dp_data: bytes) -> None:
        """Apply a decoded Tuya P1 DP upload report to Home Assistant state."""
        updated = False
        if dp_id == 1 and dp_type == 1 and len(dp_data) == 1:
            self._set_power(dp_data[0] != 0, "bulb")
            return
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
            self._color_temp_kelvin = self._settings.decode_temperature(raw)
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
            # A colour or level report does not confirm the inferred power state.
            if not self._settings.sibling:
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
        """Merge only overlapping slider changes. Explicit power always goes through."""
        change = {
            key: kwargs[key]
            for key in ("brightness", "hs_color", "color_temp_kelvin")
            if kwargs.get(key) is not None
        }
        if not change or not self._settings.window_ms:
            async with self._device.operation():
                await self._apply(change)
            return

        loop = asyncio.get_running_loop()
        sequence = self._device.control_sequence
        batch = self._pending
        if batch is None or batch.sequence != sequence:
            self._pending = batch = _Adjustments(
                sequence, loop.time() + self._settings.window_ms / 1000
            )
        token = object()
        batch.requests[token] = change
        owner = False
        try:
            # The first remaining caller sends for everyone. Queued callers
            # retain their position relative to power, timer and recovery actions.
            async with self._device.operation(adjusting=True):
                if batch.started:
                    if batch.error is not None:
                        raise batch.error
                    return
                if (delay := batch.ready_at - loop.time()) > 0:
                    await asyncio.sleep(delay)
                owner = batch.started = True
                if self._pending is batch:
                    self._pending = None
                await self._apply(batch.merged())
        except BaseException as error:
            if owner:
                batch.error = error
            raise
        finally:
            del batch.requests[token]
            if not batch.requests and self._pending is batch:
                self._pending = None

    async def _apply(self, kwargs: dict[str, Any]) -> None:
        """Publish the new state only after all frames of this action succeed."""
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
                kelvin = self._settings.clamp(int(kelvin))
                raw = self._settings.encode_temperature(kelvin)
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
        self._set_power(True, "command")

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light."""
        async with self._device.operation():
            await self._device.send_frame("off")
            self._set_power(False, "command")
            if self._device.timer.end is not None:
                await self._device.send_frame("countdown", 0)
                self._device.timer.set_seconds(0)
