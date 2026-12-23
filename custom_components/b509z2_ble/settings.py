"""Per-bulb options and the reversible white temperature conversion."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.util.color import color_RGB_to_hs

from .const import CONF_ADAPTER

CONF_RESTORE = "restore_state"
CONF_WARM = "warm_kelvin"
CONF_COOL = "cool_kelvin"
CONF_REVERSE = "reverse_temperature"
CONF_MERGE = "slider_window_ms"
CONF_BURST = "advertising_ms"
CONF_SIBLING = "sibling_light"
CONF_POWER_RETURN = "power_return"
CONF_REAPPLY = "reapply_settings"
CONF_AUTO_ADAPTER = "auto_adapter"
CONF_TRANSPORT = "transport"
CONF_ESPHOME_ENTRY = "esphome_entry"
TRANSPORTS = {
    "bluez": ("bluez",),
    "esphome": ("esphome",),
    "esphome_first": ("esphome", "bluez"),
    "bluez_first": ("bluez", "esphome"),
}
CONF_NIGHT_LIMIT = "night_limit"
CONF_NIGHT_KELVIN = "night_kelvin"
CONF_TRANSITION = "transition_seconds"
POWER_BEHAVIOURS = ("assume_on", "assume_off", "previous", "unknown")

DEFAULT_WARM = 2000
DEFAULT_COOL = 6500
DEFAULT_WINDOW = 75
DEFAULT_BURST = 500


@dataclass(frozen=True, slots=True)
class Favourite:
    """A colour or white preset with an independent brightness percentage."""

    mode: str
    brightness: int
    kelvin: int
    rgb: tuple[int, int, int]

    def target(self) -> dict:
        level = round(self.brightness * 255 / 100)
        if self.mode == "colour":
            return {"brightness": level, "hs_color": color_RGB_to_hs(*self.rgb)}
        return {"brightness": level, "color_temp_kelvin": self.kelvin}


DEFAULT_FAVOURITES = (
    Favourite("white", 40, 2700, (255, 140, 30)),
    Favourite("white", 100, 5000, (80, 180, 255)),
    Favourite("colour", 65, 3000, (255, 90, 20)),
    Favourite("colour", 50, 4000, (35, 80, 255)),
)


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
    power_return: str = "assume_on"
    reapply: bool = False
    auto_adapter: bool = True
    transport: str = "bluez"
    esphome_entry: str | None = None
    night_limit: int = 15
    night_kelvin: int = 2200
    transition: int = 0
    favourites: tuple[Favourite, ...] = DEFAULT_FAVOURITES

    @classmethod
    def from_entry(cls, entry: ConfigEntry) -> Settings:
        options = getattr(entry, "options", {})
        favourites = []
        for index, default in enumerate(DEFAULT_FAVOURITES, 1):
            values = options.get(f"favourite_{index}")
            if values:
                favourites.append(
                    Favourite(
                        values["mode"],
                        int(values["brightness"]),
                        int(values["kelvin"]),
                        tuple(values["rgb"]),
                    )
                )
            else:
                favourites.append(default)
        return cls(
            adapter=int(options.get(CONF_ADAPTER, entry.data[CONF_ADAPTER])),
            restore=options.get(CONF_RESTORE, True),
            warm=int(options.get(CONF_WARM, DEFAULT_WARM)),
            cool=int(options.get(CONF_COOL, DEFAULT_COOL)),
            reverse=options.get(CONF_REVERSE, False),
            window_ms=int(options.get(CONF_MERGE, DEFAULT_WINDOW)),
            burst_ms=int(options.get(CONF_BURST, DEFAULT_BURST)),
            sibling=options.get(CONF_SIBLING),
            power_return=options.get(CONF_POWER_RETURN, "assume_on"),
            reapply=options.get(CONF_REAPPLY) is True,
            auto_adapter=options.get(CONF_AUTO_ADAPTER, True),
            transport=options.get(CONF_TRANSPORT, "bluez"),
            esphome_entry=options.get(CONF_ESPHOME_ENTRY),
            night_limit=int(options.get(CONF_NIGHT_LIMIT, 15)),
            night_kelvin=int(options.get(CONF_NIGHT_KELVIN, 2200)),
            transition=int(options.get(CONF_TRANSITION, 0)),
            favourites=tuple(favourites),
        )

    def night_target(self, brightness: int) -> dict[str, int]:
        """Constrain requests to a warm white below the selected maximum."""
        return {
            "brightness": min(brightness, round(self.night_limit * 255 / 100)),
            "color_temp_kelvin": self.clamp(self.night_kelvin),
        }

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
