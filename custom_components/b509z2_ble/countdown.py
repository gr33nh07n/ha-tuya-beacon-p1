"""Local countdown display for the bulb's hardware switch-off timer."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from math import ceil

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

MAX_COUNTDOWN = 86400


class Countdown:
    """Run one cancellable display timer. Only a user action writes to the bulb."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.end: datetime | None = None
        self.expired = False
        self.duration = 0
        self.interrupted = False
        self._cancel: Callable[[], None] | None = None
        self._listeners: set[Callable[[bool], None]] = set()

    @property
    def remaining(self) -> int:
        if self.end is None:
            return 0
        return max(0, min(MAX_COUNTDOWN, ceil((self.end - dt_util.utcnow()).total_seconds())))

    def subscribe(self, listener: Callable[[bool], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def stop(self) -> None:
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    @callback
    def restore(self, timestamp: object, duration: object = None) -> None:
        """Resume only the time remaining. Never reissue a timer after restart."""
        if not isinstance(timestamp, str):
            return
        try:
            end = datetime.fromisoformat(timestamp)
        except ValueError:
            return
        if end.tzinfo is None or end > dt_util.utcnow() + timedelta(seconds=MAX_COUNTDOWN):
            return
        self.stop()
        self.expired = False
        self.end = end
        self.duration = (
            duration
            if type(duration) is int and self.remaining <= duration <= MAX_COUNTDOWN
            else self.remaining
        )
        self._tick()

    @callback
    def interrupt(self) -> None:
        """Stop an unverified local countdown after a detected bulb restart."""
        if self.end is None:
            return
        self.stop()
        self.end = None
        self.duration = 0
        self.expired = False
        self.interrupted = True
        self._tick()

    @callback
    def set_seconds(self, seconds: int, *, start: datetime | None = None) -> None:
        self.stop()
        self.interrupted = False
        self.expired = False
        self.duration = seconds
        self.end = (start or dt_util.utcnow()) + timedelta(seconds=seconds) if seconds else None
        self._tick()

    @callback
    def _tick(self, _now: datetime | None = None) -> None:
        self._cancel = None
        left = (self.end - dt_util.utcnow()).total_seconds() if self.end else 0
        if left > 0:
            # Align the final minute to the deadline, including a partial first second.
            delay = min(30, left - 60) if left > 60 else left - (ceil(left) - 1)
            self._cancel = async_call_later(self.hass, delay, self._tick)
        elif self.end is not None:
            self.end = None
            self.expired = True
            self.duration = 0
        for listener in tuple(self._listeners):
            listener(self.expired)
