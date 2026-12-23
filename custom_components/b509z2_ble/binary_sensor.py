"""Heartbeat connectivity binary sensor for B509Z2 BLE Beacon."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import B509Z2Device
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the B509Z2 connectivity binary sensor."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([B509Z2OnlineSensor(entry, device)])


class B509Z2OnlineSensor(BinarySensorEntity):
    """Reflect whether a verified 0xD007 heartbeat arrived recently."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "connectivity"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_online"
        self._attr_device_info = device.device_info
        self._last_state: bool | None = None

    @property
    def is_on(self) -> bool:
        """Return True if the bulb sent a heartbeat within the timeout."""
        return self._device.is_online

    async def async_added_to_hass(self) -> None:
        """Share the device expiry timer with the diagnostic sensors."""
        self._last_state = self._device.is_online
        self.async_on_remove(self._device.add_heartbeat_listener(self._refresh))

    @callback
    def _refresh(self, *_args: object) -> None:
        """Write state only when connectivity changes."""
        current = self._device.is_online
        if current != self._last_state:
            self._last_state = current
            self.async_write_ha_state()
