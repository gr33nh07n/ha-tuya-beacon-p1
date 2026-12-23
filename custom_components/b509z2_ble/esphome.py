"""Send a single encrypted advertisement over an existing ESPHome connection."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

if TYPE_CHECKING:
    from aioesphomeapi import APIClient, UserService

ACTION = "tuya_beacon_p1_send"
# Up to three one-second GAP waits and a 1.5 second burst, plus network time.
RESPONSE_TIMEOUT = 6.0


class ESPHomeError(HomeAssistantError):
    """Never include device names, frames or raw API errors in diagnostics."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(translation_domain=DOMAIN, translation_key=reason)


def _endpoint(hass: HomeAssistant, entry_id: str | None) -> tuple[APIClient, UserService]:
    """Use the selected entry's live connection. Never resolve a node by its name."""
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    runtime = getattr(entry, "runtime_data", None)
    if (
        not entry
        or entry.domain != "esphome"
        or not runtime
        or not getattr(runtime, "available", False)
        or not getattr(runtime.client, "is_connected", False)
    ):
        raise ESPHomeError("esphome_offline")

    # Import only for a loaded ESPHome entry. BlueZ has no ESPHome dependency.
    try:
        from aioesphomeapi import ZERO_NOISE_PSK, SupportsResponseType, UserServiceArgType
    except ImportError:
        raise ESPHomeError("esphome_incompatible") from None

    if not getattr(runtime.client, "noise_psk", None) or runtime.client.noise_psk == ZERO_NOISE_PSK:
        raise ESPHomeError("esphome_insecure")
    for service in getattr(runtime, "services", {}).values():
        if (
            service.name == ACTION
            and service.supports_response == SupportsResponseType.STATUS
            and [(arg.name, arg.type) for arg in service.args]
            == [("frame", UserServiceArgType.STRING), ("duration_ms", UserServiceArgType.INT)]
        ):
            return runtime.client, service
    raise ESPHomeError("esphome_incompatible")


def check_node(hass: HomeAssistant, entry_id: str | None) -> str:
    """Inspect the negotiated service without sending a test command."""
    try:
        _endpoint(hass, entry_id)
    except ESPHomeError as error:
        return error.reason
    return "ready"


async def async_transmit(
    hass: HomeAssistant, entry_id: str | None, data: bytes, duration_ms: int
) -> bool:
    """Wait for a confirmed stop. Never retry a possibly transmitted packet."""
    client, action = _endpoint(hass, entry_id)
    from aioesphomeapi import APIConnectionError

    try:
        # False requests a status response. None would be fire-and-forget.
        async with asyncio.timeout(RESPONSE_TIMEOUT):
            response = await client.execute_service(
                action,
                {"frame": data.hex(), "duration_ms": duration_ms},
                return_response=False,
                timeout=RESPONSE_TIMEOUT,
            )
    except (APIConnectionError, OSError, RuntimeError, ValueError):
        raise ESPHomeError("esphome_uncertain") from None

    if response is not None and response.success is True:
        return True
    error = response.error_message if response is not None else None
    if error in ("p1_busy", "p1_unavailable"):
        raise ESPHomeError("esphome_unavailable")
    if error == "p1_invalid":
        raise ESPHomeError("esphome_rejected")
    raise ESPHomeError("esphome_uncertain")
