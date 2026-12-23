"""Bluetooth diagnostics and Repairs without a real adapter or bulb."""

import asyncio
import json
import struct
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.b509z2_ble import (
    B509Z2Device,
    adapter,
    config_flow,
    diagnostics,
    sensor,
)
from custom_components.b509z2_ble import protocol as p
from custom_components.b509z2_ble.const import DOMAIN
from custom_components.b509z2_ble.light import B509Z2Light

INTEGRATION = "custom_components.b509z2_ble"


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(p, "_management_socket"))
        self.command = self.enterContext(patch.object(p, "_management_command"))
        self.indexes = struct.pack("<3H", 2, 2, 0)
        self.info = bytes(9) + struct.pack("<II", 0x201, 0x201)
        self.commands = struct.pack("<7H", 4, 1, 0x3D, 0x3F, 0x54, 0x55, 0x55)

    def test_read_only_inventory(self):
        features = struct.pack("<IBBBBBB", 0x6000, 31, 31, 5, 2, 3, 1)
        self.command.side_effect = [self.indexes, self.info, self.commands, features]
        info = p.probe_adapter(2)
        self.assertEqual(info, p.AdapterInfo("ready", (0, 2), True, True, 5, 3, True))
        self.assertEqual(
            [c.args[1:] for c in self.command.call_args_list],
            [(65535, 3, b""), (2, 4, b""), (65535, 2, b""), (2, 0x3D, b"")],
        )

    def test_absent_adapter_never_selects_another(self):
        self.command.return_value = self.indexes
        self.assertEqual(p.probe_adapter(1), p.AdapterInfo("adapter_missing", (0, 2)))
        self.command.assert_called_once()

    def test_disabled_or_incompatible(self):
        for supported, active, reason in [
            (0, 1, "unsupported"),
            (0x201, 0, "adapter_off"),
            (0x201, 1, "le_disabled"),
        ]:
            with self.subTest(reason=reason):
                info = bytes(9) + struct.pack("<II", supported, active)
                self.command.side_effect = [self.indexes, info]
                self.assertEqual(p.probe_adapter(0).status, reason)

    def test_no_slots(self):
        full = struct.pack("<IBBBBB", 0x6000, 31, 31, 1, 1, 1)
        self.command.side_effect = [self.indexes, self.info, self.commands, full]
        self.assertEqual(p.probe_adapter(0).status, "adapter_busy")

    def test_missing_opcode_does_not_count_event(self):
        data = struct.pack("<6H", 3, 1, 0x3D, 0x3F, 0x54, 0x55)
        self.command.side_effect = [self.indexes, self.info, data]
        self.assertEqual(p.probe_adapter(0).status, "unsupported")

    def test_malformed_capabilities(self):
        for replies in [
            [b"\x01\x00"],
            [self.indexes, bytes(16)],
            [self.indexes, self.info, bytes(2)],
            [self.indexes, self.info, self.commands, bytes(7)],
        ]:
            with self.subTest(replies=replies):
                self.command.side_effect = replies
                self.assertEqual(p.probe_adapter(0).status, "send_failed")

    def test_permission_denied_and_timeout(self):
        for error, reason in [
            (PermissionError(), "permission_denied"),
            (TimeoutError(), "adapter_timeout"),
        ]:
            self.command.side_effect = error
            self.assertEqual(p.probe_adapter(0).status, reason)

    def test_issue_translations_match_all_states(self):
        root = Path(p.__file__).parent
        en = json.loads((root / "strings.json").read_text())
        self.assertEqual(en, json.loads((root / "translations/en.json").read_text()))
        for data in [en, json.loads((root / "translations/it.json").read_text())]:
            health = data["entity"]["sensor"]["transmitter_health"]["state"]
            self.assertEqual(set(health), set(adapter.HEALTH_STATES))
            self.assertEqual(
                set(data["issues"]), set(health) - {"ready"} | {"receiver_unavailable"}
            )
            for name, issue in data["issues"].items():
                self.assertIn(
                    "{name}" if name == "receiver_unavailable" else "{adapter}", issue["title"]
                )
                self.assertTrue(issue["description"])


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = Mock(data={}, async_add_executor_job=AsyncMock())
        self.entry = SimpleNamespace(
            entry_id="one",
            title="Private bulb",
            data={"adapter": 0, "mac": "AA:BB:CC:DD:EE:FF", "beacon_key": "x" * 16},
        )
        self.device = B509Z2Device(self.hass, self.entry, AsyncMock(), 10)
        self.hass.data[DOMAIN] = {"one": self.device}
        self.radio = self.device.adapter
        self.interval = self.enterContext(patch(f"{INTEGRATION}.adapter.async_track_time_interval"))
        self.timer = self.enterContext(patch(f"{INTEGRATION}.async_call_later"))
        self.scanner = self.enterContext(
            patch(f"{INTEGRATION}.bluetooth.async_scanner_by_source", return_value=None)
        )
        self.create = self.enterContext(patch(f"{INTEGRATION}.ir.async_create_issue"))
        self.delete = self.enterContext(patch(f"{INTEGRATION}.ir.async_delete_issue"))
        self.ready = p.AdapterInfo("ready", (0,), True, True, 5, 5, True)
        self.hass.async_add_executor_job.return_value = self.ready

    def receive(self, when, rssi=-62, packet=None):
        info = SimpleNamespace(
            time=when,
            rssi=rssi,
            address="AA:BB:CC:DD:EE:FF",
            source="11:22:33:44:55:66",
            manufacturer_data={0xD007: b"sample"},
        )
        with patch(f"{INTEGRATION}.parse_beacon_packet", return_value=packet):
            self.device._handle_bluetooth_event(info, None)

    async def test_setup_uses_detected_adapter_without_requiring_one(self):
        flow = config_flow.ConfigFlow()
        flow.hass = self.hass
        self.hass.async_add_executor_job.return_value = (2, 4)
        form = await flow.async_step_user()
        args = {"mac": self.entry.data["mac"], "beacon_key": self.entry.data["beacon_key"]}
        self.assertEqual(form["data_schema"](args)["adapter"], 2)
        self.assertEqual(form["description_placeholders"]["adapters"], "hci2, hci4")
        self.hass.async_add_executor_job.side_effect = PermissionError()
        form = await flow.async_step_user()
        self.assertEqual(form["data_schema"](args)["adapter"], 0)

    async def test_invalid_packet_cannot_mark_online(self):
        self.receive(time.monotonic())
        self.assertIsNone(self.device.last_seen)
        self.assertIsNone(self.device.rssi)
        self.timer.assert_not_called()

    async def test_cached_reply_keeps_original_age_and_counter(self):
        now = time.monotonic()
        packet = {"kind": "sn_reply", "bulb_sn": 100, "recv_sn": 3}
        self.receive(now - 100, packet=packet)
        self.assertFalse(self.device.is_online)
        self.assertIsNone(self.device.rssi)
        self.assertLess(self.device.last_seen, dt_util.utcnow() - timedelta(seconds=99))
        self.timer.assert_not_called()
        self.receive(now - 20, packet=packet)
        self.assertEqual(self.device.counter, 10)
        self.assertEqual(self.device.rssi, -62)
        self.assertAlmostEqual(self.timer.call_args.args[1], 70, delta=1)
        self.receive(now - 30, -80, packet)
        self.assertEqual(self.device.rssi, -62)

    async def test_expiry_and_unload(self):
        now = time.monotonic()
        packet = {"kind": "other", "payload": b"", "recv_sn": 1, "cmd": 4}
        listener = Mock()
        self.device.add_heartbeat_listener(listener)
        self.receive(now, packet=packet)
        self.assertTrue(self.device.is_online)
        self.assertEqual(self.device.rssi, -62)
        last_seen = self.device.last_seen
        with patch(f"{INTEGRATION}.time", monotonic=lambda: now + 91):
            self.timer.call_args.args[2](dt_util.utcnow())
            self.assertFalse(self.device.is_online)
            self.assertIsNone(self.device.rssi)
            self.assertEqual(self.device.last_seen, last_seen)
            self.assertEqual(listener.call_count, 2)
        self.receive(time.monotonic(), 127, packet)
        self.assertIsNone(self.device.rssi)
        self.device.stop_listening()
        self.timer.return_value.assert_called_once()
        self.receive(time.monotonic(), -42, packet)
        self.assertIsNone(self.device.rssi)

    async def test_diagnostics_exclude_private_configuration(self):
        await self.radio.async_attach("one")
        self.receive(time.monotonic() - 1, packet={"kind": "other"})
        report = await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertEqual(report["transmitter"]["status"], "ready")
        self.assertEqual(report["receiver"]["rssi_dbm"], -62)
        body = json.dumps(report)
        for text in [
            "beacon_key",
            "counter",
            self.entry.data["beacon_key"],
            self.entry.data["mac"],
            self.entry.title,
            "sample",
        ]:
            self.assertNotIn(text, body)

    async def test_sensors_share_existing_device(self):
        await self.radio.async_attach("one")
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        self.assertEqual(
            [s.native_value for s in entities],
            [
                None,
                None,
                "hci0",
                "ready",
                0,
                None,
                "initial",
                None,
                None,
                "not_configured",
                None,
                None,
                None,
                None,
                None,
            ],
        )
        self.assertEqual(len({s.unique_id for s in entities}), 15)
        for s in entities:
            self.assertEqual(s.device_info, self.device.device_info)
            self.assertEqual(
                s.entity_category, None if s in entities[4:] else EntityCategory.DIAGNOSTIC
            )
            self.assertFalse(s.should_poll)
        self.assertEqual(entities[2].extra_state_attributes["free_slots"], 5)

    async def test_single_timer_and_issue_per_adapter(self):
        other = B509Z2Device(self.hass, self.entry, AsyncMock(), 20)
        self.assertIs(other.adapter, self.radio)
        self.hass.async_add_executor_job.return_value = p.AdapterInfo("adapter_missing", ())
        await self.radio.async_attach("one")
        await other.adapter.async_attach("two")
        self.interval.assert_called_once()
        self.create.assert_not_called()
        await self.radio.async_check()
        await self.radio.async_check()
        self.create.assert_called_once()
        self.assertEqual(self.create.call_args.kwargs["translation_key"], "adapter_missing")
        self.radio.detach("one")
        self.delete.assert_not_called()
        self.radio.detach("two")
        self.delete.assert_called_once_with(self.hass, DOMAIN, "transmitter_hci0")
        self.interval.return_value.assert_called_once()

    async def test_adapter_reappears_and_no_probe_during_advertising(self):
        self.hass.async_add_executor_job.side_effect = [
            p.AdapterInfo("adapter_off"),
            p.AdapterInfo("adapter_off"),
            self.ready,
        ]
        await self.radio.async_attach("one")
        async with self.radio.lock:
            await self.radio.async_check()
        self.hass.async_add_executor_job.assert_awaited_once()
        await self.radio.async_check()
        self.create.assert_called_once()
        await self.radio.async_check()
        self.delete.assert_called_once()
        self.assertEqual(self.radio.status, "ready")

    async def test_successful_probe_does_not_mask_denied_transmission(self):
        await self.radio.async_attach("one")
        self.hass.async_add_executor_job.side_effect = [PermissionError(), self.ready, True]
        light = B509Z2Light(self.entry, self.device)
        with self.assertRaises(HomeAssistantError) as error:
            await light.async_turn_on()
        self.assertEqual(error.exception.translation_key, "permission_denied")
        self.create.assert_called_once()
        self.assertFalse(light.is_on)
        await self.radio.async_check()
        self.assertEqual(self.radio.status, "permission_denied")
        self.delete.assert_not_called()
        async with self.device.operation():
            await self.device.send_frame("on", wait=0)
        self.delete.assert_called_once()
        self.assertEqual(self.radio.status, "ready")
        self.assertGreaterEqual(self.radio.last_success, self.radio.last_failure)

    async def test_slot_release_failure_does_not_reuse_counter(self):
        self.hass.async_add_executor_job.return_value = False
        async with self.device.operation():
            await self.device.send_frame("off", wait=0)
        self.assertEqual(self.device.counter, 11)
        self.assertEqual(self.radio.status, "cleanup_failed")
        self.create.assert_called_once()

    async def test_receiver_failure_and_unload(self):
        with patch(f"{INTEGRATION}.bluetooth", None):
            self.device.start_listening()
        self.assertFalse(self.device.listening)
        self.assertEqual(self.create.call_args.kwargs["translation_key"], "receiver_unavailable")
        self.device.stop_listening()
        self.delete.assert_called_once_with(self.hass, DOMAIN, "receiver_one")

    async def test_restore_only_historical_timestamp(self):
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        previous = dt_util.utcnow() - timedelta(hours=2)
        entities[1].async_get_last_sensor_data = AsyncMock(
            return_value=SimpleNamespace(native_value=previous)
        )
        await entities[1].async_added_to_hass()
        self.assertEqual(entities[1].native_value, previous)
        self.assertFalse(self.device.is_online)
        self.assertIsNone(entities[0].native_value)
        report = await diagnostics.async_get_device_diagnostics(self.hass, self.entry, Mock())
        self.assertEqual(report["receiver"]["last_seen"], previous.isoformat())

    async def test_new_packet_wins_over_restore(self):
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        self.receive(time.monotonic() - 1, packet={"kind": "other"})
        last_seen = self.device.last_seen
        entities[1].async_get_last_sensor_data = AsyncMock(
            return_value=SimpleNamespace(native_value=last_seen - timedelta(hours=2))
        )
        await entities[1].async_added_to_hass()
        self.assertEqual(entities[1].native_value, last_seen)
        self.assertTrue(self.device.is_online)

    async def test_inflight_probe_cannot_raise_after_unload(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def probe(*_args):
            started.set()
            await release.wait()
            return p.AdapterInfo("adapter_missing")

        self.hass.async_add_executor_job.return_value = p.AdapterInfo("adapter_missing")
        await self.radio.async_attach("one")
        self.hass.async_add_executor_job.side_effect = probe
        task = asyncio.create_task(self.radio.async_check())
        await started.wait()
        self.radio.detach("one")
        release.set()
        await task
        self.create.assert_not_called()

    async def test_cancel_before_executor_completes(self):
        # Like HomeAssistant.async_add_executor_job, return a scheduled Future.
        job = asyncio.get_running_loop().create_future()
        self.hass.async_add_executor_job = Mock(return_value=job)
        light = B509Z2Light(self.entry, self.device)
        task = asyncio.create_task(light.async_turn_on())
        await asyncio.sleep(0)
        self.hass.async_add_executor_job.assert_called_once()
        task.cancel()
        await asyncio.sleep(0)
        self.assertTrue(self.radio.lock.locked())
        job.set_result(True)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.radio.lock.locked())
        self.assertEqual(self.radio.status, "ready")
        self.assertEqual(self.device.counter, 11)

    async def test_rssi_tracks_selected_receiver_without_exporting_its_name(self):
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        self.scanner.return_value = SimpleNamespace(adapter="my-private-proxy")
        self.receive(time.monotonic() - 3, -62, {"kind": "other"})
        self.assertEqual(entities[0].extra_state_attributes, {"receiver": "my-private-proxy"})
        report = await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertNotIn("my-private-proxy", json.dumps(report))
        self.scanner.return_value = SimpleNamespace(adapter="hci0")
        self.receive(time.monotonic() - 2, -81, {"kind": "other"})
        self.assertEqual(entities[0].native_value, -81)
        self.assertEqual(entities[0].extra_state_attributes, {"receiver": "hci0"})
        self.scanner.return_value = SimpleNamespace(adapter="11:22:33:44:55:66")
        self.receive(time.monotonic() - 1, -71, {"kind": "other"})
        self.assertEqual(entities[0].extra_state_attributes, {"receiver": None})

    async def test_proxy_cache_filters_local_expired_and_unverified_packets(self):
        from homeassistant.components import bluetooth
        from homeassistant.components.bluetooth import BaseHaRemoteScanner

        self.device._unsub_ble = Mock()
        self.entry.async_on_unload = Mock()
        self.enterContext(patch.object(sensor, "async_track_time_interval"))
        now = time.monotonic()

        def detection(source, age, rssi, payload=b"verified", remote=True):
            scanner = Mock(spec=BaseHaRemoteScanner) if remote else Mock()
            scanner.source = source
            scanner.adapter = "proxy-" + source
            scanner.discovered_device_timestamps = {self.entry.data["mac"]: now - age}
            adv = SimpleNamespace(rssi=rssi, manufacturer_data={0xD007: payload})
            return SimpleNamespace(scanner=scanner, advertisement=adv)

        detections = [
            detection("a", 2, -55),
            detection("b", 5, -70),
            detection("c", 92, -60),
            detection("d", 1, -10, payload=b"wrong"),
            detection("e", 3, -45, remote=False),
            detection("f", 1, 127),
        ]
        lookup = self.enterContext(
            patch.object(bluetooth, "async_scanner_devices_by_address", return_value=detections)
        )
        self.enterContext(
            patch(
                f"{INTEGRATION}.parse_beacon_packet",
                side_effect=lambda data, *args, **kwargs: (
                    {"kind": "sn_reply"} if data == b"verified" else None
                ),
            )
        )
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        lookup.assert_called_once_with(self.hass, self.entry.data["mac"], connectable=False)
        self.assertEqual(len(entities), 17)
        first, second = entities[-2:]
        self.assertEqual([first.native_value, second.native_value], [-55, -70])
        self.assertEqual(first.extra_state_attributes["receiver"], "proxy-a")
        self.assertEqual(second.extra_state_attributes["receiver"], "proxy-b")
        self.assertEqual(first.native_unit_of_measurement, "dBm")
        self.assertIsNone(first.entity_category)
        self.assertEqual(self.device.counter, 10)
        self.assertIsNone(self.device.last_seen)

    async def test_late_proxy_and_independent_expiry(self):
        from custom_components.b509z2_ble import ReceiverReading

        self.entry.async_on_unload = Mock()
        self.device._unsub_ble = Mock()
        clock = self.enterContext(patch.object(sensor, "time"))
        clock.monotonic.return_value = 1000
        schedule = self.enterContext(patch.object(sensor, "async_track_time_interval"))
        self.device.receiver_readings = Mock(return_value=[ReceiverReading("a", "one", 999, -64)])
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        self.entry.async_on_unload.assert_called_once_with(schedule.return_value)
        refresh = schedule.call_args.args[1]
        original = entities[-1]
        last_seen = original.extra_state_attributes["last_seen"]
        self.assertEqual(original.native_value, -64)
        original.async_write_ha_state = Mock()
        await original.async_added_to_hass()
        clock.monotonic.return_value = 1015
        self.device.receiver_readings.return_value = [
            ReceiverReading("a", "one", 999, -64),
            ReceiverReading("b", "two", 1014, -85),
        ]
        refresh()
        original.async_write_ha_state.assert_not_called()
        self.assertEqual(len(entities), 17)
        self.assertNotEqual(entities[-1].unique_id, original.unique_id)
        clock.monotonic.return_value = 1090
        refresh()
        self.assertIsNone(original.native_value)
        self.assertEqual(original.extra_state_attributes["last_seen"], last_seen)
        self.assertEqual(original.extra_state_attributes["last_rssi_dbm"], -64)
        self.assertEqual(entities[-1].native_value, -85)
        self.device.receiver_readings.return_value = [ReceiverReading("a", "one", 1088, -70)]
        refresh()
        self.assertEqual(len(entities), 17)
        self.assertEqual(original.native_value, -70)
        self.assertEqual(original.async_write_ha_state.call_count, 2)
