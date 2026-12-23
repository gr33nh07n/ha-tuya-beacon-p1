"""Switch-off timer, receiver and Bluetooth transmitter sensors."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from . import B509Z2Device, ReceiverReading
from .activity import COMMANDS, POWER_SOURCES
from .adapter import HEALTH_STATES
from .const import DOMAIN, HEARTBEAT_TIMEOUT_SECONDS
from .shared_switch import SIBLING_STATES, PowerEvent

SENSORS = (
    SensorEntityDescription(
        key="rssi",
        translation_key="rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="last_seen",
        translation_key="last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    SensorEntityDescription(
        key="adapter",
        translation_key="adapter",
        icon="mdi:bluetooth",
    ),
    SensorEntityDescription(
        key="transmitter_health",
        translation_key="transmitter_health",
        device_class=SensorDeviceClass.ENUM,
        options=HEALTH_STATES,
        icon="mdi:access-point",
    ),
)


ACTIVITY = (
    SensorEntityDescription(
        key="power_source",
        translation_key="power_source",
        device_class=SensorDeviceClass.ENUM,
        options=POWER_SOURCES,
        icon="mdi:lightbulb-question",
    ),
    SensorEntityDescription(
        key="last_command",
        translation_key="last_command",
        device_class=SensorDeviceClass.ENUM,
        options=COMMANDS,
        icon="mdi:send-check",
    ),
    SensorEntityDescription(
        key="command_duration",
        translation_key="command_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_display_precision=2,
        icon="mdi:timer-outline",
    ),
)

MAINS = (
    SensorEntityDescription(
        key="sibling_status",
        translation_key="sibling_status",
        device_class=SensorDeviceClass.ENUM,
        options=SIBLING_STATES,
        icon="mdi:lightbulb-multiple",
    ),
    SensorEntityDescription(
        key="last_interruption",
        translation_key="last_interruption",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:power-plug-off",
    ),
    SensorEntityDescription(
        key="interruption_duration",
        translation_key="interruption_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        icon="mdi:timer-alert-outline",
    ),
    SensorEntityDescription(
        key="power_cycles_today", translation_key="power_cycles_today", icon="mdi:counter"
    ),
)

RECEPTION = (
    SensorEntityDescription(
        key="best_receiver", translation_key="best_receiver", icon="mdi:bluetooth-connect"
    ),
    SensorEntityDescription(
        key="reception_quality",
        translation_key="reception_quality",
        device_class=SensorDeviceClass.ENUM,
        options=["excellent", "good", "fair", "poor"],
        icon="mdi:signal",
    ),
)


def reception_quality(rssi: int) -> str:
    """Grade the strongest recent reception. This is independent of transmission."""
    if rssi >= -65:
        return "excellent"
    if rssi >= -75:
        return "good"
    return "fair" if rssi >= -85 else "poor"


class InformationSensor(SensorEntity):
    """Expose an existing observation without polling a device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, device: B509Z2Device, description: SensorEntityDescription) -> None:
        self.entity_description = description
        self._device = device
        self._attr_unique_id = f"{device.entry.entry_id}_{description.key}"
        self._attr_device_info = device.device_info
        self._attr_assumed_state = description.key in (
            "last_interruption",
            "interruption_duration",
            "power_cycles_today",
        )

    async def async_added_to_hass(self) -> None:
        if self.entity_description in ACTIVITY:
            self.async_on_remove(self._device.activity.subscribe(self._activity_changed))
        else:
            self.async_on_remove(self._device.mains.subscribe(self._refresh))
        if self.entity_description.key == "power_cycles_today":
            self.async_on_remove(
                async_track_time_change(self.hass, self._refresh, hour=0, minute=0, second=0)
            )

    @callback
    def _activity_changed(self, topic: str) -> None:
        if (self.entity_description.key == "power_source") == (topic == "power"):
            self.async_write_ha_state()

    @callback
    def _refresh(self, _event: PowerEvent | datetime | None) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str | int | float | datetime | None:
        mains = self._device.mains
        activity = self._device.activity
        match self.entity_description.key:
            case "power_source":
                return activity.source
            case "last_command":
                return activity.command
            case "command_duration":
                return activity.duration
            case "sibling_status":
                return mains.sibling_status
            case "last_interruption":
                return mains.last_interruption
            case "interruption_duration":
                return mains.last_duration
            case "power_cycles_today":
                return mains.cycles_today
        return None

    @property
    def extra_state_attributes(self) -> dict | None:
        if self.entity_description.key == "last_command" and (
            sent := self._device.activity.sent_at
        ):
            return {"completed_at": sent.isoformat()}
        if (
            self.entity_description.key == "interruption_duration"
            and self._device.mains.last_return
        ):
            return {
                "heartbeat_gap_seconds": self._device.mains.last_gap,
                "first_packet_after_restart": self._device.mains.last_return.isoformat(),
            }
        return None


