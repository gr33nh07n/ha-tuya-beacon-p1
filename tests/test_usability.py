"""Per-bulb configuration, slider behaviour, restoration and hardware timers."""

import asyncio
import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

import voluptuous as vol
from homeassistant.components.light import ColorMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoredExtraData

from custom_components.b509z2_ble import (
    B509Z2Device,
    _async_options_changed,
    config_flow,
    protocol,
)
from custom_components.b509z2_ble.button import CancelCountdownButton
from custom_components.b509z2_ble.const import DOMAIN
from custom_components.b509z2_ble.countdown import Countdown
from custom_components.b509z2_ble.light import B509Z2Light
from custom_components.b509z2_ble.number import B509Z2CountdownNumber
from custom_components.b509z2_ble.sensor import TimerRemainingSensor
from custom_components.b509z2_ble.settings import Settings

PACKAGE = "custom_components.b509z2_ble"


class BulbTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = Mock(data={}, async_add_executor_job=AsyncMock(return_value=(0, 2)))
        self.entry = SimpleNamespace(
            entry_id="test",
            title="Test",
            options={},
            data={
                "adapter": 0,
                "mac": "AA:BB:CC:DD:EE:FF",
                "beacon_key": "x" * 16,
                "next_counter": 7,
            },
        )
        self.hass.config_entries.async_get_entry.return_value = self.entry
        self.hass.config_entries.async_reload = AsyncMock()
        self.store = Mock(async_save=AsyncMock())
        self.make_bulb()

    def make_bulb(self, **options):
        self.entry.options = options
        self.device = B509Z2Device(self.hass, self.entry, self.store, 7)
        self.hass.data[DOMAIN] = {self.entry.entry_id: self.device}
        self.light = B509Z2Light(self.entry, self.device)
        self.light.async_write_ha_state = Mock()
        self.tx = self.device._async_transmit_frame = AsyncMock()
        self.device._async_wait_for_reply = AsyncMock(return_value=False)

    def sent(self):
        return [c.args[2:4] for c in self.tx.await_args_list]

    async def restore(self, state, extra=None, **attrs):
        self.light.async_get_last_state = AsyncMock(
            return_value=SimpleNamespace(state=state, attributes=attrs)
        )
        self.light.async_get_last_extra_data = AsyncMock(return_value=extra)
        await self.light.async_added_to_hass()


