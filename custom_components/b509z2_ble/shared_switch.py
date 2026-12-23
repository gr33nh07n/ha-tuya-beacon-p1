"""Estimate mains availability independently of the bulb's light output."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN, HEARTBEAT_TIMEOUT_SECONDS

# Normal heartbeats advance by one every 15–25 s. Observed B509Z2
# restarts skip thousands. This is a heuristic, not a protocol flag.
_MIN_RESTART_STEP = 1024
_PAIR_WINDOW = 2 * HEARTBEAT_TIMEOUT_SECONDS
PowerEvent = Literal["lost", "restart", "resume"]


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


class MainsMonitor:
    """Combine verified live reception with the other bulb's availability."""

    def __init__(self, hass: HomeAssistant, sibling: str | None) -> None:
        self.hass = hass
        self._sibling = sibling
        self._entity_id: str | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._listeners: set[Callable[[PowerEvent | None], None]] = set()
        self.state: str | None = None
        self._online = False
        self._last: tuple[float, int] | None = None
        self._lost = False
        self._pending: tuple[float, PowerEvent] | None = None

    def subscribe(self, listener: Callable[[PowerEvent | None], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        self._listeners.clear()

    @callback
    def override(self, *, reset: bool = False) -> None:
        """Cancel delayed recovery. A normal command preserves a healthy baseline."""
        self._pending = None
        if reset or self._lost or not self._online:
            self._last = None

    def _availability(self) -> bool | None:
        if not self._sibling:
            return None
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
        state = self.hass.states.get(entity_id) if entity_id else None
        if not state or state.attributes.get("restored") or "entity_id" in state.attributes:
            return None
        if state.state == STATE_UNAVAILABLE:
            return False
        return True if state.state in (STATE_ON, STATE_OFF) else None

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
        if sequence is not None and self._last:
            received, previous = self._last
            step = (sequence - previous) & 0xFFFFFFFF
            if when <= received or not 0 < step < 0x80000000:
                return  # Ignore duplicates and older packets across the 32-bit wrap.
        self._online = True
        self._update(when, sequence)

    def _update(self, now: float, sequence: int | None = None) -> None:
        available = self._availability()
        event: PowerEvent | None = None
        if available is None:
            self.override(reset=True)
            self._lost = False
        elif not self._online:
            if (
                not available
                and not self._lost
                and self._last
                and now - self._last[0] <= _PAIR_WINDOW
            ):
                self._lost = True
                event = "lost"
        elif sequence is not None:
            self._heartbeat(now, sequence, available)

        # Either radio can recover first. A late Zigbee return must not
        # apply an old restart after another cut or a manual command.
        if self._pending:
            when, action = self._pending
            if now - when >= HEARTBEAT_TIMEOUT_SECONDS:
                self._pending = None
            elif available:
                self._pending = None
                event = action

        state = None
        if self._online:
            state = "likely_on"
        elif self._lost and available is False:
            state = "likely_off"
        if state != self.state or event is not None:
            self.state = state
            for listener in tuple(self._listeners):
                listener(event)

    def _heartbeat(self, now: float, sequence: int, available: bool) -> None:
        if self._last:
            when, previous = self._last
            elapsed = now - when
            step = (sequence - previous) & 0xFFFFFFFF
            # After a long outage, allow for missed heartbeats at twice the normal rate.
            if (
                step >= _MIN_RESTART_STEP
                and step > elapsed / 10
                and (elapsed <= _PAIR_WINDOW or self._lost)
            ):
                self._pending = (now, "restart")
            elif self._lost:
                # Both links failed, but the bulb's sequence continued normally.
                self._pending = (now, "resume")
        self._lost = False
        self._last = (now, sequence) if available else None
