"""Shared Bluetooth transmitter health and Repairs for each local adapter."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .protocol import AdapterInfo, probe_adapter

CHECK_INTERVAL = timedelta(minutes=1)
HEALTH_STATES = [
    "ready",
    "adapter_missing",
    "adapter_off",
    "le_disabled",
    "unsupported",
    "adapter_busy",
    "adapter_timeout",
    "permission_denied",
    "send_failed",
    "cleanup_failed",
]
# A read-only check cannot prove that a previously rejected write will work.
_NEEDS_SUCCESSFUL_SEND = {"permission_denied", "send_failed", "cleanup_failed"}


class AdapterMonitor:
    """Serialise radio operations and report one issue per adapter."""

    def __init__(self, hass: HomeAssistant, index: int, automatic: bool = True) -> None:
        self.hass = hass
        self.preferred = self.index = index
        self.automatic = automatic
        self.identity: str | None = None
        self._locks = hass.data.setdefault(f"{DOMAIN}_radio_locks", {})
        self.info: AdapterInfo | None = None
        self.last_check: datetime | None = None
        self.last_success: datetime | None = None
        self.last_failure: datetime | None = None
        self.last_error: str | None = None
        self.status: str | None = None
        self._write_fault: str | None = None
        self._issue: str | None = None
        self._users: set[str] = set()
        self._listeners: set[Callable[[], None]] = set()
        self._cancel: Callable[[], None] | None = None

    @property
    def name(self) -> str:
        return f"hci{self.index}"

    @property
    def lock(self) -> asyncio.Lock:
        return self._locks.setdefault(self.index, asyncio.Lock())

    @asynccontextmanager
    async def radio(self) -> AsyncIterator[None]:
        """A probe may change our index while waiting. Lock the actual radio."""
        while True:
            lock = self.lock
            async with lock:
                if lock is self.lock:
                    yield
                    return

    def restore_binding(self, saved: object) -> None:
        """A manual index change deliberately forgets the previous binding."""
        if not self.automatic or self._users or not isinstance(saved, dict):
            return
        fingerprint = saved.get("identity")
        if (
            saved.get("preferred") == self.preferred
            and isinstance(fingerprint, str)
            and len(fingerprint) == 64
            and all(c in "0123456789abcdef" for c in fingerprint)
        ):
            self.identity = fingerprint

    async def async_attach(self, entry_id: str) -> None:
        """Check once at setup and share the timer between bulbs."""
        self._users.add(entry_id)
        if self._cancel is None:
            self._cancel = async_track_time_interval(self.hass, self.async_check, CHECK_INTERVAL)
            await self.async_check()

    @callback
    def detach(self, entry_id: str) -> None:
        """Release the timer and issue after the final bulb unloads."""
        self._users.discard(entry_id)
        if self._users:
            return
        if self._cancel is not None:
            self._cancel()
            self._cancel = None
        self._update_issue(None)
        self.hass.data[f"{DOMAIN}_adapters"].pop((self.preferred, self.automatic), None)

    @callback
    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Listen for probe results and transmitter events."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    async def async_check(self, _now: datetime | None = None) -> None:
        """Skip a busy radio rather than counting our own advertising slot."""
        if self.lock.locked() or not self._users:
            return
        async with self.lock:
            info = await self.hass.async_add_executor_job(
                probe_adapter, self.preferred, self.automatic, self.identity
            )
            if not self._users:
                return
            previous_status = self.status
            previous = self.info
            if self.automatic and info.selected is not None:
                self.index = info.selected
                self.identity = info.identity
            self.info = info
            self.last_check = dt_util.utcnow()
            self.status = (self._write_fault or "ready") if info.status == "ready" else info.status
            # Allow one check for a USB adapter to appear during startup.
            if self.status == "ready":
                self._update_issue(None)
            elif self._issue or (previous and previous.status != "ready"):
                self._update_issue(self.status)
            if previous != info or previous_status != self.status:
                self._notify()

    @callback
    def record_transmission(self, error: str | None) -> None:
        """Record the real outcome of a local transmission, independent of RX."""
        self.status = error or "ready"
        self._write_fault = error if error in _NEEDS_SUCCESSFUL_SEND else None
        if error:
            self.last_failure = dt_util.utcnow()
            self.last_error = error
        else:
            self.last_success = dt_util.utcnow()
        self._update_issue(error)
        self._notify()

    @callback
    def _update_issue(self, reason: str | None) -> None:
        if reason == self._issue:
            return
        issue_id = f"transmitter_hci{self.preferred}"
        if not self.automatic:
            issue_id += "_fixed"
        if reason:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=reason,
                translation_placeholders={"adapter": self.name},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._issue = reason

    @callback
    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()

    def adapter_attributes(self) -> dict:
        """Return the most recent read-only controller inventory."""
        info = self.info
        if info is None:
            return {}
        return {
            "detected_adapters": (
                [f"hci{i}" for i in info.indexes] if info.indexes is not None else None
            ),
            "preferred_adapter": f"hci{self.preferred}",
            "automatic_detection": self.automatic,
            "powered": info.powered,
            "low_energy": info.low_energy,
            "advertising_slots": info.slots,
            "free_slots": info.free_slots,
            "interval_control": info.interval_control,
        }

    def health_attributes(self) -> dict:
        """Keep historical failures distinguishable from a current fault."""
        return {
            "last_successful_transmission": self.last_success.isoformat()
            if self.last_success
            else None,
            "last_failed_transmission": self.last_failure.isoformat()
            if self.last_failure
            else None,
            "last_error": self.last_error,
        }
