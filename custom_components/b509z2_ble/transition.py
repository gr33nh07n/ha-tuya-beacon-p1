"""Plan bounded software transitions for a bulb with no native fade command."""

from __future__ import annotations

from dataclasses import dataclass

# Each setting takes a separate advertisement and a counter-correction wait.
# Limit traffic even for a long transition requested by a scene.
MAX_STEPS = 32


@dataclass(frozen=True, slots=True)
class Appearance:
    """The active colour is either a white temperature or a hue/saturation pair."""

    level: int
    colour: int | tuple[float, float]

    def settings(self) -> dict:
        field = "color_temp_kelvin" if isinstance(self.colour, int) else "hs_color"
        return {field: self.colour, "brightness": self.level}

    def blend(self, target: Appearance, fraction: float) -> Appearance:
        """Interpolate hue on the short arc. Cross white/colour through low saturation."""
        if fraction >= 1:
            return target
        level = round(self.level + fraction * (target.level - self.level))
        if isinstance(self.colour, int):
            if isinstance(target.colour, int):
                return Appearance(
                    level, round(self.colour + fraction * (target.colour - self.colour))
                )
            hue, sat = target.colour
            return Appearance(level, (hue, sat * fraction))
        hue, sat = self.colour
        if isinstance(target.colour, int):
            return Appearance(level, (hue, sat * (1 - fraction)))
        end_hue, end_sat = target.colour
        distance = (end_hue - hue + 180) % 360 - 180
        return Appearance(
            level, ((hue + distance * fraction) % 360, sat + (end_sat - sat) * fraction)
        )

    def steps(
        self,
        target: Appearance,
        seconds: float,
        frame_seconds: float,
        *,
        starting: bool,
        stopping: bool,
    ) -> list[tuple[float, Appearance]]:
        """Return start offsets and absolute targets. Always include the final value."""
        white = isinstance(target.colour, int)
        change_mode = white != isinstance(self.colour, int)
        two_frames = (
            white
            and isinstance(self.colour, int)
            and self.level != target.level
            and self.colour != target.colour
        )
        # A mode change and a power command each cost another burst.
        overhead = int(change_mode) + int(starting or stopping)
        cost = 2 if two_frames else 1
        count = min(MAX_STEPS, max(1, (int(seconds / frame_seconds) - overhead) // cost))
        if self.colour == target.colour:
            count = min(count, max(1, abs(self.level - target.level)))
        if count == 1:
            return [(0.0, target)]
        last = max(0.0, seconds - frame_seconds * (cost + int(stopping)))
        return [(last * i / (count - 1), self.blend(target, (i + 1) / count)) for i in range(count)]
