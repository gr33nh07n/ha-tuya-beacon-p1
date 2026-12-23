"""Countdown timer number entity for B509Z2 BLE Beacon."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import B509Z2Device
from .const import DOMAIN
from .countdown import MAX_COUNTDOWN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the B509Z2 countdown timer entity."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2CountdownNumber(entry, device)])


class B509Z2CountdownNumber(NumberEntity):
    """Countdown timer (Tuya DP 7, 0..86400 seconds)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "countdown"
    _attr_icon = "mdi:timer-outline"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_COUNTDOWN
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_assumed_state = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_countdown"
        self._attr_device_info = device.device_info
        self._attr_native_value = device.timer.duration

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._device.timer.subscribe(self._refresh))
        self._attr_native_value = self._device.timer.duration

    @callback
    def _refresh(self, _expired: bool) -> None:
        if self._attr_native_value != self._device.timer.duration:
            self._attr_native_value = self._device.timer.duration
            self.async_write_ha_state()

    async def async_set_native_value(self, value: float) -> None:
        """Keep the editable duration still while the separate sensor counts down."""
        await self._device.async_set_countdown(max(0, min(MAX_COUNTDOWN, round(value))))
