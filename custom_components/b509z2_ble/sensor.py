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
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import B509Z2Device, ProxyReading
from .adapter import HEALTH_STATES
from .const import DOMAIN, HEARTBEAT_TIMEOUT_SECONDS
from .shared_switch import PowerEvent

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
    async_add_entities([*entities, TimerRemainingSensor(device), MainsPowerSensor(device)])

    if not device.listening:
        return
    proxies: dict[str, ProxySignalSensor] = {}

    @callback
    def refresh_proxies(_now: datetime | None = None) -> None:
        """Read the scanner cache without starting any additional BLE scans."""
        now = time.monotonic()
        new = []
        for reading in device.proxy_readings():
            if not 0 <= now - reading.received < HEARTBEAT_TIMEOUT_SECONDS:
                continue
            if reading.source not in proxies:
                proxies[reading.source] = ProxySignalSensor(device, reading)
                new.append(proxies[reading.source])
            proxies[reading.source].observe(reading, now)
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

    def __init__(self, device: B509Z2Device, reading: ProxyReading) -> None:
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
    def observe(self, reading: ProxyReading, now: float) -> None:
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
            return self._device.adapter.adapter_attributes()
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
        return {"finishes_at": self._timer.end.isoformat() if self._timer.end else None}