class SettingsTests(BulbTests):
    def options_flow(self):
        flow = config_flow.ConfigFlow.async_get_options_flow(self.entry)
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        return flow

    async def test_edit_without_credentials(self):
        flow = self.options_flow()
        form = await flow.async_step_init()
        self.assertEqual(form["description_placeholders"]["adapters"], "hci0, hci2")
        defaults = form["data_schema"]({})
        self.assertEqual(
            defaults,
            dict(
                adapter=0,
                transport="bluez",
                restore_state=True,
                warm_kelvin=2000,
                cool_kelvin=6500,
                reverse_temperature=False,
                slider_window_ms=75,
                advertising_ms=500,
                auto_adapter=True,
                power_return="assume_on",
                reapply_settings=False,
                night_limit=15,
                night_kelvin=2200,
                transition_seconds=0,
                favourite_1=dict(mode="white", brightness=40, kelvin=2700, rgb=[255, 140, 30]),
                favourite_2=dict(mode="white", brightness=100, kelvin=5000, rgb=[80, 180, 255]),
                favourite_3=dict(mode="colour", brightness=65, kelvin=3000, rgb=[255, 90, 20]),
                favourite_4=dict(mode="colour", brightness=50, kelvin=4000, rgb=[35, 80, 255]),
            ),
        )
        result = await flow.async_step_init(
            {**defaults, "adapter": 2, "warm_kelvin": 2700, "advertising_ms": 350}
        )
        self.assertEqual(result["data"]["adapter"], 2)
        self.assertEqual(result["data"]["warm_kelvin"], 2700)
        self.assertNotIn("beacon_key", result["data"])
        self.assertNotIn("mac", result["data"])

    async def test_invalid_calibration(self):
        flow = self.options_flow()
        for warm, cool in ((4000, 4000), (5800, 2500)):
            form = await flow.async_step_init(dict(warm_kelvin=warm, cool_kelvin=cool))
            self.assertEqual(form["errors"]["cool_kelvin"], "invalid_range")

    async def test_timing_and_index_limits(self):
        schema = (await self.options_flow().async_step_init())["data_schema"]
        for k, value in [
            ("adapter", -1),
            ("adapter", 65535),
            ("advertising_ms", 299),
            ("advertising_ms", 1501),
            ("slider_window_ms", -1),
            ("slider_window_ms", 301),
        ]:
            with self.subTest(option=k, value=value), self.assertRaises(vol.Invalid):
                schema({k: value})

    async def test_fraction_and_preserve_form_input(self):
        flow = self.options_flow()
        form = await flow.async_step_init({"slider_window_ms": 25.5, "warm_kelvin": 2700})
        self.assertEqual(form["errors"], {"slider_window_ms": "whole_number"})
        self.assertEqual(form["type"], "form")
        self.assertEqual(self.entry.options, {})

    async def test_only_options_trigger_reload(self):
        self.entry.data["next_counter"] += 1
        await _async_options_changed(self.hass, self.entry)
        self.hass.config_entries.async_reload.assert_not_called()
        self.entry.options = {"adapter": 2}
        await _async_options_changed(self.hass, self.entry)
        self.hass.config_entries.async_reload.assert_awaited_once_with("test")

    async def test_options_are_translated(self):
        root = Path(config_flow.__file__).parent
        form = await self.options_flow().async_step_init()
        for lang in ("en", "it"):
            data = json.loads((root / "translations" / f"{lang}.json").read_text())
            step = data["options"]["step"]["init"]
            self.assertEqual(
                set(step["data"]) | set(step["sections"]), set(form["data_schema"].schema)
            )
            for name, part in step["sections"].items():
                self.assertEqual(
                    set(part["data"]), set(form["data_schema"].schema[name].schema.schema)
                )
            self.assertEqual(set(step["data_description"]), set(step["data"]))
            self.assertIn("cancel_countdown", data["entity"]["button"])
            self.assertIn("timer_remaining", data["entity"]["sensor"])
            self.assertIn("invalid_sibling", data["options"]["error"])
            self.assertEqual(
                set(data["entity"]["sensor"]["mains_power"]["state"]), {"likely_on", "likely_off"}
            )

    async def test_range_round_trip(self):
        for reverse in (False, True):
            settings = Settings(0, warm=2200, cool=7200, reverse=reverse)
            for dp in range(1001):
                self.assertEqual(settings.encode_temperature(settings.decode_temperature(dp)), dp)
            self.assertEqual(settings.encode_temperature(1000), 1000 if reverse else 0)
            self.assertEqual(settings.encode_temperature(10000), 0 if reverse else 1000)

    async def test_calibrated_command_and_report(self):
        self.make_bulb(
            warm_kelvin=2700, cool_kelvin=5700, reverse_temperature=True, slider_window_ms=0
        )
        self.device.activity.is_on = True
        self.assertEqual(self.light.min_color_temp_kelvin, 2700)
        self.assertEqual(self.light.max_color_temp_kelvin, 5700)
        await self.light.async_turn_on(color_temp_kelvin=3450)
        self.assertEqual(self.sent(), [("temperature", 750)])
        self.light._handle_dp_update(4, 2, (250).to_bytes(4, "big"))
        self.assertEqual(self.light.color_temp_kelvin, 4950)

    async def test_radio_duration_and_recovery(self):
        self.make_bulb(adapter=2, advertising_ms=350)
        await self.light.async_turn_on()
        self.assertEqual(self.device.adapter.index, 2)
        self.assertEqual(self.tx.await_args.args[4:], (0.35, "bluez"))
        self.assertEqual(self.device._async_wait_for_reply.await_args.args[-1], 0.25)
        await self.device.async_recover_after_power_loss()
        self.assertEqual([c.args[4] for c in self.tx.await_args_list], [0.35, 0.6, 0.35])
        self.assertEqual(
            [c.args[-1] for c in self.device._async_wait_for_reply.await_args_list],
            [0.25, 4.0, 2.0],
        )


