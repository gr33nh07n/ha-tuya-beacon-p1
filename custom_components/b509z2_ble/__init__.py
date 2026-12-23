"""Tuya Beacon P1 (B509Z2) BLE integration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .activity import Activity
from .adapter import AdapterMonitor
from .const import (
    BOOTSTRAP_SECONDS,
    CONF_COUNTER,
    CONF_KEY,
    CONF_MAC,
    CONF_PREFIX,
    DOMAIN,
    HEARTBEAT_TIMEOUT_SECONDS,
    PING_WAIT_SECONDS,
    REPLY_WAIT_SECONDS,
    STORAGE_VERSION,
)
from .countdown import MAX_COUNTDOWN, Countdown
from .esphome import ESPHomeError
from .esphome import async_transmit as async_transmit_esphome
from .protocol import (
    MGMT_OP_ADD_EXT_ADV_PARAMS,
    MGMT_OP_READ_ADV_FEATURES,
    MGMT_OP_READ_INFO,
    TUYA_BEACON_P1_CMD_REPLY_GROUP,
    TUYA_BEACON_P1_COMPANY_ID,
    ManagementError,
    adv_name_from_mac,
    build_advertising_data,
    crc8,
    error_reason,
    format_mac,
    normalize_mac,
    parse_beacon_packet,
    parse_tx_uuid_frame,
    prefix_from_mac,
    transmit,
)
from .settings import Settings
from .shared_switch import MainsMonitor, PowerEvent

try:
    from homeassistant.components import bluetooth
    from homeassistant.components.bluetooth import (
        BluetoothCallbackMatcher,
        BluetoothChange,
        BluetoothScanningMode,
        BluetoothServiceInfoBleak,
    )
except ImportError:  # pragma: no cover - optional fallback if bluetooth component unavailable
    bluetooth = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from .light import B509Z2Light


class EffectInterrupted(Exception):
    """A newer action superseded the unfinished transition or restore."""


PLATFORMS = ["binary_sensor", "button", "light", "number", "sensor", "switch"]
_BEFORE_DATA = (MGMT_OP_READ_INFO, MGMT_OP_READ_ADV_FEATURES, MGMT_OP_ADD_EXT_ADV_PARAMS)
_DUPLICATE_REPLY_WINDOW_SECONDS = 3.0
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReceiverReading:
    """One verified observation in a local or remote scanner's cache."""

    source: str
    name: str
    received: float
    rssi: int
    remote: bool = True


