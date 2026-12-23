"""Regression tests using Home Assistant classes and a simulated adapter."""

import asyncio
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

from homeassistant.components.light import ColorMode
from homeassistant.exceptions import HomeAssistantError

from custom_components.b509z2_ble import B509Z2Device
from custom_components.b509z2_ble import protocol as p
from custom_components.b509z2_ble.light import B509Z2Light


class RadioTests(unittest.TestCase):
    def setUp(self):
        self.socket = self.enterContext(patch.object(p.socket, "socket"))
        self.sleep = self.enterContext(patch.object(p.time, "sleep"))
        self.command = self.enterContext(patch.object(p, "_management_command"))
        self.features = struct.pack("<IBBBBB", 0x6000, 31, 31, 3, 1, 3)

    def test_failed_data_releases_only_confirmed_slot(self):
        self.command.side_effect = [self.features, b"\x02", TimeoutError(), b"\x02"]
        with self.assertRaises(TimeoutError):
            p.transmit(0, bytes(31), 0.5)
        calls = self.command.call_args_list
        self.assertEqual([c.args[2] for c in calls], [0x3D, 0x54, 0x55, 0x3F])
        self.assertEqual(struct.unpack_from("<BIHH", calls[1].args[3]), (2, 0x6000, 0, 5))
        self.assertEqual(calls[-1].args[3], b"\x02")

    def test_cleanup_failure_is_reported_after_successful_data(self):
        self.command.side_effect = [self.features, b"\x02", b"\x02", TimeoutError()]
        with self.assertLogs(p.__name__, level="WARNING"):
            self.assertFalse(p.transmit(0, bytes(31), 0.5))
        self.assertEqual(self.command.call_args.args[2:], (0x3F, b"\x02"))

    def test_full_adapter(self):
        self.command.return_value = bytes([0, 0, 0, 0, 31, 31, 1, 1, 1])
        with self.assertRaises(RuntimeError):
            p.transmit(0, bytes(31), 0.5)
        self.command.assert_called_once()

    def test_missing_adapter_never_retries(self):
        self.command.side_effect = [self.features, p.ManagementError(0x54, 0x11)]
        with self.assertRaises(p.ManagementError):
            p.transmit(0, bytes(31), 0.5)
        self.assertEqual(self.command.call_count, 2)

    def test_interval_fallback(self):
        self.command.side_effect = [
            self.features,
            p.ManagementError(0x54, 0x0D),
            b"\x02",
            b"\x02",
            b"\x02",
        ]
        p.transmit(0, bytes(31), 0.5)
        self.sleep.assert_called_once_with(1.6)
        self.assertEqual(
            struct.unpack_from("<BI", self.command.call_args_list[2].args[3]), (2, 0x2000)
        )


class ActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        hass = Mock(data={})
        entry = SimpleNamespace(
            entry_id="test",
            title="Test",
            data={"adapter": 0, "mac": "AA:BB:CC:DD:EE:FF", "beacon_key": "x" * 16},
        )
        self.enterContext(patch("custom_components.b509z2_ble.async_call_later"))
        self.enterContext(
            patch(
                "custom_components.b509z2_ble.bluetooth.async_scanner_by_source", return_value=None
            )
        )
        self.device = B509Z2Device(hass, entry, AsyncMock(), 10)
        self.light = B509Z2Light(entry, self.device)
        self.light.async_write_ha_state = Mock()
        self.device.activity.subscribe(self.light._on_activity)
        self.tx = self.device._async_transmit_frame = AsyncMock()

    def reply(self):
        packet = dict(kind="sn_reply", recv_sn=self.device._reply_seq, bulb_sn=0xFFFFFF)
        with patch("custom_components.b509z2_ble.parse_beacon_packet", return_value=packet):
            self.device._handle_bluetooth_event(
                SimpleNamespace(
                    address="AA:BB:CC:DD:EE:FF",
                    source="11:22:33:44:55:66",
                    manufacturer_data={0xD007: b"x"},
                    rssi=-61,
                    time=time.monotonic(),
                ),
                None,
            )

    async def test_delayed_reply_wrap(self):
        asyncio.get_running_loop().call_later(0.02, self.reply)
        await self.light.async_turn_on()
        self.assertEqual([c.args[1] for c in self.tx.await_args_list], [10, 0])
        self.device.store.async_save.assert_awaited_once_with(
            {"next_counter": 1, "last_command": ANY}
        )

    async def test_repeat_correction(self):
        self.tx.side_effect = lambda *args: self.reply()
        with self.assertRaises(HomeAssistantError) as error:
            await self.light.async_turn_on()
        self.assertEqual(error.exception.translation_key, "sync_failed")
        self.assertEqual(self.tx.await_count, 2)
        self.assertFalse(self.light.is_on)

    async def test_partial_failure(self):
        self.tx.side_effect = [None, p.ManagementError(0x54, 0x11)]
        with self.assertRaises(HomeAssistantError) as error:
            await self.light.async_turn_on(brightness=1)
        self.assertEqual(error.exception.translation_key, "adapter_missing")
        self.assertFalse(self.light.is_on)
        self.device.store.async_save.assert_awaited_once_with({"next_counter": 11})

    async def test_complete_action_order(self):
        await asyncio.gather(self.light.async_turn_on(brightness=1), self.light.async_turn_off())
        self.assertEqual(
            [c.args[2:4] for c in self.tx.await_args_list],
            [("on", None), ("brightness", 10), ("off", None)],
        )
        self.assertFalse(self.light.is_on)

    async def test_cancel_during_wait(self):
        task = asyncio.create_task(self.light.async_turn_on())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.device.store.async_save.assert_awaited_once_with({"next_counter": 11})

    async def test_preload_colour_before_switching(self):
        self.device.activity.is_on = True
        await self.light.async_turn_on(hs_color=(210, 80), brightness=153)
        self.assertEqual(
            [c.args[2:4] for c in self.tx.await_args_list],
            [("color", (210, 80, 60)), ("work_mode", 1)],
        )
        self.light.async_write_ha_state.assert_called_once()

    async def test_preload_white_before_switching(self):
        self.device.activity.is_on = True
        self.light._color_mode = ColorMode.HS
        await self.light.async_turn_on(color_temp_kelvin=4250, brightness=128)
        self.assertEqual(
            [c.args[2:4] for c in self.tx.await_args_list],
            [("temperature", 500), ("brightness", 505), ("work_mode", 0)],
        )
        self.assertEqual(self.light.color_mode, ColorMode.COLOR_TEMP)

    async def test_no_switch_within_colour(self):
        self.device.activity.is_on = True
        self.light._color_mode = ColorMode.HS
        await self.light.async_turn_on(hs_color=(120, 100))
        self.assertEqual(
            [c.args[2:4] for c in self.tx.await_args_list], [("color", (120, 100, 100))]
        )

    async def test_failed_preload_leaves_mode_unchanged(self):
        self.device.activity.is_on = True
        self.tx.side_effect = TimeoutError()
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_on(hs_color=(120, 100))
        self.assertEqual(self.tx.await_args.args[2], "color")
        self.assertEqual(self.light.color_mode, ColorMode.COLOR_TEMP)
        self.light.async_write_ha_state.assert_not_called()
