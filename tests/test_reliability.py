"""State corrections, action timing, restarts and inferred power events."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from test_shared_switch import REGISTRY_ID, MainsFixture
from test_usability import PACKAGE

from custom_components.b509z2_ble import sensor
from custom_components.b509z2_ble.activity import Activity
from custom_components.b509z2_ble.button import B509Z2RecoveryButton, MarkPowerButton
from custom_components.b509z2_ble.shared_switch import MainsMonitor


class ReliabilityTests(MainsFixture):
    async def test_recovery_updates_light(self):
        await B509Z2RecoveryButton(self.entry, self.device).async_press()
        self.assertEqual(self.sent(), [("bootstrap", None), ("on", None)])
        self.assertTrue(self.light.is_on)
        self.assertTrue(self.light.assumed_state)
        self.assertEqual(self.device.activity.source, "recovery")
        self.assertEqual(self.device.activity.command, "recovery")
        self.light.async_write_ha_state.assert_called_once()

    async def test_failed_recovery_does_not_publish(self):
        self.tx.side_effect = [None, TimeoutError()]
        with self.assertRaises(HomeAssistantError):
            await self.device.async_recover_after_power_loss()
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.device.activity.source, "restored")
        self.assertIsNone(self.device.activity.command)
        self.light.async_write_ha_state.assert_not_called()

    async def test_local_corrections_preserve_settings_and_timer(self):
        with patch(f"{PACKAGE}.countdown.async_call_later", return_value=Mock()):
            self.device.timer.set_seconds(600)
        end = self.device.timer.end
        for on in (True, False):
            button = MarkPowerButton(self.device, on)
            await button.async_press()
            self.assertEqual(self.light.is_on, on)
            self.assertEqual(self.device.activity.source, "manual")
            self.assertTrue(self.light.assumed_state)
            self.assertIsNone(self.device.activity.command)
            self.assertEqual(self.device.timer.end, end)
        self.assert_passive()

    async def test_power_guard_covers_every_send(self):
        self.receive(1001, 1)
        self.sibling(1060, "unavailable")
        self.expire(1092)
        for action in (
            self.light.async_turn_on,
            self.light.async_turn_off,
            lambda: self.light.async_turn_on(brightness=15),
            lambda: self.device.async_set_countdown(15),
            self.device.async_recover_after_power_loss,
        ):
            with self.assertRaises(HomeAssistantError) as exc:
                await action()
            self.assertEqual(exc.exception.translation_key, "no_mains")
        self.assertFalse(self.light.is_on)
        self.assertIsNone(self.device.activity.command)
        self.assert_passive()
        self.receive(1100, 2)
        await self.light.async_turn_on()
        self.assertEqual(self.sent(), [("on", None)])

    async def test_power_lost_while_sending(self):
        self.receive(1001, 10)
        self.sibling(1050, "unavailable")
        self.tx.side_effect = lambda *_: self.expire(1092)
        with self.assertRaises(HomeAssistantError) as exc:
            await self.light.async_turn_on()
        self.assertEqual(exc.exception.translation_key, "no_mains")
        self.assertEqual(self.device.counter, 8)
        self.assertFalse(self.light.is_on)
        self.assertIsNone(self.device.activity.command)

    async def test_unknown_does_not_block_control(self):
        self.assertIsNone(self.device.mains.state)
        await self.light.async_turn_on()
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.device.activity.command, "turn_on")

    async def test_correction_queues_after_command(self):
        started = asyncio.Event()
        resume = asyncio.Event()

        async def busy(*args):
            started.set()
            await resume.wait()

        self.tx.side_effect = busy
        turn = asyncio.create_task(self.light.async_turn_on())
        await asyncio.wait_for(started.wait(), 2)
        mark = asyncio.create_task(self.device.async_mark_power(False))
        await asyncio.sleep(0)
        self.assertFalse(mark.done())
        resume.set()
        await asyncio.gather(turn, mark)
        self.assertEqual(self.sent(), [("on", None)])
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.device.activity.source, "manual")
        self.assertEqual(self.device.activity.command, "turn_on")

    async def test_timer_interruption(self):
        with patch(f"{PACKAGE}.countdown.async_call_later", return_value=Mock()):
            self.device.timer.set_seconds(900)
        cancel = self.device.timer._cancel
        self.receive(1001, 20)
        self.sibling(1060, "unavailable")
        self.expire(1092)
        self.assertEqual(self.device.timer.duration, 900)
        self.receive(1201, 5000)
        cancel.assert_called_once()
        self.assertIsNone(self.device.timer.end)
        self.assertFalse(self.device.timer.expired)
        self.assertTrue(self.device._storage_data()["timer_interrupted"])
        self.assertTrue(
            sensor.TimerRemainingSensor(self.device).extra_state_attributes[
                "interrupted_by_restart"
            ]
        )
        self.sibling(1210, "off")
        self.assertTrue(self.light.is_on)
        self.assert_passive()
        with patch(f"{PACKAGE}.countdown.async_call_later", return_value=Mock()):
            await self.device.async_set_countdown(60)
        self.assertFalse(self.device.timer.interrupted)
        self.assertNotIn("timer_interrupted", self.device._storage_data())

    def test_no_timer_loss_for_network_dropout(self):
        with patch(f"{PACKAGE}.countdown.async_call_later", return_value=Mock()):
            self.device.timer.set_seconds(900)
        end = self.device.timer.end
        self.receive(1001, 10)
        self.sibling(1060, "unavailable")
        self.expire(1092)
        self.sibling(1190, "on")
        self.receive(1201, 20)
        self.assertEqual(self.device.timer.end, end)
        self.assertIsNone(self.device.mains.last_interruption)
        self.assertEqual(self.device.mains.cycles_today, 0)
        self.assert_passive()

    async def test_same_colour_reselects_mode_once(self):
        await self.light.async_turn_on(hs_color=(110, 90))
        self.receive(1001, 10)
        self.receive(1041, 9010)
        self.tx.reset_mock()
        await self.light.async_turn_on(hs_color=(185, 50))
        self.assertEqual(self.sent(), [("color", (185, 50, 24)), ("work_mode", 1)])
        await self.light.async_turn_on(hs_color=(250, 80))
        self.assertEqual(self.sent()[-1], ("color", (250, 80, 24)))
        self.assertFalse(self.device.activity.mode_uncertain)

    async def test_white_mode_after_cut_and_failed_attempt(self):
        self.receive(1001, 10)
        self.receive(1041, 9010)
        self.tx.side_effect = [None, TimeoutError()]
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_on(color_temp_kelvin=4250)
        self.assertEqual(self.light.color_temp_kelvin, 3100)
        self.assertTrue(self.device.activity.mode_uncertain)
        self.tx.reset_mock(side_effect=True)
        await self.light.async_turn_on(brightness=128)
        self.assertEqual(self.sent(), [("temperature", 244), ("brightness", 505), ("work_mode", 0)])
        self.assertFalse(self.device.activity.mode_uncertain)
        self.assertEqual(self.device.activity.command, "brightness")

    async def test_action_duration_includes_retry(self):
        self.device._async_wait_for_reply.side_effect = [True, False, False, False]
        with patch(f"{PACKAGE}.activity.monotonic", side_effect=[100.0, 103.1249]):
            await self.light.async_turn_on(hs_color=(20, 88))
        self.assertEqual(self.device.activity.duration, 3.125)
        self.assertEqual(self.tx.await_count, 4)
        self.assertEqual(self.device.activity.command, "colour")
        saved = self.store.async_save.await_args.args[0]
        copy = Activity(self.device.mains)
        copy.restore(json.loads(json.dumps(saved)))
        self.assertEqual(copy.command, "colour")
        self.assertEqual(copy.duration, 3.125)
        self.assertEqual(copy.sent_at, self.device.activity.sent_at)
        self.tx.side_effect = TimeoutError()
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_off()
        self.assertEqual(self.device.activity.sent_at, copy.sent_at)
        self.assertEqual(self.device.activity.command, "colour")

    def test_late_recovery_with_live_heartbeats(self):
        self.receive(1001, 20)
        self.sibling(1060, "unavailable")
        self.expire(1092)
        for when in range(1201, 1402, 20):
            self.receive(when, 30000 + (when - 1201) // 20)
        self.assertFalse(self.light.is_on)
        self.sibling(1408, "off")
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.device.mains.cycles_today, 1)
        self.assert_passive()

    def test_late_recovery_requires_continuous_reception(self):
        self.receive(1001, 20)
        self.sibling(1060, "unavailable")
        self.expire(1092)
        self.receive(1201, 30000)
        self.expire(1292)
        self.sibling(1305, "on")
        self.assertFalse(self.light.is_on)
        self.assert_passive()

    def test_cycle_dates_and_gap(self):
        before = datetime(2026, 1, 10, 23, 59, tzinfo=UTC)
        after = before + timedelta(minutes=2)
        with (
            patch(f"{PACKAGE}.shared_switch.dt_util.now", return_value=before),
            patch(f"{PACKAGE}.shared_switch.dt_util.utcnow", return_value=before),
            patch(f"{PACKAGE}.shared_switch.dt_util.as_local", side_effect=lambda d: d),
        ):
            self.receive(1001, 10)
            self.receive(1041, 5010)
            mains = self.device.mains
            self.assertEqual(mains.cycles_today, 1)
            self.assertEqual(mains.last_return, before)
            self.assertEqual(mains.last_interruption, before - timedelta(seconds=30))
            self.assertEqual(mains.last_duration, 20)
            self.assertEqual(mains.last_gap, 40)
            self.receive(1060, 5010)
            self.assertEqual(mains.cycles_today, 1)
            self.receive(1071, 11010)
            self.assertEqual(mains.cycles_today, 2)
            with (
                patch(f"{PACKAGE}.shared_switch.dt_util.now", return_value=after),
                patch(f"{PACKAGE}.shared_switch.dt_util.utcnow", return_value=after),
            ):
                self.assertEqual(mains.cycles_today, 0)
                self.receive(1090, 23010)
                self.assertEqual(mains.cycles_today, 1)
                self.assertIsNone(mains.last_duration)
        self.assert_passive()

    def test_saved_joint_loss_needs_fresh_heartbeat(self):
        self.receive(1001, 30)
        self.sibling(1050, "unavailable")
        self.expire(1092)
        saved = json.loads(json.dumps(self.device._storage_data()))
        self.now = 1100
        self.make_bulb(sibling_light=REGISTRY_ID)
        self.device.activity.before_loss = self.device.mains.restore(saved["mains"])
        self.device.mains.start()
        self.assertIsNone(self.device.mains.state)
        self.sibling(1101, "on")
        self.receive(1102, 6000, age=30)
        self.assertFalse(self.light.is_on)
        self.assertIsNone(self.device.mains.state)
        self.receive(1121, 6001)
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.device.mains.cycles_today, 1)
        self.tx.assert_not_awaited()

    def test_reload_during_pending_return(self):
        self.receive(1001, 20)
        self.sibling(1060, "unavailable")
        self.expire(1092)
        self.receive(1201, 30000)
        data = self.device._storage_data()
        self.make_bulb(sibling_light=REGISTRY_ID)
        self.device.activity.restore(data)
        self.device.mains.restore(data["mains"])
        self.device.mains.start()
        self.sibling(1210, "on")
        self.assertFalse(self.light.is_on)
        self.receive(1220, 30001)
        self.assertTrue(self.light.is_on)
        self.assertTrue(self.device.activity.mode_uncertain)
        self.assertEqual(self.device.mains.last_duration, 180)
        self.assertEqual(self.device.mains.cycles_today, 1)
        self.tx.assert_not_awaited()

    def test_saved_evidence_is_scoped_and_bounded(self):
        self.receive(1001, 5)
        saved = self.device._storage_data()["mains"]
        now = dt_util.utcnow()
        old = (now - timedelta(minutes=5)).isoformat()
        future = (now + timedelta(days=1)).isoformat()
        for data in (
            None,
            {},
            dict(saved, seen=old),
            dict(saved, seen=future),
            dict(saved, sibling="other"),
            dict(saved, sequence=-1),
            dict(saved, sequence=2**32),
            dict(saved, seen="corrupt"),
        ):
            monitor = MainsMonitor(self.hass, REGISTRY_ID)
            monitor.restore(data)
            monitor.received(1041, 9005)
            self.assertEqual(monitor.cycles_today, 0)
        self.assert_passive()

    def test_invalid_command_history(self):
        for duration in (-1, True, "2", float("inf"), float("nan")):
            self.device.activity.restore(
                {
                    "last_command": {
                        "action": "colour",
                        "duration": duration,
                        "time": dt_util.utcnow().isoformat(),
                    }
                }
            )
            self.assertIsNone(self.device.activity.command)
        self.assert_passive()

    async def test_sensors_track_actions_and_sibling(self):
        info = {}
        with patch(f"{PACKAGE}.sensor.async_track_time_change") as schedule:
            for desc in (*sensor.ACTIVITY, *sensor.MAINS):
                entity = sensor.InformationSensor(self.device, desc)
                entity.async_write_ha_state = Mock()
                await entity.async_added_to_hass()
                info[desc.key] = entity
        self.assertEqual(schedule.call_args.kwargs, dict(hour=0, minute=0, second=0))
        self.receive(1001, 10)
        self.assertEqual(info["sibling_status"].native_value, "available")
        self.assertEqual(info["power_source"].native_value, "restored")
        self.sibling(1050, "unavailable")
        self.assertEqual(info["sibling_status"].native_value, "unavailable")
        self.expire(1092)
        self.receive(1200, 9000)
        self.sibling(1209, "off")
        self.assertEqual(info["power_cycles_today"].native_value, 1)
        self.assertEqual(info["interruption_duration"].native_value, 179)
        self.assertEqual(
            info["interruption_duration"].extra_state_attributes["heartbeat_gap_seconds"], 199
        )
        self.assertIsNotNone(info["last_interruption"].native_value)
        await self.light.async_turn_off()
        self.assertEqual(info["power_source"].native_value, "command")
        self.assertEqual(info["last_command"].native_value, "turn_off")
        self.assertEqual(
            info["last_command"].extra_state_attributes["completed_at"],
            self.device.activity.sent_at.isoformat(),
        )
        self.assertIsNotNone(info["command_duration"].native_value)
        info["last_command"].async_write_ha_state.assert_called_once()
        await self.device.async_mark_power(True)
        self.assertEqual(info["power_source"].native_value, "manual")
        info["last_command"].async_write_ha_state.assert_called_once()

    async def test_best_receiver_and_expiry(self):
        from custom_components.b509z2_ble import ReceiverReading

        self.device._unsub_ble = Mock()
        self.entry.async_on_unload = Mock()
        self.device.receiver_readings = Mock(
            return_value=[
                ReceiverReading("a", "Far", 999, -80),
                ReceiverReading("b", "Near", 998, -64),
                ReceiverReading("c", "Stale", 900, -40),
                ReceiverReading("d", "Local", 999, -57, False),
            ]
        )
        sensors = []
        with (
            patch(f"{PACKAGE}.sensor.async_track_time_interval") as schedule,
            patch.object(sensor, "time", monotonic=lambda: self.now),
        ):
            await sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
            best, grade = sensors[13:15]
            self.assertEqual(best.native_value, "Local")
            self.assertEqual(grade.native_value, "excellent")
            self.assertEqual(best.extra_state_attributes, {"rssi_dbm": -57})
            self.assertEqual(len(sensors), 17)
            for summary in (best, grade):
                summary.async_write_ha_state = Mock()
                await summary.async_added_to_hass()
            self.device.receiver_readings.return_value = [ReceiverReading("a", "Far", 1001, -82)]
            self.now = 1002
            refresh = schedule.call_args.args[1]
            refresh()
            self.assertEqual(best.native_value, "Far")
            self.assertEqual(grade.native_value, "fair")
            refresh()
            best.async_write_ha_state.assert_called_once()
            self.now = 1092
            refresh()
            self.assertIsNone(best.native_value)
            self.assertIsNone(grade.native_value)
            self.assertIsNone(best.extra_state_attributes)
            self.assert_passive()

    def test_signal_bands(self):
        self.assertEqual(
            [sensor.reception_quality(r) for r in (-65, -66, -75, -76, -85, -86)],
            ["excellent", "good", "good", "fair", "fair", "poor"],
        )

    def test_all_information_translated(self):
        root = Path(sensor.__file__).parent
        for lang in ("en", "it"):
            doc = json.loads((root / "translations" / f"{lang}.json").read_text())
            self.assertTrue(doc["exceptions"]["no_mains"]["message"])
            for desc in (*sensor.ACTIVITY, *sensor.MAINS, *sensor.RECEPTION):
                row = doc["entity"]["sensor"][desc.translation_key]
                self.assertTrue(row["name"])
                if desc.options is not None:
                    self.assertEqual(set(row["state"]), set(desc.options))
            for key in ("mark_on", "mark_off"):
                self.assertTrue(doc["entity"]["button"][key]["name"])

    def test_timer_expired_during_cut(self):
        self.receive(1001, 10)
        self.sibling(1050, "unavailable")
        self.expire(1092)
        self.device._timer_expired(True)
        self.receive(1200, 9010)
        self.sibling(1210, "off")
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.device.mains.cycles_today, 1)
        self.assert_passive()

    def test_timer_expiry_still_wins_after_signal_loss(self):
        self.device.activity.set_power(True, "command")
        self.receive(1001, 10)
        self.sibling(1050, "unavailable")
        self.expire(1092)
        self.device._timer_expired(True)
        self.receive(1200, 20)
        self.sibling(1210, "off")
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.device.activity.source, "timer")
        self.assert_passive()

    async def test_cache_supersedes_old_selected_rssi(self):
        from custom_components.b509z2_ble import ReceiverReading

        self.device._unsub_ble = Mock()
        self.entry.async_on_unload = Mock()
        self.device.receiver = "Far"
        self.device._last_heartbeat = 990
        self.device._rssi = -49
        self.device.receiver_readings = Mock(
            return_value=[
                ReceiverReading("a", "Far", 999, -80),
                ReceiverReading("b", "Near", 998, -64),
            ]
        )
        sensors = []
        with (
            patch(f"{PACKAGE}.sensor.async_track_time_interval"),
            patch.object(sensor, "time", monotonic=lambda: self.now),
        ):
            await sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
        best = sensors[13]
        self.assertEqual(best.native_value, "Near")
        self.assertEqual(best.extra_state_attributes, {"rssi_dbm": -64})
        self.assert_passive()

    def test_duplicate_packets_cannot_extend_recovery(self):
        self.receive(1001, 20)
        self.sibling(1060, "unavailable")
        self.expire(1092)
        self.receive(1201, 30000)
        self.receive(1280, 30000)
        self.receive(1340, 30000)
        self.sibling(1360, "on")
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.device.mains.cycles_today, 1)
        self.assert_passive()