class ReceptionSensor(SensorEntity):
    """Summarise fresh local and proxy readings from one scanner snapshot."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, device: B509Z2Device, description: SensorEntityDescription) -> None:
        self.entity_description = description
        self._attr_unique_id = f"{device.entry.entry_id}_{description.key}"
        self._attr_device_info = device.device_info
        self._active = False

    async def async_added_to_hass(self) -> None:
        self._active = True

    async def async_will_remove_from_hass(self) -> None:
        self._active = False

    @callback
    def observe(self, best: tuple[str, int] | None) -> None:
        value = attributes = None
        if best:
            name, rssi = best
            if self.entity_description.key == "best_receiver":
                value = name
                attributes = {"rssi_dbm": rssi}
            else:
                value = reception_quality(rssi)
        if value == self.native_value and attributes == self.extra_state_attributes:
            return
        self._attr_native_value = value
        self._attr_extra_state_attributes = attributes
        if self._active:
            self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the diagnostics and discover proxy sensors on the existing bulb."""
    device: B509Z2Device = hass.data[DOMAIN][entry.entry_id]
    entities = [
        LastSeenSensor(device, description)
        if description.key == "last_seen"
        else B509Z2Sensor(device, description)
        for description in SENSORS
    ]
    reception = [ReceptionSensor(device, description) for description in RECEPTION]
    info = [InformationSensor(device, description) for description in (*ACTIVITY, *MAINS)]
    async_add_entities(
        [*entities, TimerRemainingSensor(device), MainsPowerSensor(device), *info, *reception]
    )

    if not device.listening:
        return
    proxies: dict[str, ProxySignalSensor] = {}

    @callback
    def refresh_proxies(_now: datetime | None = None) -> None:
        """Read the scanner cache without starting any additional BLE scans."""
        now = time.monotonic()
        new = []
        best = None
        selected_in_cache = False
        for reading in device.receiver_readings():
            if not 0 <= now - reading.received < HEARTBEAT_TIMEOUT_SECONDS:
                continue
            if reading.name == device.receiver:
                selected_in_cache = True
            if best is None or reading.rssi > best[1]:
                best = (reading.name, reading.rssi)
            if not reading.remote:
                continue
            if reading.source not in proxies:
                proxies[reading.source] = ProxySignalSensor(device, reading)
                new.append(proxies[reading.source])
            proxies[reading.source].observe(reading, now)
        # Fall back to HA's selected live reading only for a scanner with no fresh
        # cache record. Never let an older, stronger report beat its replacement.
        selected_rssi = device.rssi
        if (
            not selected_in_cache
            and device.receiver
            and selected_rssi is not None
            and (best is None or selected_rssi > best[1])
        ):
            best = (device.receiver, selected_rssi)
        for summary in reception:
            summary.observe(best)
        for entity in proxies.values():
            entity.expire(now)
        if new:
            async_add_entities(new)

    refresh_proxies()
    entry.async_on_unload(async_track_time_interval(hass, refresh_proxies, timedelta(seconds=15)))


