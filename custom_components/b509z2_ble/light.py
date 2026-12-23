"""Light platform for B509Z2 BLE Beacon."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from math import isfinite
from typing import Any

from homeassistant.components.light import ColorMode, LightEntity, LightEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import B509Z2Device, EffectInterrupted
from .const import DOMAIN, REPLY_WAIT_SECONDS
from .protocol import FALLBACK_MIN_FRAME_SECONDS
from .shared_switch import PowerEvent
from .transition import Appearance

_LOGGER = logging.getLogger(__name__)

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
    _attr_supported_features = LightEntityFeature.TRANSITION
    _attr_assumed_state = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._settings = device.settings
        self._attr_min_color_temp_kelvin = self._settings.warm
        self._attr_max_color_temp_kelvin = self._settings.cool
        self._pending: _Adjustments | None = None
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_light"
        self._attr_device_info = device.device_info
        self._activity = device.activity
        self._color_mode = ColorMode.COLOR_TEMP
        self._brightness = 255
        self._preload_level = False
        self._has_settings = False
        self._color_temp_kelvin = self._settings.cool
        self._hs_color: tuple[float, float] = (0.0, 100.0)

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        """Preserve the inactive mode and brightness even when the bulb is off."""
        return RestoredExtraData(
            {
                "color_mode": self._color_mode.value,
                "brightness": self._brightness,
                "preload_level": self._preload_level,
                "has_settings": self._has_settings,
                "color_temp_kelvin": self._color_temp_kelvin,
                "hs_color": list(self._hs_color),
            }
        )

    async def async_added_to_hass(self) -> None:
        """Restore the display without transmitting to the bulb."""
        if self._settings.restore:
            previous = await self.async_get_last_state()
            if previous and previous.state in (STATE_ON, STATE_OFF, STATE_UNKNOWN):
                extra = await self.async_get_last_extra_data()
                values = extra.as_dict() if extra else previous.attributes
                self._restore_values(values)
                if self._activity.source == "initial":
                    self._activity.set_power(
                        None if previous.state == STATE_UNKNOWN else previous.state == STATE_ON,
                        "restored",
                    )
        self.async_on_remove(self._device.register_light(self))
        self.async_on_remove(self._activity.subscribe(self._on_activity))
        self.async_on_remove(self._device.add_dp_listener(self._handle_dp_update))

    def _restore_values(self, values: dict[str, Any]) -> None:
        """Ignore incomplete or invalid preferences from an older install."""
        brightness = values.get("brightness")
        if isinstance(brightness, int) and 1 <= brightness <= 255:
            self._brightness = brightness
            self._preload_level = values.get("preload_level") is True
            self._has_settings = values.get("has_settings", True) is True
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
            return {"power_source": self._activity.source}
        return None

    @callback
    def _on_activity(self, topic: str) -> None:
        if topic == "power":
            self._attr_assumed_state = self._activity.source != "bulb"
            self.async_write_ha_state()
            if (
                self._activity.source == "shared_switch"
                and self.is_on
                and self._settings.reapply
                and self._has_settings
            ):
                stop = self._device.new_effect()
                self._device.entry.async_create_task(
                    self.hass, self._reapply(stop), "Reapply bulb settings", eager_start=False
                )

    @callback
    def _handle_dp_update(self, dp_id: int, dp_type: int, dp_data: bytes) -> None:
        """Apply a decoded Tuya P1 DP upload report to Home Assistant state."""
        updated = False
        if dp_id == 1 and dp_type == 1 and len(dp_data) == 1:
            self._device.cancel_effect()
            self._activity.set_power(dp_data[0] != 0, "bulb")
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
            self._device.cancel_effect()
            if dp_id != 2:
                self._has_settings = True
            if dp_id == 2:
                self._activity.mode_uncertain = False
            # A colour or level report does not confirm the inferred power state.
            if not self._settings.sibling:
                self._attr_assumed_state = False
            self.async_write_ha_state()

    @property
    def is_on(self) -> bool | None:
        """Return power state."""
        return self._activity.is_on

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

    @property
    def appearance(self) -> Appearance:
        colour = self._hs_color if self._color_mode == ColorMode.HS else self._color_temp_kelvin
        return Appearance(self._brightness, colour)

    async def _reapply(self, stop: asyncio.Event) -> None:
        """Reapply only a known appearance after positive evidence of a restart."""
        mains = self._device.mains

        @callback
        def check_evidence(_event: PowerEvent | None) -> None:
            if mains.state != "likely_on" or mains.sibling_status != "available":
                stop.set()

        remove = mains.subscribe(check_evidence)
        try:
            async with self._device.operation(effect=stop):
                check_evidence(None)
                if (
                    stop.is_set()
                    or not self.is_on
                    or self._activity.source != "shared_switch"
                    or not self._device.is_online
                ):
                    return
                with self._activity.measure("reapply"):
                    await self._send_settings(
                        self._constrain(self.appearance.settings()), source="reapplied"
                    )
        except HomeAssistantError:
            _LOGGER.warning(
                "Could not reapply the light settings after power returned. Check transmitter health"
            )
        finally:
            remove()

    def _constrain(self, change: dict) -> dict:
        if self._activity.night_mode:
            return self._settings.night_target(change.get("brightness", self._brightness))
        if self._preload_level and "brightness" not in change:
            return {"brightness": self._brightness, **change}
        return change

    async def async_apply_night(self, *, recover: bool = False) -> None:
        """Apply the cap inside an existing device operation."""
        await self._send_settings(
            self._settings.night_target(self._brightness),
            source="recovery" if recover else "command",
            preload=True,
            force_on=recover,
        )

    async def async_favourite(self, index: int) -> None:
        """A preset is one explicit action, separate from slider consolidation."""
        change = self._settings.favourites[index].target()
        if self._settings.transition:
            await self._transition(change, self._settings.transition, "favourite")
        else:
            async with self._device.operation():
                await self._apply(change, command="favourite")

    async def _transition(self, change: dict, seconds: float, command: str) -> None:
        """Keep the radio free between steps and stop as soon as a newer action arrives."""
        stop = self._device.new_effect()
        async with self._device.operation(effect=stop):
            if stop.is_set():
                return
            stopping = command == "turn_off"
            current = self.appearance
            if stopping:
                if not self.is_on or current.level <= 1:
                    with self._activity.measure(command):
                        await self._switch_off()
                    return
                target = Appearance(1, current.colour)
            else:
                if not change and self.is_on:
                    await self._apply({}, command=command)
                    return
                change = self._constrain(change)
                colour = change.get("hs_color", change.get("color_temp_kelvin", current.colour))
                target = Appearance(
                    max(1, min(255, int(change.get("brightness", current.level)))),
                    self._settings.clamp(int(colour))
                    if isinstance(colour, (int, float))
                    else tuple(colour),
                )
                if not self.is_on:
                    current = Appearance(1, target.colour)
                elif current == target:
                    await self._apply(change, command=command)
                    return
                if self._activity.night_mode:
                    # Never interpolate through a brighter or coloured intermediate setting.
                    current = Appearance(
                        min(current.level, round(self._settings.night_limit * 255 / 100)),
                        target.colour,
                    )

            frame_seconds = self._settings.burst_ms / 1000
            if (
                self._device.adapter.name != "ESPHome"
                and self._device.adapter.info
                and self._device.adapter.info.interval_control is False
            ):
                frame_seconds = max(frame_seconds, FALLBACK_MIN_FRAME_SECONDS)
            steps = current.steps(
                target, seconds, frame_seconds + 0.25, starting=not self.is_on, stopping=stopping
            )
            loop = asyncio.get_running_loop()
            start = loop.time()
            with self._activity.measure(command):
                for index, (offset, step) in enumerate(steps):
                    if delay := max(0, start + offset - loop.time()):
                        with suppress(TimeoutError):
                            await asyncio.wait_for(stop.wait(), timeout=delay)
                    if stop.is_set():
                        raise EffectInterrupted
                    if stopping and len(steps) == 1:
                        break
                    update = step.settings()
                    if self.is_on and not self._activity.mode_uncertain:
                        if self.appearance.colour == step.colour:
                            update.pop("color_temp_kelvin", None)
                            update.pop("hs_color", None)
                        if self._brightness == step.level and not (
                            "color_temp_kelvin" in update and self._color_mode == ColorMode.HS
                        ):
                            update.pop("brightness", None)
                    if not update:
                        continue
                    await self._send_settings(update, preload=not self.is_on)
                    if index + 1 < len(steps):
                        # Limit the number of unsaved counters during long fades.
                        self._device.save_settings()
                if stopping:
                    await self._switch_off(restore_level=current.level if len(steps) > 1 else None)

    @staticmethod
    def _command(change: dict) -> str:
        if "hs_color" in change:
            return "colour"
        if "color_temp_kelvin" in change:
            return "temperature"
        return "brightness" if "brightness" in change else "turn_on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Merge only overlapping slider changes. Explicit power always goes through."""
        change = {
            key: kwargs[key]
            for key in ("brightness", "hs_color", "color_temp_kelvin")
            if kwargs.get(key) is not None
        }
        if seconds := kwargs.get("transition", self._settings.transition):
            await self._transition(change, seconds, self._command(change))
            return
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

    async def _apply(self, kwargs: dict[str, Any], *, command: str | None = None) -> None:
        """Publish a setting only after the relevant frames have succeeded."""
        with self._activity.measure(command or self._command(kwargs)):
            await self._send_settings(self._constrain(kwargs), force_on=not kwargs)

    async def _send_settings(
        self,
        kwargs: dict[str, Any],
        *,
        preload: bool = False,
        force_on: bool = False,
        source: str = "command",
    ) -> None:
        brightness = kwargs.get("brightness")
        kelvin = kwargs.get("color_temp_kelvin")
        hs = kwargs.get("hs_color")
        level = self._brightness if brightness is None else max(1, min(255, int(brightness)))
        power = not self.is_on or force_on
        preload = preload or self._activity.night_mode or self._preload_level
        if power and not preload:
            await self._device.send_frame("on")

        colour = None
        if hs is not None or (
            kelvin is None and brightness is not None and self._color_mode == ColorMode.HS
        ):
            hue, saturation = self._hs_color if hs is None else hs
            colour = (float(hue) % 360, max(0.0, min(100.0, float(saturation))))
            # Load the destination value before switching to colour mode.
            value = max(1, round(level * 100 / 255))
            await self._device.send_frame(
                "color", (round(colour[0]) % 360, round(colour[1]), value)
            )
            if self._color_mode != ColorMode.HS or self._activity.mode_uncertain:
                await self._device.send_frame("work_mode", 1)
        else:
            if kelvin is None and brightness is not None and self._activity.mode_uncertain:
                kelvin = self._color_temp_kelvin
            raw_level = round(10 + (level - 1) * 990 / 254)
            if brightness is not None and preload:
                await self._device.send_frame("brightness", raw_level)
            if kelvin is not None:
                kelvin = self._settings.clamp(int(kelvin))
                await self._device.send_frame(
                    "temperature", self._settings.encode_temperature(kelvin)
                )
            if brightness is not None and not preload:
                await self._device.send_frame("brightness", raw_level)
            if kelvin is not None and (
                self._color_mode != ColorMode.COLOR_TEMP or self._activity.mode_uncertain
            ):
                await self._device.send_frame("work_mode", 0)

        if power and preload:
            if source == "recovery":
                await self._device.send_frame("on", wait=REPLY_WAIT_SECONDS)
            else:
                await self._device.send_frame("on")
        if colour is not None:
            self._hs_color = colour
            self._color_mode = ColorMode.HS
        elif kelvin is not None:
            self._color_temp_kelvin = kelvin
            self._color_mode = ColorMode.COLOR_TEMP
        if colour is not None or kelvin is not None:
            self._activity.mode_uncertain = False
        if brightness is not None:
            self._brightness = level
            self._preload_level = False
        if kwargs:
            self._has_settings = True
        self._activity.set_power(True, source)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Fade down if requested, then switch off and cancel any timer."""
        if seconds := kwargs.get("transition", self._settings.transition):
            await self._transition({}, seconds, "turn_off")
            return
        async with self._device.operation():
            with self._activity.measure("turn_off"):
                await self._switch_off()

    async def _switch_off(self, *, restore_level: int | None = None) -> None:
        await self._device.send_frame("off")
        if restore_level is not None:
            self._brightness = restore_level
            self._preload_level = True
        self._activity.set_power(False, "command")
        if self._device.timer.end is not None:
            await self._device.send_frame("countdown", 0)
            self._device.timer.set_seconds(0)