class StateTests(BulbTests):
    async def test_restore_on_without_sending(self):
        await self.restore("on", brightness=44, color_mode="hs", hs_color=[30, 55])
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.light.brightness, 44)
        self.assertEqual(self.light.hs_color, (30, 55))
        self.assertEqual(self.light.color_mode, ColorMode.HS)
        self.assertTrue(self.light.assumed_state)
        self.tx.assert_not_awaited()

    async def test_restore_when_off_and_keep_both_modes(self):
        self.light._color_mode = ColorMode.HS
        self.light._hs_color = (210, 77)
        self.light._brightness = 79
        self.light._color_temp_kelvin = 3100
        extra = self.light.extra_restore_state_data
        self.make_bulb()
        await self.restore("off", extra)
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.light.extra_restore_state_data.as_dict(), extra.as_dict())
        self.tx.assert_not_awaited()

    async def test_invalid_values_and_clamped_kelvin(self):
        self.make_bulb(warm_kelvin=2700, cool_kelvin=5600)
        await self.restore(
            "on",
            RestoredExtraData(
                dict(
                    color_mode="hs",
                    brightness=-20,
                    hs_color=[0, float("nan")],
                    color_temp_kelvin=1900,
                )
            ),
        )
        self.assertEqual(self.light.brightness, 255)
        self.assertEqual(self.light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(self.light.color_temp_kelvin, 2700)
        self.tx.assert_not_awaited()

    async def test_restore_disabled(self):
        self.make_bulb(restore_state=False)
        await self.restore("on", brightness=77)
        self.light.async_get_last_state.assert_not_awaited()
        self.assertFalse(self.light.is_on)
        self.tx.assert_not_awaited()


class SliderTests(BulbTests):
    def setUp(self):
        super().setUp()
        self.device.activity.is_on = True
        self.device.activity.subscribe(self.light._on_activity)

    async def test_multiple_sliders_latest_mode_wins(self):
        await asyncio.gather(
            self.light.async_turn_on(brightness=80),
            self.light.async_turn_on(color_temp_kelvin=4250),
            self.light.async_turn_on(hs_color=(260, 65)),
            self.light.async_turn_on(brightness=204),
        )
        self.assertEqual(self.sent(), [("color", (260, 65, 80)), ("work_mode", 1)])
        self.assertEqual(self.light.brightness, 204)
        self.assertEqual(self.device.counter, 9)
        self.store.async_save.assert_awaited_once()
        self.light.async_write_ha_state.assert_called_once()

    async def test_white_wins_with_brightness(self):
        self.light._color_mode = ColorMode.HS
        await asyncio.gather(
            self.light.async_turn_on(hs_color=(80, 100)),
            self.light.async_turn_on(brightness=128),
            self.light.async_turn_on(color_temp_kelvin=4250),
        )
        self.assertEqual(self.sent(), [("temperature", 500), ("brightness", 505), ("work_mode", 0)])
        self.assertEqual(self.light.color_mode, ColorMode.COLOR_TEMP)

    async def test_explicit_on_and_recovery_barriers(self):
        await asyncio.gather(
            self.light.async_turn_on(brightness=1),
            self.light.async_turn_on(),
            self.light.async_turn_on(brightness=128),
            self.device.async_recover_after_power_loss(),
            self.light.async_turn_on(brightness=255),
        )
        self.assertEqual(
            self.sent(),
            [
                ("brightness", 10),
                ("on", None),
                ("brightness", 505),
                ("bootstrap", None),
                ("on", None),
                # Recovery makes the previous white mode uncertain.
                ("temperature", 1000),
                ("brightness", 1000),
                ("work_mode", 0),
            ],
        )

    async def test_intentional_repeat_after_completion(self):
        for _ in range(2):
            await self.light.async_turn_on(brightness=128)
        self.assertEqual(self.sent(), [("brightness", 505), ("brightness", 505)])

    async def test_many_steps_one_frame(self):
        await asyncio.gather(*(self.light.async_turn_on(brightness=i) for i in range(1, 256)))
        self.assertEqual(self.sent(), [("brightness", 1000)])
        self.assertEqual(self.light.brightness, 255)
        self.assertIsNone(self.light._pending)

    async def test_merge_disabled(self):
        self.make_bulb(slider_window_ms=0)
        self.device.activity.is_on = True
        await asyncio.gather(
            self.light.async_turn_on(brightness=1), self.light.async_turn_on(brightness=255)
        )
        self.assertEqual(self.sent(), [("brightness", 10), ("brightness", 1000)])

    async def test_while_previous_frame_is_running(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def block(*args):
            started.set()
            await release.wait()

        self.tx.side_effect = block
        first = asyncio.create_task(self.light.async_turn_on(brightness=1))
        await asyncio.wait_for(started.wait(), 2)
        pending = [
            asyncio.create_task(self.light.async_turn_on(brightness=i)) for i in (30, 60, 100, 255)
        ]
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, *pending)
        self.assertEqual(self.sent(), [("brightness", 10), ("brightness", 1000)])

    async def test_power_barrier(self):
        await asyncio.gather(
            self.light.async_turn_on(brightness=1),
            self.light.async_turn_off(),
            self.light.async_turn_on(brightness=255),
        )
        self.assertEqual(
            self.sent(), [("brightness", 10), ("off", None), ("on", None), ("brightness", 1000)]
        )

    async def test_timer_barrier(self):
        await asyncio.gather(
            self.light.async_turn_on(brightness=1),
            self.device.async_set_countdown(0),
            self.light.async_turn_on(brightness=255),
        )
        self.assertEqual(self.sent(), [("brightness", 10), ("countdown", 0), ("brightness", 1000)])

    async def test_cancelled_caller_removed(self):
        for cancelled in (0, 1):
            calls = [asyncio.create_task(self.light.async_turn_on(brightness=i)) for i in (1, 255)]
            await asyncio.sleep(0)
            calls[cancelled].cancel()
            result = await asyncio.gather(*calls, return_exceptions=True)
            self.assertIsInstance(result[cancelled], asyncio.CancelledError)
            self.assertIsNone(result[1 - cancelled])
        self.assertEqual(self.sent(), [("brightness", 1000), ("brightness", 10)])

    async def test_cancel_all_before_send(self):
        calls = [asyncio.create_task(self.light.async_turn_on(brightness=i)) for i in (1, 255)]
        await asyncio.sleep(0)
        for task in calls:
            task.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        self.assertIsNone(self.light._pending)
        self.assertFalse(self.device._lock.locked())
        self.tx.assert_not_awaited()
        self.store.async_save.assert_not_awaited()

    async def test_error_reaches_every_caller(self):
        self.tx.side_effect = TimeoutError()
        errors = await asyncio.gather(
            self.light.async_turn_on(brightness=1),
            self.light.async_turn_on(brightness=255),
            return_exceptions=True,
        )
        self.assertTrue(all(isinstance(error, HomeAssistantError) for error in errors))
        self.tx.assert_awaited_once()
        self.assertIsNone(self.light._pending)
        self.assertEqual(self.device.counter, 7)
        self.light.async_write_ha_state.assert_not_called()


class CountdownTests(BulbTests):
    def setUp(self):
        super().setUp()
        self.now = datetime(2025, 1, 1, 12, tzinfo=UTC)
        self.clock = self.enterContext(
            patch(f"{PACKAGE}.countdown.dt_util.utcnow", side_effect=lambda: self.now)
        )
        self.schedule = self.enterContext(
            patch(f"{PACKAGE}.countdown.async_call_later", side_effect=lambda *_: Mock())
        )
        self.number = B509Z2CountdownNumber(self.entry, self.device)
        self.sensor = TimerRemainingSensor(self.device)
        self.cancel = CancelCountdownButton(self.device)
        self.number.async_write_ha_state = Mock()
        self.sensor.async_write_ha_state = Mock()

    async def asyncSetUp(self):
        await self.number.async_added_to_hass()
        await self.sensor.async_added_to_hass()

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.schedule.call_args.args[2](self.now)

    def test_timer_frames(self):
        self.assertEqual(
            protocol._klv("time_sync", 0x12345678), bytes.fromhex("120006006412345678")
        )
        self.assertEqual(protocol._klv("countdown", 86400), bytes.fromhex("07020400015180"))
        self.assertEqual(protocol._klv("countdown", 0), bytes.fromhex("07020400000000"))
        for value in (None, -1, 2**32, 0.5):
            with self.assertRaises(ValueError):
                protocol._klv("time_sync", value)

    async def test_start_and_persist(self):
        await self.number.async_set_native_value(86400)
        end = (self.now + timedelta(days=1)).isoformat()
        self.assertEqual(
            self.sent(), [("time_sync", int(self.now.timestamp())), ("countdown", 86400)]
        )
        self.assertEqual(self.number.native_value, 86400)
        self.assertEqual(self.sensor.native_value, 86400)
        self.assertEqual(self.sensor.extra_state_attributes, {"finishes_at": end})
        self.store.async_save.assert_awaited_once_with(
            {"next_counter": 9, "timer_end": end, "timer_seconds": 86400, "last_command": ANY}
        )
        self.assertEqual(self.schedule.call_args.args[1], 30)
        self.assertEqual(self.number.unique_id, "test_countdown")
        self.assertEqual(self.sensor.device_info, self.number.device_info)
        self.assertEqual(self.cancel.device_info, self.number.device_info)

    async def test_countdown_tick_and_expiry(self):
        await self.restore("on")
        await self.number.async_set_native_value(100)
        self.advance(30)
        self.assertEqual(self.schedule.call_args.args[1], 10)
        self.advance(10)
        self.assertEqual(self.schedule.call_args.args[1], 1)
        self.advance(59)
        self.assertEqual(self.number.native_value, 100)
        self.assertEqual(self.sensor.native_value, 1)
        self.number.async_write_ha_state.assert_called_once()
        self.assertTrue(self.light.is_on)
        self.advance(1)
        self.assertFalse(self.light.is_on)
        self.assertTrue(self.light.assumed_state)
        self.light.async_write_ha_state.assert_called_once()
        self.assertEqual(self.number.native_value, 0)
        self.assertEqual(self.sensor.native_value, 0)
        self.assertIsNone(self.sensor.extra_state_attributes["finishes_at"])
        self.assertTrue(self.device.timer.expired)
        self.assertIsNone(self.device.timer._cancel)
        self.assertEqual(self.tx.await_count, 2)
        self.store.async_delay_save.assert_called_once()
        self.assertEqual(
            self.store.async_delay_save.call_args.args[0](),
            {"next_counter": 9, "last_command": ANY},
        )
        self.assertEqual(self.store.async_save.await_count, 1)

    async def test_replacement_then_cancel(self):
        await self.restore("on")
        await self.number.async_set_native_value(90)
        first = self.device.timer._cancel
        self.advance(30)
        current = self.device.timer._cancel
        await self.number.async_set_native_value(12)
        first.assert_not_called()
        current.assert_called_once()
        self.assertEqual(self.number.native_value, 12)
        self.advance(2)
        self.assertEqual(self.sensor.native_value, 10)
        last = self.device.timer._cancel
        await self.cancel.async_press()
        last.assert_called_once()
        self.assertEqual(self.sensor.native_value, 0)
        self.assertEqual(self.number.native_value, 0)
        self.assertTrue(self.light.is_on)
        self.assertFalse(self.device.timer.expired)
        self.assertEqual(self.sent()[-1], ("countdown", 0))
        self.assertEqual(self.tx.await_count, 5)
        self.store.async_save.assert_awaited_with({"next_counter": 12, "last_command": ANY})

    async def test_cancel_without_local_timer(self):
        await self.number.async_set_native_value(0)
        self.assertEqual(self.sent(), [("countdown", 0)])
        self.schedule.assert_not_called()

    async def test_manual_off_cancels_running_timer(self):
        await self.restore("on")
        await self.number.async_set_native_value(60)
        await self.light.async_turn_off()
        self.assertEqual(self.sent()[-2:], [("off", None), ("countdown", 0)])
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.number.native_value, 0)
        self.assertIsNone(self.device.timer.end)
        self.store.async_save.assert_awaited_with({"next_counter": 11, "last_command": ANY})
        await self.light.async_turn_off()
        self.assertEqual(self.sent()[-1], ("off", None))

    async def test_failed_cancellation_keeps_deadline(self):
        await self.restore("on")
        await self.number.async_set_native_value(40)
        end = self.device.timer.end
        self.tx.side_effect = [None, TimeoutError()]
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_off()
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.device.timer.end, end)
        self.assertEqual(self.store.async_save.await_args.args[0]["timer_end"], end.isoformat())

    async def test_failed_replacement_keeps_timer(self):
        await self.number.async_set_native_value(90)
        end = self.device.timer.end
        self.tx.side_effect = [TimeoutError(), None, TimeoutError()]
        for _ in range(2):
            with self.assertRaises(HomeAssistantError):
                await self.number.async_set_native_value(20)
            self.assertEqual(self.device.timer.end, end)
            self.assertEqual(self.number.native_value, 90)
        self.assertEqual(self.tx.await_count, 5)
        self.assertEqual(self.store.async_save.await_args.args[0]["timer_seconds"], 90)

    async def test_restore_active_without_sending(self):
        end = self.now + timedelta(seconds=4.25)
        self.device.timer.restore(end.isoformat(), 180)
        await self.restore("on", brightness=65)
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.number.native_value, 180)
        self.assertEqual(self.sensor.native_value, 5)
        self.assertEqual(self.schedule.call_args.args[1], 0.25)
        self.advance(0.25)
        self.assertEqual(self.sensor.native_value, 4)
        self.assertEqual(self.schedule.call_args.args[1], 1)
        self.assertEqual(self.device._storage_data()["timer_end"], end.isoformat())
        self.advance(4)
        self.assertFalse(self.light.is_on)
        self.tx.assert_not_awaited()

    async def test_restore_elapsed_without_sending(self):
        end = self.now - timedelta(seconds=1)
        self.device.timer.restore(end.isoformat(), 60)
        await self.restore("on", brightness=122)
        self.assertTrue(self.device.timer.expired)
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.light.brightness, 122)
        self.assertEqual(self.device._storage_data(), {"next_counter": 7})
        self.assertEqual(self.sensor.native_value, 0)
        self.schedule.assert_not_called()
        self.tx.assert_not_awaited()

    def test_invalid_deadline_or_duration(self):
        for timestamp in (
            1,
            None,
            "",
            "not a date",
            "2025-02-31T01:00:00Z",
            self.now.replace(tzinfo=None).isoformat(),
            (self.now + timedelta(days=1, seconds=1)).isoformat(),
        ):
            timer = Countdown(self.hass)
            timer.restore(timestamp)
            self.assertFalse(timer.expired)
            self.assertIsNone(timer.end)
        self.schedule.assert_not_called()
        for duration in (None, -1, False, 2, 86401, "180"):
            timer = Countdown(self.hass)
            timer.restore((self.now + timedelta(seconds=15)).isoformat(), duration)
            self.assertEqual(timer.duration, 15)
            timer.stop()

    async def test_late_correction_shifts_deadline(self):
        def corrected(*args):
            if self.tx.await_count == 2:
                self.now += timedelta(seconds=2)
                self.device._reply_seq += 1
                self.device.counter = 50

        self.tx.side_effect = corrected
        self.device._async_wait_for_reply.side_effect = [False, True, False]
        await self.number.async_set_native_value(30)
        self.assertEqual(self.device.timer.end, self.now + timedelta(seconds=30))
        self.assertEqual(self.sent()[-2:], [("countdown", 30), ("countdown", 30)])
        self.assertEqual(self.device.counter, 51)

    async def test_invalid_request_never_sends(self):
        for value in (-1, 86401):
            with self.assertRaises(ValueError):
                await self.device.async_set_countdown(value)
        self.tx.assert_not_awaited()

    def test_timer_report(self):
        import time

        info = SimpleNamespace(
            time=time.monotonic(),
            rssi=-70,
            address=self.entry.data["mac"],
            source="receiver",
            manufacturer_data={0xD007: b"sample"},
        )
        self.enterContext(patch(f"{PACKAGE}.async_call_later"))
        self.enterContext(patch(f"{PACKAGE}.bluetooth.async_scanner_by_source", return_value=None))
        packet = dict(
            kind="dp_upload", cmd=5, recv_sn=1, dp_id=7, dp_type=2, dp_data=(120).to_bytes(4, "big")
        )
        with patch(f"{PACKAGE}.parse_beacon_packet", return_value=packet):
            self.device._handle_bluetooth_event(info, None)
            self.assertEqual(self.sensor.native_value, 120)
            self.assertEqual(self.number.native_value, 120)
            self.device._handle_bluetooth_event(info, None)
            self.schedule.assert_called_once()
            self.store.async_delay_save.assert_called_once()
            self.assertIn("timer_end", self.store.async_delay_save.call_args.args[0]())
            packet.update(recv_sn=2, dp_data=(86401).to_bytes(4, "big"))
            self.device._handle_bluetooth_event(info, None)
            self.assertEqual(self.sensor.native_value, 120)
            packet.update(recv_sn=3, dp_data=bytes(4))
            self.device._handle_bluetooth_event(info, None)
            self.assertEqual(self.sensor.native_value, 0)
            self.assertEqual(self.number.native_value, 0)
            self.assertNotIn("timer_end", self.store.async_delay_save.call_args.args[0]())
        self.tx.assert_not_awaited()

    async def test_unload_stops_callbacks_and_flushes(self):
        from custom_components.b509z2_ble import async_unload_entry

        self.device.timer.set_seconds(30)
        current = self.device.timer._cancel
        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        with patch(f"{PACKAGE}.ir.async_delete_issue"):
            self.assertTrue(await async_unload_entry(self.hass, self.entry))
        current.assert_called_once()
        self.store.async_save.assert_awaited_once_with(self.device._storage_data())
        self.assertNotIn(self.entry.entry_id, self.hass.data[DOMAIN])
        self.tx.assert_not_awaited()
