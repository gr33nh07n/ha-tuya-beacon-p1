"""Shared light state and completed user actions for one bulb."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from math import isfinite
from time import monotonic

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .shared_switch import MainsMonitor, PowerEvent

POWER_SOURCES = [
    "initial",
    "restored",
    "command",
    "recovery",
    "manual",
    "bulb",
    "timer",
    "shared_switch",
    "previous",
]
COMMANDS = [
    "turn_on",
    "turn_off",
    "brightness",
    "colour",
    "temperature",
    "set_timer",
    "cancel_timer",
    "recovery",
]


class Activity:
    """Share one estimate between light, recovery, corrections and sensors."""

    def __init__(self, mains: MainsMonitor) -> None:
        self._mains = mains
        self.is_on = False
        self.source = "initial"
        self.before_loss: bool | None = None
        self.mode_uncertain = False
        self.command: str | None = None
        self.duration: float | None = None
        self.sent_at: datetime | None = None
        self._listeners: set[Callable[[str], None]] = set()

    def subscribe(self, listener: Callable[[str], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def _notify(self, topic: str) -> None:
        for listener in tuple(self._listeners):
            listener(topic)

    @callback
    def set_power(self, on: bool, source: str) -> None:
        """A newer command, correction or power report wins over delayed recovery."""
        if source != "restored":
            self._mains.override(source)
            self.before_loss = None
        self.is_on = on
        self.source = source
        self._notify("power")

    @callback
    def mains_changed(self, event: PowerEvent | None) -> None:
        """Passive evidence never transmits or copies the other light's output."""
        if event == "lost":
            self.before_loss = self.is_on
            self.is_on = False
        elif event == "resume" and self.before_loss is not None:
            self.is_on = self.before_loss
            self.before_loss = None
        elif event == "restart":
            self.is_on = True
            self.before_loss = None
        else:
            return
        self.source = "previous" if event == "resume" else "shared_switch"
        self._notify("power")

    @contextmanager
    def measure(self, command: str) -> Iterator[None]:
        """Record one completed action including all its frames and retries."""
        start = monotonic()
        yield
        self.command = command
        self.duration = round(monotonic() - start, 3)
        self.sent_at = dt_util.utcnow()
        self._notify("command")

    def save(self) -> dict:
        data = {}
        if self.sent_at is not None:
            data["last_command"] = {
                "action": self.command,
                "duration": self.duration,
                "time": self.sent_at.isoformat(),
            }
        if self.mode_uncertain:
            data["refresh_mode"] = True
        return data

    def restore(self, data: dict) -> None:
        """Recover history without assuming an LED state or issuing commands."""
        self.mode_uncertain = data.get("refresh_mode") is True
        record = data.get("last_command")
        if not isinstance(record, dict) or record.get("action") not in COMMANDS:
            return
        duration = record.get("duration")
        if type(duration) not in (float, int) or duration < 0 or not isfinite(duration):
            return
        try:
            when = datetime.fromisoformat(record["time"])
        except (KeyError, TypeError, ValueError):
            return
        if when.tzinfo and when <= dt_util.utcnow():
            self.command = record["action"]
            self.duration = duration
            self.sent_at = when
