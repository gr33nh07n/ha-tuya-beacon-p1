"""Home Assistant diagnostics. Only include non-identifying operational data."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from . import B509Z2Device
from .const import DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return a snapshot without configuration, identifiers or packet contents."""
    device: B509Z2Device | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if device is None:
        return {"loaded": False}
    adapter = device.adapter
    return {
        "loaded": True,
        "transmitter": {
            "adapter": adapter.name,
            "status": adapter.status,
            "last_check": adapter.last_check.isoformat() if adapter.last_check else None,
            **adapter.adapter_attributes(),
            **adapter.health_attributes(),
        },
        "receiver": {
            "listening": device.listening,
            "online": device.is_online,
            "rssi_dbm": device.rssi,
            "last_seen": device.last_seen.isoformat() if device.last_seen else None,
        },
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Each entry has one bulb. Expose the same report on the device page."""
    return await async_get_config_entry_diagnostics(hass, entry)