class ProxySignalSensor(SensorEntity):
    """Signal strength on one remote receiver, independent of HA's preferred path."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "proxy_rssi"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"last_seen"})

    def __init__(self, device: B509Z2Device, reading: ReceiverReading) -> None:
        self._attr_unique_id = f"{device.entry.entry_id}_proxy_{reading.source.casefold()}"
        self._attr_device_info = device.device_info
        self._attr_translation_placeholders = {"receiver": reading.name}
        self._received = 0.0
        self._active = False

    async def async_added_to_hass(self) -> None:
        self._active = True

    async def async_will_remove_from_hass(self) -> None:
        self._active = False

    @callback
    def observe(self, reading: ReceiverReading, now: float) -> None:
        if reading.received <= self._received:
            return
        self._received = reading.received
        self._attr_native_value = reading.rssi
        seen_at = dt_util.utcnow() - timedelta(seconds=now - reading.received)
        self._attr_extra_state_attributes = {
            "receiver": reading.name,
            "last_seen": seen_at.isoformat(timespec="seconds"),
            "last_rssi_dbm": reading.rssi,
        }
        if self._active:
            self.async_write_ha_state()

    @callback
    def expire(self, now: float) -> None:
        if self.native_value is not None and now - self._received >= HEARTBEAT_TIMEOUT_SECONDS:
            self._attr_native_value = None
            if self._active:
                self.async_write_ha_state()


class B509Z2Sensor(SensorEntity):
    """Expose a diagnostic value without polling the bulb."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, device: B509Z2Device, description: SensorEntityDescription) -> None:
        self.entity_description = description
        self._device = device
        self._attr_unique_id = f"{device.entry.entry_id}_{description.key}"
        self._attr_device_info = device.device_info
        self._receiver = description.key in ("rssi", "last_seen")

    async def async_added_to_hass(self) -> None:
        """Update only when data for this side of the link changes."""
        subscribe = (
            self._device.add_heartbeat_listener
            if self._receiver
            else self._device.adapter.subscribe
        )
        self.async_on_remove(subscribe(self._refresh))

    @callback
    def _refresh(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str | int | datetime | None:
        """Read the latest value, including the original timestamp of a cached packet."""
        match self.entity_description.key:
            case "rssi":
                return self._device.rssi
            case "last_seen":
                return self._device.last_seen
            case "adapter":
                return self._device.adapter.name
            case "transmitter_health":
                return self._device.adapter.status
        return None

    @property
    def extra_state_attributes(self) -> dict | None:
        """Include the local inventory or send history, never packet data."""
        if self.entity_description.key == "rssi":
            return {"receiver": self._device.receiver if self._device.is_online else None}
        if self.entity_description.key == "adapter":
            adapter = self._device.adapter
            attributes = adapter.adapter_attributes()
            if adapter.node and (entry := self.hass.config_entries.async_get_entry(adapter.node)):
                attributes["esphome_node"] = entry.title
            return attributes
        if self.entity_description.key == "transmitter_health":
            return self._device.adapter.health_attributes()
        return None


class LastSeenSensor(B509Z2Sensor, RestoreSensor):
    """Keep historical reception time without restoring connectivity or RSSI."""

    async def async_added_to_hass(self) -> None:
        if previous := await self.async_get_last_sensor_data():
            when = previous.native_value
            if (
                isinstance(when, datetime)
                and when.tzinfo is not None
                and when <= dt_util.utcnow()
                and (self._device.last_seen is None or when > self._device.last_seen)
            ):
                self._device.last_seen = when
        await super().async_added_to_hass()


class MainsPowerSensor(SensorEntity):
    """Estimated mains supply, independent of whether the bulb emits light."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "mains_power"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["likely_on", "likely_off"]
    _attr_icon = "mdi:power-plug"
    _attr_assumed_state = True

    def __init__(self, device: B509Z2Device) -> None:
        self._mains = device.mains
        self._attr_unique_id = f"{device.entry.entry_id}_mains_power"
        self._attr_device_info = device.device_info

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._mains.subscribe(self._refresh))

    @callback
    def _refresh(self, _event: PowerEvent | None) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str | None:
        return self._mains.state


class TimerRemainingSensor(SensorEntity):
    """Time left on the bulb's timer, estimated from the last command or report."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "timer_remaining"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_icon = "mdi:timer-sand"
    _attr_assumed_state = True

    def __init__(self, device: B509Z2Device) -> None:
        self._timer = device.timer
        self._attr_unique_id = f"{device.entry.entry_id}_timer_remaining"
        self._attr_device_info = device.device_info

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._timer.subscribe(self._refresh))

    @callback
    def _refresh(self, _expired: bool) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> int:
        return self._timer.remaining

    @property
    def extra_state_attributes(self) -> dict:
        if self._timer.interrupted:
            return {"finishes_at": None, "interrupted_by_restart": True}
        return {"finishes_at": self._timer.end.isoformat() if self._timer.end else None}