@dataclass
class B509Z2Device:
    """Serialized sender with persistent 24-bit counter and P1 SN auto-resync."""

    hass: HomeAssistant
    entry: ConfigEntry
    store: Store[dict]
    counter: int

    def __post_init__(self) -> None:
        self.settings = Settings.from_entry(self.entry)
        self.mains = MainsMonitor(self.hass, self.settings.sibling)
        self.activity = Activity(self.mains)
        self.mains.subscribe(self._mains_changed)
        self._checkpoint = 0.0
        self.timer = Countdown(self.hass)
        self.timer.subscribe(self._timer_expired)
        self._control_sequence = 0
        self._lock = asyncio.Lock()
        self._light: B509Z2Light | None = None
        self._effect: asyncio.Event | None = None
        self._running_effect: asyncio.Event | None = None
        adapters = self.hass.data.setdefault(f"{DOMAIN}_adapters", {})
        monitor = AdapterMonitor(
            self.hass,
            self.settings.adapter,
            self.settings.auto_adapter,
            self.settings.transport,
            self.settings.esphome_entry,
        )
        self.adapter = adapters.setdefault(monitor.selection, monitor)
        self._key = self.entry.data[CONF_KEY]
        self._mac_bytes: bytes | None = None
        self._adv_name: str | None = None
        self._address: str | None = None

        configured_mac = self.entry.data.get(CONF_MAC)
        if configured_mac:
            self._mac_bytes = normalize_mac(configured_mac)
            self._address = format_mac(self._mac_bytes)
            self._prefix = prefix_from_mac(self._mac_bytes)
            self._mac_crc = crc8(self._mac_bytes)
            self._adv_name = adv_name_from_mac(self._mac_bytes)
        else:
            configured_prefix = self.entry.data[CONF_PREFIX]
            prefix_bytes = bytes.fromhex(configured_prefix)
            # Legacy v0.2 entries stored the low 16 bits of the 24-bit counter
            # inside an eight-digit "prefix".
            if len(prefix_bytes) == 4:
                self._prefix = prefix_bytes[:2].hex()
                self.counter = (prefix_bytes[2] << 16) | (prefix_bytes[3] << 8) | self.counter
            else:
                self._prefix = configured_prefix
            self._mac_crc = int(self._prefix[2:], 16)

        self._reply_seq = 0
        self._last_reply_key: tuple[int, int] | None = None
        self._last_reply_time = 0.0
        self._last_dp_key: tuple[int, int, bytes] | None = None
        self._last_dp_time = 0.0
        self._last_other_key: tuple[int, int] | None = None
        self._last_other_time = 0.0
        self._last_app_tx_key: tuple[int, int, int, bytes] | None = None
        self._last_app_tx_time = 0.0
        self._last_heartbeat: float | None = None
        self.last_seen: datetime | None = None
        self._rssi: int | None = None
        self.receiver: str | None = None
        self._cancel_expiry: Callable[[], None] | None = None
        self._dp_listeners: list[Callable[[int, int, bytes], None]] = []
        self._heartbeat_listeners: list[Callable[[], None]] = []
        self._reply_event = asyncio.Event()
        self._unsub_ble: Callable[[], None] | None = None
        self._unsub_app_ble: Callable[[], None] | None = None
        self._unloaded = False
        self._started = time.monotonic()

    @property
    def device_info(self) -> DeviceInfo:
        """Return shared Home Assistant device metadata."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=self.entry.title,
            manufacturer="Tuya",
            model="Tuya Beacon P1 (B509Z2)",
        )

    @property
    def is_online(self) -> bool:
        """Return True if a verified 0xD007 packet arrived recently."""
        if self._last_heartbeat is None:
            return False
        return (time.monotonic() - self._last_heartbeat) < HEARTBEAT_TIMEOUT_SECONDS

    @property
    def listening(self) -> bool:
        """Whether the passive receiver callback was registered."""
        return self._unsub_ble is not None

    @property
    def rssi(self) -> int | None:
        """Return the signal strength only while the observation is fresh."""
        return self._rssi if self.is_online else None

    def receiver_readings(self) -> Iterator[ReceiverReading]:
        """Read each proxy separately. Never feed cached replies into command handling."""
        if not self.listening or self._mac_bytes is None or self._address is None:
            return
        lookup = getattr(bluetooth, "async_scanner_devices_by_address", None)
        remote = getattr(bluetooth, "BaseHaRemoteScanner", None)
        if lookup is None or remote is None:
            return
        for detected in lookup(self.hass, self._address, connectable=False):
            scanner = detected.scanner
            adv = detected.advertisement
            payload = adv.manufacturer_data.get(TUYA_BEACON_P1_COMPANY_ID)
            if not payload or adv.rssi is None or not -127 <= adv.rssi <= 20:
                continue
            timestamps = getattr(scanner, "discovered_device_timestamps", None) or {}
            received = timestamps.get(self._address)
            if (
                received is None
                or parse_beacon_packet(
                    payload, self._key, self._mac_crc, expected_mac=self._mac_bytes
                )
                is None
            ):
                continue
            name = scanner.adapter
            if not name or name.casefold() == scanner.source.casefold():
                name = "Bluetooth"
            yield ReceiverReading(
                scanner.source, name, received, adv.rssi, isinstance(scanner, remote)
            )

    @callback
    def _expire_heartbeat(self, _now: datetime) -> None:
        self._cancel_expiry = None
        self.mains.expire()
        self._notify_heartbeat()

    @callback
    def _notify_heartbeat(self) -> None:
        for listener in tuple(self._heartbeat_listeners):
            listener()

    def add_dp_listener(self, listener: Callable[[int, int, bytes], None]) -> Callable[[], None]:
        """Register a listener for decoded DP upload packets from the bulb."""
        self._dp_listeners.append(listener)

        def _remove() -> None:
            if listener in self._dp_listeners:
                self._dp_listeners.remove(listener)

        return _remove

    def add_heartbeat_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a listener invoked on verified 0xD007 heartbeats/replies."""
        self._heartbeat_listeners.append(listener)

        def _remove() -> None:
            if listener in self._heartbeat_listeners:
                self._heartbeat_listeners.remove(listener)

        return _remove

    def _register_app_tx_listener(self) -> None:
        """Register optional passive listener for Tuya app TX debug decoding."""
        if bluetooth is None or self._adv_name is None or self._unsub_app_ble is not None:
            return
        try:
            self._unsub_app_ble = bluetooth.async_register_callback(
                self.hass,
                self._handle_app_tx_event,
                BluetoothCallbackMatcher(local_name=self._adv_name),
                BluetoothScanningMode.PASSIVE,
            )
        except Exception as error:  # pragma: no cover - defensive guard for HA runtime
            _LOGGER.debug("Could not register app TX debug listener: %s", error)

    def start_listening(self) -> None:
        """Register passive BLE scan callbacks for Tuya P1 0xD007 replies."""
        issue_id = f"receiver_{self.entry.entry_id}"
        if bluetooth is not None:
            try:
                self._unsub_ble = bluetooth.async_register_callback(
                    self.hass,
                    self._handle_bluetooth_event,
                    BluetoothCallbackMatcher(manufacturer_id=TUYA_BEACON_P1_COMPANY_ID),
                    BluetoothScanningMode.PASSIVE,
                )
            except Exception as error:
                _LOGGER.warning("Could not register the Bluetooth receiver: %s", error)
            else:
                self._register_app_tx_listener()
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="receiver_unavailable",
            translation_placeholders={"name": self.entry.title},
        )

    def stop_listening(self) -> None:
        """Unregister passive BLE scan callbacks."""
        self._unloaded = True
        self.cancel_effect()
        self.timer.stop()
        self.mains.stop()
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
        ir.async_delete_issue(self.hass, DOMAIN, f"receiver_{self.entry.entry_id}")
        if self._unsub_ble is not None:
            self._unsub_ble()
            self._unsub_ble = None
        if self._unsub_app_ble is not None:
            self._unsub_app_ble()
            self._unsub_app_ble = None

    @callback
    def _handle_app_tx_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        _change: BluetoothChange,
    ) -> None:
        """Log decrypted Tuya app TX frames when debug logging is enabled."""
        if self._unloaded or not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        for uuid_str in service_info.service_uuids:
            decoded = parse_tx_uuid_frame(uuid_str, self._key, self._mac_crc)
            if decoded is None:
                continue
            cmd = int(decoded["cmd"])
            counter = int(decoded["counter"])
            flag = int(decoded["flag"])
            body = bytes(decoded["body"])
            tx_key = (cmd, counter, flag, body)
            now = time.monotonic()
            if (
                tx_key == self._last_app_tx_key
                and (now - self._last_app_tx_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
            ):
                continue
            self._last_app_tx_key = tx_key
            self._last_app_tx_time = now
            _LOGGER.debug(
                "Tuya P1 APP TX decoded (cmd=0x%02x counter=0x%06x flag=0x%02x body=%s)",
                cmd,
                counter,
                flag,
                body.hex(),
            )

    @callback
    def _handle_bluetooth_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        _change: BluetoothChange,
    ) -> None:
        """Handle incoming 0xD007 advertisements from the bulb."""
        if self._unloaded:
            return
        payload = service_info.manufacturer_data.get(TUYA_BEACON_P1_COMPANY_ID)
        if not payload:
            return
        parsed = parse_beacon_packet(
            payload, self._key, self._mac_crc, expected_mac=self._mac_bytes
        )
        if parsed is None:
            return

        # Home Assistant may replay cached advertisements when registering.
        # service_info.time is the monotonic reception time, including for proxies.
        now = time.monotonic()
        received = min(now, service_info.time)
        age = now - received
        if self._last_heartbeat is not None and received < self._last_heartbeat:
            return
        seen_at = dt_util.utcnow() - timedelta(seconds=age)
        if received < self._started and self.last_seen and seen_at <= self.last_seen:
            return
        self._address = service_info.address
        self._last_heartbeat = received
        self.last_seen = seen_at
        rssi = service_info.rssi
        self._rssi = rssi if rssi is not None and -127 <= rssi <= 20 else None
        # Display the name of the scanner that supplied this reading. The
        # raw source is a Bluetooth address and is deliberately not exposed.
        self.receiver = None
        lookup = getattr(bluetooth, "async_scanner_by_source", None)
        if lookup and (scanner := lookup(self.hass, service_info.source)):
            name = scanner.adapter
            if name and name.casefold() != service_info.source.casefold():
                self.receiver = name
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
        self._notify_heartbeat()
        if age >= HEARTBEAT_TIMEOUT_SECONDS:
            return
        self._cancel_expiry = async_call_later(
            self.hass, HEARTBEAT_TIMEOUT_SECONDS - age + 0.01, self._expire_heartbeat
        )
        if received < self._started:
            # A cached reply predates this session. Never apply its counter.
            return

        # Legacy upgrade path: automatically learn the bulb MAC from the first
        # authenticated 0xD007 packet so no hardcoded device name is needed.
        if self._mac_bytes is None:
            mac_bytes = bytes(parsed["mac"])
            self._mac_bytes = mac_bytes
            self._adv_name = adv_name_from_mac(mac_bytes)
            self._prefix = prefix_from_mac(mac_bytes)
            self._register_app_tx_listener()
            _LOGGER.info(
                "Learned bulb MAC from authenticated 0x%04x packet; persisting configuration",
                TUYA_BEACON_P1_COMPANY_ID,
            )
            self.hass.async_create_task(self._async_persist_counter(update_entry=True))

        kind = parsed["kind"]
        # Ignore delayed scanner batches when estimating a physical switch event.
        if age < 5:
            heartbeat = (
                kind == "other"
                and parsed["cmd"] == TUYA_BEACON_P1_CMD_REPLY_GROUP
                and bytes(parsed["payload"]).startswith(b"\x02")
            )
            self.mains.received(received, int(parsed["recv_sn"]) if heartbeat else None)
            # Limit steady-state writes. Transitions and clean unloads also save evidence.
            if heartbeat and self.settings.sibling and now - self._checkpoint >= 60:
                self._checkpoint = now
                self.store.async_delay_save(self._storage_data, 5)

        if kind == "dp_upload":
            recv_sn = int(parsed["recv_sn"])
            dp_id = int(parsed["dp_id"])
            dp_type = int(parsed["dp_type"])
            dp_data = bytes(parsed["dp_data"])
            dp_key = (recv_sn, dp_id, dp_data)
            if (
                dp_key == self._last_dp_key
                and (now - self._last_dp_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
            ):
                return
            self._last_dp_key = dp_key
            self._last_dp_time = now
            _LOGGER.info(
                "Tuya P1 DP upload received (cmd=%s recv_sn=0x%08x dp_id=%s type=%s data=%s)",
                parsed["cmd"],
                recv_sn,
                dp_id,
                dp_type,
                dp_data.hex(),
            )
            if dp_id == 7 and dp_type == 2 and len(dp_data) == 4:
                seconds = int.from_bytes(dp_data, "big")
                if seconds <= MAX_COUNTDOWN:
                    self.timer.set_seconds(seconds, start=seen_at)
                    self.store.async_delay_save(self._storage_data, 1)
            for listener in list(self._dp_listeners):
                listener(dp_id, dp_type, dp_data)
            return

        if kind == "other":
            recv_sn = int(parsed["recv_sn"])
            cmd = int(parsed["cmd"])
            other_key = (cmd, recv_sn)
            if (
                other_key == self._last_other_key
                and (now - self._last_other_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
            ):
                return
            self._last_other_key = other_key
            self._last_other_time = now
            _LOGGER.debug(
                "Tuya P1 decrypted 0x%04x packet (cmd=%s recv_sn=0x%08x payload=%s)",
                TUYA_BEACON_P1_COMPANY_ID,
                cmd,
                recv_sn,
                bytes(parsed["payload"]).hex(),
            )
            return

        recv_sn = int(parsed["recv_sn"])
        bulb_sn = int(parsed["bulb_sn"])
        reply_key = (recv_sn, bulb_sn)
        if (
            reply_key == self._last_reply_key
            and (now - self._last_reply_time) < _DUPLICATE_REPLY_WINDOW_SECONDS
        ):
            return
        self._last_reply_key = reply_key
        self._last_reply_time = now
        next_counter = (bulb_sn + 1) & 0xFFFFFF
        self.counter = next_counter
        self._reply_seq += 1
        self._reply_event.set()
        _LOGGER.info(
            "Tuya P1 SnReplyResp received (recv_sn=0x%08x, bulb_sn=0x%06x); "
            "resyncing next_counter to 0x%06x",
            recv_sn,
            bulb_sn,
            next_counter,
        )
        if not self._lock.locked():
            self.hass.async_create_task(self._async_persist_counter(update_entry=True))

    @callback
    def _mains_changed(self, event: PowerEvent | None) -> None:
        if event in ("cycle", "lost"):
            self.cancel_effect()
        if event == "cycle":
            self.timer.interrupt()
            self.activity.mode_uncertain = True
        self.activity.mains_changed(event, self.settings.power_return)
        if self.settings.sibling:
            self.store.async_delay_save(self._storage_data, 1)

    @callback
    def _timer_expired(self, expired: bool) -> None:
        if expired:
            self.cancel_effect()
            self.activity.set_power(False, "timer")
            self.store.async_delay_save(self._storage_data, 1)

    @callback
    def save_settings(self) -> None:
        """Save local preferences even when the action needed no radio traffic."""
        self.store.async_delay_save(self._storage_data, 1)

    @callback
    def _storage_data(self) -> dict:
        data = {
            "next_counter": self.counter,
            **self.activity.save(),
            **self.mains.save(self.activity.before_loss),
        }
        if self.adapter.automatic and self.adapter.identity:
            data["adapter_binding"] = {
                "preferred": self.adapter.preferred,
                "identity": self.adapter.identity,
            }
        if self.timer.interrupted:
            data["timer_interrupted"] = True
        if self.timer.end is not None:
            data["timer_end"] = self.timer.end.isoformat()
            data["timer_seconds"] = self.timer.duration
        return data

    async def _async_persist_counter(self, *, update_entry: bool = False) -> None:
        """Persist the current next_counter to storage (and optionally entry.data)."""
        if self._unloaded:
            return
        await self.store.async_save(self._storage_data())
        if update_entry:
            data = {**self.entry.data, CONF_PREFIX: self._prefix, CONF_COUNTER: self.counter}
            if self._mac_bytes is not None:
                data[CONF_MAC] = format_mac(self._mac_bytes)
            self.hass.config_entries.async_update_entry(self.entry, data=data)

    async def _async_transmit_frame(
        self,
        prefix: str,
        counter: int,
        command: str,
        value: int | tuple[int, int, int] | None,
        seconds: float,
        route: str,
    ) -> None:
        """Use the same encrypted payload for both radios."""
        if self._adv_name is None:
            raise HomeAssistantError(
                "Waiting for the first 0xD007 heartbeat from the bulb to detect its MAC address (~20s)"
            )
        advertising_data = build_advertising_data(
            self._key, prefix, counter, command, value, adv_name=self._adv_name
        )
        _LOGGER.debug("Sending %s through %s for %.2f seconds", command, route, seconds)
        if route == "esphome":
            job = asyncio.create_task(
                async_transmit_esphome(
                    self.hass, self.adapter.node, advertising_data, round(seconds * 1000)
                )
            )
        else:
            job = self.hass.async_add_executor_job(
                transmit, self.adapter.index, advertising_data, seconds, self.adapter.identity
            )
        try:
            try:
                released = await asyncio.shield(job)
            except asyncio.CancelledError as cancelled:
                # Wait for cleanup. A concurrent rejection must never turn a
                # cancelled action into a new attempt on the other radio.
                try:
                    released = await job
                except ESPHomeError as error:
                    self.adapter.record_transmission(error.reason, route)
                except (OSError, RuntimeError) as error:
                    self.adapter.record_transmission(error_reason(error))
                else:
                    self.adapter.record_transmission(None if released else "cleanup_failed", route)
                raise cancelled from None
        except ESPHomeError as error:
            self.adapter.record_transmission(error.reason, route)
            raise
        except (OSError, RuntimeError) as error:
            self.adapter.record_transmission(error_reason(error))
            raise
        self.adapter.record_transmission(None if released else "cleanup_failed", route)
        _LOGGER.debug("Tuya P1 %s advertising completed", command)

    async def _async_wait_for_reply(self, before_seq: int, wait_seconds: float) -> bool:
        """Wait for a new SnReplyResp arriving after before_seq."""
        if self._reply_seq != before_seq:
            return True
        try:
            await asyncio.wait_for(self._reply_event.wait(), timeout=wait_seconds)
        except TimeoutError:
            return self._reply_seq != before_seq
        return self._reply_seq != before_seq

    @property
    def light(self) -> B509Z2Light:
        """Presets and night mode use the same command path as the light entity."""
        if self._light is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="light_disabled")
        return self._light

    @callback
    def register_light(self, light: B509Z2Light) -> Callable[[], None]:
        self._light = light

        @callback
        def remove() -> None:
            self.cancel_effect()
            self._light = None

        return remove

    @callback
    def cancel_effect(self) -> None:
        """Wake a fade or invalidate an outstanding automatic restore."""
        if self._effect is not None:
            self._effect.set()
            self._effect = None

    def new_effect(self) -> asyncio.Event:
        self.cancel_effect()
        self._effect = asyncio.Event()
        return self._effect

    def _check_effect(self) -> None:
        if self._running_effect is not None and self._running_effect.is_set():
            raise EffectInterrupted

    @property
    def control_sequence(self) -> int:
        """A power, timer or recovery command separates adjacent slider changes."""
        return self._control_sequence

    @asynccontextmanager
    async def operation(
        self, *, adjusting: bool = False, effect: asyncio.Event | None = None
    ) -> AsyncIterator[None]:
        """Keep a complete user action together, including its state update."""
        if effect is None:
            self.cancel_effect()
        if not adjusting:
            self._control_sequence += 1
        async with self._lock:
            if self._unloaded:
                raise HomeAssistantError("This bulb has been unloaded")
            before = self._reply_seq
            start = self.counter
            self._running_effect = effect
            try:
                yield
            except EffectInterrupted:
                # Keep the last completed step. Never count a partial action as a success.
                pass
            except (OSError, RuntimeError, ValueError) as error:
                reason = error_reason(error)
                values = {"adapter": f"hci{self.adapter.index}"}
                if reason == "send_failed":
                    values["detail"] = str(error)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key=reason,
                    translation_placeholders=values,
                ) from error
            finally:
                self._running_effect = None
                if self._effect is effect:
                    self._effect = None
                if self.counter != start or self._reply_seq != before:
                    await self._async_persist_counter(update_entry=self._reply_seq != before)

    def _require_power(self) -> None:
        if self.mains.state == "likely_off":
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_mains")

    async def _burst(
        self, prefix: str, command: str, value: int | tuple[int, int, int] | None, ping: bool
    ) -> tuple[int, int, datetime]:
        """Use a backup only when the preferred radio definitely did not send."""
        routes = self.adapter.burst_routes()
        for route in routes:
            try:
                return await self._burst_on(route, prefix, command, value, ping)
            except ESPHomeError as error:
                if route == routes[-1] or error.reason not in (
                    "esphome_offline",
                    "esphome_unavailable",
                    "esphome_incompatible",
                    "esphome_insecure",
                ):
                    raise
            except ManagementError as error:
                if route == routes[-1] or error.opcode not in _BEFORE_DATA:
                    raise
        raise AssertionError("unreachable")

    async def _burst_on(
        self,
        route: str,
        prefix: str,
        command: str,
        value: int | tuple[int, int, int] | None,
        ping: bool,
    ) -> tuple[int, int, datetime]:
        """Rediscover a missing local controller once before a write has started."""
        for attempt in range(2):
            async with self.adapter.radio(route):
                index = self.adapter.index
                if self._unloaded:
                    raise HomeAssistantError("This bulb has been unloaded")
                self._check_effect()
                self._require_power()
                before = self._reply_seq
                self._reply_event.clear()
                sent = self.counter
                started = dt_util.utcnow()
                if command == "time_sync":
                    value = int(started.timestamp())
                try:
                    await self._async_transmit_frame(
                        prefix,
                        sent,
                        command,
                        value,
                        BOOTSTRAP_SECONDS if ping else self.settings.burst_ms / 1000,
                        route,
                    )
                except ManagementError as error:
                    if (
                        not self.adapter.automatic
                        or attempt
                        or error.status != 0x11
                        or error.opcode not in _BEFORE_DATA
                    ):
                        raise
                    missing = error
                except (asyncio.CancelledError, ESPHomeError) as error:
                    if isinstance(error, ESPHomeError) and error.reason != "esphome_uncertain":
                        raise
                    if before == self._reply_seq:
                        self.counter = (sent + 1) & 0xFFFFFF
                    raise
                else:
                    return before, sent, started
            # These errors precede the advertising data. Never repeat a burst
            # on another controller after an ambiguous write or a timeout.
            await self.adapter.async_check()
            if self.adapter.index == index or self.adapter.local_status != "ready":
                raise missing
        raise AssertionError("unreachable")

    async def send_frame(
        self,
        command: str,
        value: int | tuple[int, int, int] | None = None,
        *,
        wait: float = 0.25,
    ) -> datetime:
        """Retry one counter correction and return the final burst's start time."""
        ping = command == "bootstrap"
        prefix = "03" + self._prefix[2:] if ping else self._prefix
        for attempt in range(2):
            before, sent, started = await self._burst(prefix, command, value, ping)
            if self._reply_seq == before:
                # Reserve the next number before waiting. A late correction
                # supersedes it, even if the caller cancels during the wait.
                self.counter = (sent + 1) & 0xFFFFFF
            corrected = await self._async_wait_for_reply(before, wait)
            self._check_effect()
            self._require_power()
            if not corrected or ping:
                return started
            if attempt:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="sync_failed")

    async def async_set_countdown(self, seconds: int) -> None:
        """Synchronise the bulb clock before a new timer. Zero cancels immediately."""
        if not 0 <= seconds <= MAX_COUNTDOWN:
            raise ValueError("Invalid timer duration")
        async with self.operation():
            with self.activity.measure("set_timer" if seconds else "cancel_timer"):
                if seconds:
                    await self.send_frame("time_sync")
                start = await self.send_frame("countdown", seconds)
                self.timer.set_seconds(seconds, start=start)

    async def async_recover_after_power_loss(self) -> None:
        """Resynchronise and turn on without interleaving other actions."""
        async with self.operation():
            with self.activity.measure("recovery"):
                await self.send_frame("bootstrap", wait=PING_WAIT_SECONDS)
                self.activity.mode_uncertain = True
                if self.activity.night_mode:
                    await self.light.async_apply_night(recover=True)
                else:
                    await self.send_frame("on", wait=REPLY_WAIT_SECONDS)
                    self.activity.set_power(True, "recovery")

    async def async_mark_power(self, on: bool) -> None:
        """Correct only the HA estimate, ordered with normal power actions."""
        async with self.operation():
            self.activity.set_power(on, "manual")
            if self.settings.sibling:
                self.store.async_delay_save(self._storage_data, 1)


