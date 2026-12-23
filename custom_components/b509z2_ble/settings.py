"""Per-bulb options and the reversible white temperature conversion."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry

from .const import CONF_ADAPTER

CONF_RESTORE = "restore_state"
CONF_WARM = "warm_kelvin"
CONF_COOL = "cool_kelvin"
CONF_REVERSE = "reverse_temperature"
CONF_MERGE = "slider_window_ms"
CONF_BURST = "advertising_ms"
CONF_SIBLING = "sibling_light"

DEFAULT_WARM = 2000
DEFAULT_COOL = 6500
DEFAULT_WINDOW = 75
DEFAULT_BURST = 500


@dataclass(frozen=True, slots=True)
class Settings:
    """A single set of settings for the lifetime of a loaded entry."""

    adapter: int
    restore: bool = True
    warm: int = DEFAULT_WARM
    cool: int = DEFAULT_COOL
    reverse: bool = False
    window_ms: int = DEFAULT_WINDOW
    burst_ms: int = DEFAULT_BURST
    sibling: str | None = None

    @classmethod
    def from_entry(cls, entry: ConfigEntry) -> Settings:
        options = getattr(entry, "options", {})
        return cls(
            adapter=int(options.get(CONF_ADAPTER, entry.data[CONF_ADAPTER])),
            restore=options.get(CONF_RESTORE, True),
            warm=int(options.get(CONF_WARM, DEFAULT_WARM)),
            cool=int(options.get(CONF_COOL, DEFAULT_COOL)),
            reverse=options.get(CONF_REVERSE, False),
            window_ms=int(options.get(CONF_MERGE, DEFAULT_WINDOW)),
            burst_ms=int(options.get(CONF_BURST, DEFAULT_BURST)),
            sibling=options.get(CONF_SIBLING),
        )

    def clamp(self, kelvin: int) -> int:
        return min(self.cool, max(self.warm, kelvin))

    def encode_temperature(self, kelvin: int) -> int:
        raw = round((self.clamp(kelvin) - self.warm) * 1000 / (self.cool - self.warm))
        return 1000 - raw if self.reverse else raw

    def decode_temperature(self, raw: int) -> int:
        raw = min(1000, max(0, raw))
        if self.reverse:
            raw = 1000 - raw
        return self.warm + round(raw * (self.cool - self.warm) / 1000)
