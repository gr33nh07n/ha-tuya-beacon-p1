"""Power recovery and timer controls for B509Z2 BLE Beacon."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import B509Z2Device
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the bulb buttons."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            B509Z2RecoveryButton(entry, device),
            CancelCountdownButton(device),
            MarkPowerButton(device, True),
            MarkPowerButton(device, False),
            *(FavouriteButton(device, i) for i in range(len(device.settings.favourites))),
        ]
    )


class FavouriteButton(ButtonEntity):
    """Recall one configurable preset on this bulb."""

    _attr_has_entity_name = True
    _attr_translation_key = "favourite"
    _attr_icon = "mdi:star"

    def __init__(self, device: B509Z2Device, index: int) -> None:
        self._device = device
        self._index = index
        self._attr_unique_id = f"{device.entry.entry_id}_favourite_{index + 1}"
        self._attr_translation_placeholders = {"number": str(index + 1)}
        self._attr_device_info = device.device_info

    @property
    def extra_state_attributes(self) -> dict:
        preset = self._device.settings.favourites[self._index]
        target = preset.target()
        if "color_temp_kelvin" in target:
            target["color_temp_kelvin"] = self._device.settings.clamp(preset.kelvin)
        return target

    async def async_press(self) -> None:
        await self._device.light.async_favourite(self._index)


class MarkPowerButton(ButtonEntity):
    """Correct the state displayed by Home Assistant without using the radio."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:lightbulb-alert-outline"

    def __init__(self, device: B509Z2Device, on: bool) -> None:
        self._device = device
        self._on = on
        self._attr_translation_key = "mark_on" if on else "mark_off"
        self._attr_unique_id = f"{device.entry.entry_id}_{self._attr_translation_key}"
        self._attr_device_info = device.device_info

    async def async_press(self) -> None:
        await self._device.async_mark_power(self._on)


class B509Z2RecoveryButton(ButtonEntity):
    """Recover the session and turn the bulb on after it loses power."""

    entity_description = ButtonEntityDescription(
        key="recover_after_power_loss",
        translation_key="recover_after_power_loss",
        icon="mdi:sync-alert",
    )
    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{entry.entry_id}_recover_after_power_loss"
        self._attr_device_info = device.device_info

    async def async_press(self) -> None:
        """Send the captured bootstrap followed immediately by ON."""
        await self._device.async_recover_after_power_loss()


class CancelCountdownButton(ButtonEntity):
    """Cancel a running hardware timer, including one started elsewhere."""

    _attr_has_entity_name = True
    _attr_translation_key = "cancel_countdown"
    _attr_icon = "mdi:timer-cancel-outline"

    def __init__(self, device: B509Z2Device) -> None:
        self._device = device
        self._attr_unique_id = f"{device.entry.entry_id}_cancel_countdown"
        self._attr_device_info = device.device_info

    async def async_press(self) -> None:
        await self._device.async_set_countdown(0)
