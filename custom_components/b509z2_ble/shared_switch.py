"""Estimate mains availability independently of the bulb's light output."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import DOMAIN, HEARTBEAT_TIMEOUT_SECONDS

# Normal heartbeats advance by one every 15–25 s. Observed restarts skip thousands.
_MIN_RESTART_STEP = 1024
_PAIR_WINDOW = 2 * HEARTBEAT_TIMEOUT_SECONDS
_RETURN_WINDOW = 300
_MAX_SAVED_OUTAGE = 86400
SIBLING_STATES = ["not_configured", "missing", "waiting", "available", "unavailable"]
PowerEvent = Literal["lost", "cycle", "restart", "resume"]


@callback
def sibling_entry(hass: HomeAssistant, selection: str) -> er.RegistryEntry | None:
    """Resolve the form selection or its stored registry ID to one independent light."""
    registry = er.async_get(hass)
    entity_id = er.async_resolve_entity_id(registry, selection)
    entry = registry.async_get(entity_id) if entity_id else None
    if (
        entry is None
        or entry.domain != "light"
        or entry.disabled_by is not None
        or entry.platform in (DOMAIN, "group", "template")
    ):
        return None
    return entry


def _past(value: object, now: datetime) -> datetime | None:
    if isinstance(value, str):
        try:
            when = datetime.fromisoformat(value)
        except ValueError:
            return None
        if when.tzinfo and when <= now:
            return when
    return None


class MainsMonitor:
    """Combine verified live reception with the other bulb's availability."""

    def __init__(self, hass: HomeAssistant, sibling: str | None) -> None:
        self.hass = hass
        self._sibling = sibling
        self._entity_id: str | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._listeners: set[Callable[[PowerEvent | None], None]] = set()
        self.state: str | None = None
        self.sibling_status = "waiting" if sibling else "not_configured"
        self._online = False
        self._last: tuple[float, int] | None = None
        self._fresh: tuple[float, int] | None = None
        self._lost = False
        self._pending: tuple[float, PowerEvent] | None = None
        self._startup = False
        self.last_interruption: datetime | None = None
        self.last_return: datetime | None = None
        self.last_gap: int | None = None
        self._cycles = 0

    @property
    def cycles_today(self) -> int | None:
        """Count only detected restarts, using the Home Assistant local day."""
        if not self._sibling:
            return None
        if self.last_return and dt_util.as_local(self.last_return).date() == dt_util.now().date():
            return self._cycles
        return 0

    @property
    def last_duration(self) -> int | None:
        """Remove one normal heartbeat interval from the observed gap."""
        if self.last_gap is None or self.last_gap <= 20:
            return None
        return self.last_gap - 20

    def subscribe(self, listener: Callable[[PowerEvent | None], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def _notify(self, event: PowerEvent | None) -> None:
        for listener in tuple(self._listeners):
            listener(event)

    @callback
    def start(self) -> None:
        """Track the sibling even before the first packet arrives."""
        self._update(time.monotonic())

    @callback
    def stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        self._listeners.clear()

    @callback
    def override(self, source: str) -> None:
        """Cancel delayed recovery. A deadline is not evidence about the radio."""
        self._pending = None
        if source == "timer":
            return
        self._startup = False
        if source == "bulb" or self._lost or not self._online:
            self._last = None

    def _sibling_status(self) -> str:
        if not self._sibling:
            return "not_configured"
        entry = sibling_entry(self.hass, self._sibling)
        entity_id = entry.entity_id if entry else None
        if self._entity_id != entity_id:
            if self._unsubscribe:
                self._unsubscribe()
                self._unsubscribe = None
            self._entity_id = entity_id
            if entity_id:
                self._unsubscribe = async_track_state_change_event(
                    self.hass, entity_id, self._sibling_changed
                )
        if not entity_id:
            return "missing"
        state = self.hass.states.get(entity_id)
        if not state or state.attributes.get("restored") or "entity_id" in state.attributes:
            return "waiting"
        if state.state == STATE_UNAVAILABLE:
            return "unavailable"
        return "available" if state.state in (STATE_ON, STATE_OFF) else "waiting"

    @callback
    def _sibling_changed(self, _event: Event) -> None:
        self._update(time.monotonic())

    @callback
    def expire(self) -> None:
        """Share the receiver's timeout. Silence on its own is inconclusive."""
        self._online = False
        self._pending = None
        self._update(time.monotonic())

    @callback
    def received(self, when: float, sequence: int | None) -> None:
        """Only periodic heartbeats carry a sequence suitable for restart detection."""
        if sequence is not None:
            # Only distinct, advancing packets sustain a delayed recovery.
            baseline = self._fresh if self._pending else self._last
            if baseline:
                received, previous = baseline
                step = (sequence - previous) & 0xFFFFFFFF
                if when <= received or not 0 < step < 0x80000000:
                    return
                if self._pending and when - received >= HEARTBEAT_TIMEOUT_SECONDS:
                    self._pending = None
            self._fresh = (when, sequence)
        self._online = True
        self._update(when, sequence)

    def _update(self, now: float, sequence: int | None = None) -> None:
        status = self._sibling_status()
        available = status == "available"
        event: PowerEvent | None = None
        if status not in ("available", "unavailable") and not (
            (self._startup or self._pending) and status == "waiting"
        ):
            self._pending = self._last = None
            self._startup = False
            self._lost = False
        elif not self._online:
            if (
                status == "unavailable"
                and not self._startup
                and not self._lost
                and self._last
                and 0 <= now - self._last[0] <= _PAIR_WINDOW
            ):
                self._lost = True
                event = "lost"
        elif sequence is not None:
            self._heartbeat(now, sequence, available)

        # A slow sibling may take several minutes. Require continuous reception,
        # a fixed deadline and a fresh heartbeat after any integration restart.
        if self._pending:
            when, action = self._pending
            if now - when >= _RETURN_WINDOW or (
                self._fresh and now - self._fresh[0] >= HEARTBEAT_TIMEOUT_SECONDS
            ):
                self._pending = None
            elif available and self._online and not self._startup:
                self._pending = None
                event = action

        state = None
        if self._online:
            state = "likely_on"
        elif self._lost and status == "unavailable" and not self._startup:
            state = "likely_off"
        changed = status != self.sibling_status or state != self.state
        self.sibling_status = status
        self.state = state
        if changed or event is not None:
            self._notify(event)

    def _heartbeat(self, now: float, sequence: int, available: bool) -> None:
        self._startup = False
        if self._last:
            when, previous = self._last
            elapsed = now - when
            step = (sequence - previous) & 0xFFFFFFFF
            if (
                step >= _MIN_RESTART_STEP
                and step > elapsed / 10
                and (elapsed <= _PAIR_WINDOW or self._lost)
            ):
                self._cycles = (self.cycles_today or 0) + 1
                self.last_return = dt_util.utcnow()
                self.last_gap = round(elapsed)
                self.last_interruption = self.last_return - timedelta(seconds=max(0, elapsed - 10))
                self._pending = (now, "restart")
                # Invalidate the old mode and timer now, even if Zigbee is still down.
                self._notify("cycle")
            elif self._lost:
                self._pending = (now, "resume")
        self._lost = False
        self._last = (now, sequence) if available else None

    def save(self, before_loss: bool | str | None) -> dict:
        """Store bounded evidence locally. A monotonic clock cannot survive reboot."""
        if not self._sibling:
            return {}
        now = dt_util.utcnow()
        tick = time.monotonic()

        def stamp(when: float) -> str:
            return (now - timedelta(seconds=max(0, tick - when))).isoformat()

        data = {"sibling": self._sibling}
        if self.last_interruption and self.last_return:
            data.update(
                interrupted=self.last_interruption.isoformat(),
                returned=self.last_return.isoformat(),
                gap=self.last_gap,
                count=self._cycles,
            )
        if self._last:
            data.update(seen=stamp(self._last[0]), sequence=self._last[1], lost=self._lost)
        if self._pending:
            data.update(pending=self._pending[1], pending_since=stamp(self._pending[0]))
        if before_loss is not None and (self._lost or self._pending):
            data["before_loss"] = before_loss
        return {"mains": data}

    def restore(self, data: object) -> bool | str | None:
        """History is durable. Require fresh evidence before applying any inference."""
        if not self._sibling or not isinstance(data, dict) or data.get("sibling") != self._sibling:
            return None
        now = dt_util.utcnow()
        tick = time.monotonic()
        interrupted = _past(data.get("interrupted"), now)
        returned = _past(data.get("returned"), now)
        gap = data.get("gap")
        count = data.get("count")
        if (
            interrupted
            and returned
            and interrupted <= returned
            and type(gap) is int
            and gap >= 0
            and type(count) is int
            and count > 0
        ):
            self.last_interruption = interrupted
            self.last_return = returned
            self.last_gap = gap
            self._cycles = count

        seen = _past(data.get("seen"), now)
        sequence = data.get("sequence")
        lost = data.get("lost") is True
        if seen and type(sequence) is int and 0 <= sequence <= 0xFFFFFFFF:
            age = (now - seen).total_seconds()
            if age < (_MAX_SAVED_OUTAGE if lost else _PAIR_WINDOW):
                self._last = (tick - age, sequence)
                self._lost = lost
                self._startup = True
        pending = data.get("pending")
        since = _past(data.get("pending_since"), now)
        if since and pending in ("restart", "resume") and not self._last:
            age = (now - since).total_seconds()
            if age < _RETURN_WINDOW:
                self._pending = (tick - age, pending)
                self._startup = True
        before = data.get("before_loss")
        if (self._pending or self._lost) and (isinstance(before, bool) or before == "unknown"):
            return before
        return None