async def _async_options_changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload only this bulb when options change. Counter updates also notify us."""
    device = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if device is not None and (
        device.settings != Settings.from_entry(entry) or device._key != entry.data[CONF_KEY]
    ):
        await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tuya Beacon P1 from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    store = Store[dict](hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
    saved = await store.async_load() or {}
    counter = int(saved.get("next_counter", entry.data[CONF_COUNTER]))
    device = B509Z2Device(hass, entry, store, counter)
    hass.data[DOMAIN][entry.entry_id] = device
    try:
        device.activity.restore(saved)
        device.activity.before_loss = device.mains.restore(saved.get("mains"))
        device.timer.restore(saved.get("timer_end"), saved.get("timer_seconds"))
        device.timer.interrupted = (
            saved.get("timer_interrupted") is True and device.timer.end is None
        )
        device.mains.start()
        entry.async_on_unload(entry.add_update_listener(_async_options_changed))
        device.adapter.restore_binding(saved.get("adapter_binding"))
        await device.adapter.async_attach(entry.entry_id)
        if device.adapter.identity or saved.get("adapter_binding"):
            device.save_settings()
        device.start_listening()
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        device.stop_listening()
        device.adapter.detach(entry.entry_id)
        hass.data[DOMAIN].pop(entry.entry_id)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Tuya Beacon P1 config entry."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    device.cancel_effect()
    async with device._lock:
        unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if unloaded:
            device.stop_listening()
            device.adapter.detach(entry.entry_id)
            hass.data[DOMAIN].pop(entry.entry_id)
            # Flush any pending timer report before a new Store reads the entry.
            await device.store.async_save(device._storage_data())
        return unloaded
