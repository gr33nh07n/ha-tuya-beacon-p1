"""Shared transmitter selection, radio locks, diagnostics and Repairs."""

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
from .esphome import check_node
from .protocol import AdapterInfo, probe_adapter
from .settings import TRANSPORTS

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
    "esphome_offline",
    "esphome_insecure",
    "esphome_incompatible",
    "esphome_unavailable",
    "esphome_rejected",
    "esphome_uncertain",
    "backup_active",
]
# A read-only check cannot prove that a previously rejected write will work.
_NEEDS_SUCCESSFUL_SEND = {"permission_denied", "send_failed", "cleanup_failed"}


class AdapterMonitor:
    """Serialise radio operations and report one issue per adapter."""

    def __init__(
        self,
        hass: HomeAssistant,
        index: int,
        automatic: bool = True,
        transport: str = "bluez",
        node: str | None = None,
    ) -> None:
        self.hass = hass
        self.preferred = self.index = index
        self.automatic = automatic
        self.transport = transport
        self.node = node
        self.routes = TRANSPORTS[transport]
        self.local_status: str | None = None
        self.remote_status: str | None = None
        self.last_transmitter: str | None = None
        self._remote_fault: str | None = None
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
    def selection(self) -> tuple:
        key = (self.preferred, self.automatic)
        return key if self.transport == "bluez" else (*key, self.transport, self.node)

    def burst_routes(self) -> tuple[str, ...]:
        """Try the live ESPHome connection first if BlueZ failed its last probe."""
        if self.transport == "bluez_first" and self.info and self.info.status != "ready":
            return TRANSPORTS["esphome_first"]
        return self.routes

    @property
    def primary_status(self) -> str | None:
        return self.remote_status if self.routes[0] == "esphome" else self.local_status

    @property
    def name(self) -> str:
        route = self.routes[-1] if self.status == "backup_active" else self.routes[0]
        return "ESPHome" if route == "esphome" else f"hci{self.index}"

    def _update_status(self) -> None:
        self.status = self.primary_status
        if (
            len(self.routes) > 1
            and self.status not in ("ready", "esphome_uncertain", "esphome_rejected")
            and "ready" in (self.local_status, self.remote_status)
        ):
            self.status = "backup_active"

    @property
    def lock(self) -> asyncio.Lock:
        return self._locks.setdefault(self.index, asyncio.Lock())

    @asynccontextmanager
    async def radio(self, route: str = "bluez") -> AsyncIterator[None]:
        """A probe may change our index while waiting. Lock the actual radio."""
        if route == "esphome":
            async with self._locks.setdefault(self.node, asyncio.Lock()):
                yield
            return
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
        self.hass.data[f"{DOMAIN}_adapters"].pop(self.selection, None)

    @callback
    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Listen for probe results and transmitter events."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    async def async_check(self, _now: datetime | None = None) -> None:
        """Skip a busy radio rather than counting our own advertising slot."""
        if not self._users:
            return
        previous = self.info, self.status, self.remote_status
        if "bluez" in self.routes:
            if self.lock.locked():
                return
            async with self.lock:
                info = await self.hass.async_add_executor_job(
                    probe_adapter, self.preferred, self.automatic, self.identity
                )
                if not self._users:
                    return
                if self.automatic and info.selected is not None:
                    self.index = info.selected
                    self.identity = info.identity
                self.info = info
                self.local_status = (
                    (self._write_fault or "ready") if info.status == "ready" else info.status
                )
        if "esphome" in self.routes:
            status = check_node(self.hass, self.node)
            self.remote_status = (self._remote_fault or "ready") if status == "ready" else status
        self.last_check = dt_util.utcnow()
        self._update_status()
        # Allow a check for the controller or ESPHome connection to appear.
        if self.status == "ready":
            self._update_issue(None)
        elif self._issue or previous[1] not in (None, "ready"):
            self._update_issue(self.status)
        if previous != (self.info, self.status, self.remote_status):
            self._notify()

    @callback
    def record_transmission(self, error: str | None, route: str = "bluez") -> None:
        """Record the actual radio outcome, independent of passive reception."""
        if route == "esphome":
            self.remote_status = error or "ready"
            self._remote_fault = (
                error if error in ("esphome_uncertain", "esphome_rejected") else None
            )
        else:
            self.local_status = error or "ready"
            self._write_fault = error if error in _NEEDS_SUCCESSFUL_SEND else None
        self._update_status()
        if error:
            self.last_failure = dt_util.utcnow()
            self.last_error = error
        else:
            self.last_success = dt_util.utcnow()
            self.last_transmitter = "ESPHome" if route == "esphome" else f"hci{self.index}"
        self._update_issue(None if self.status == "ready" else self.status)
        self._notify()

    @callback
    def _update_issue(self, reason: str | None) -> None:
        if reason == self._issue:
            return
        issue_id = f"transmitter_hci{self.preferred}"
        if not self.automatic:
            issue_id += "_fixed"
        if self.transport != "bluez":
            issue_id += f"_{self.transport}_{self.node}"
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
        routes = {"transport": self.transport}
        if "esphome" in self.routes:
            routes["esphome_status"] = self.remote_status
        info = self.info
        if info is None:
            return routes
        return {
            **routes,
            "bluez_status": self.local_status,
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
            "last_transmitter": self.last_transmitter,
            "last_successful_transmission": self.last_success.isoformat()
            if self.last_success
            else None,
            "last_failed_transmission": self.last_failure.isoformat()
            if self.last_failure
            else None,
            "last_error": self.last_error,
        }
