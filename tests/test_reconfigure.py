"""Renumbered local adapters, safe retry boundaries and Beacon key reconfiguration."""

import asyncio
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from homeassistant.components import bluetooth
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from test_usability import PACKAGE, BulbTests

from custom_components.b509z2_ble import (
    _async_options_changed,
    config_flow,
    diagnostics,
)
from custom_components.b509z2_ble import protocol as p
from custom_components.b509z2_ble.adapter import AdapterMonitor


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(p, "_management_socket"))
        self.command = self.enterContext(patch.object(p, "_management_command"))
        self.info = bytes([1]) * 6 + bytes(3) + struct.pack("<II", 0x201, 0x201)
        self.other = bytes([2]) * 6 + self.info[6:]
        self.identity = p._controller_id(self.info)
        self.commands = struct.pack("<6H", 4, 0, 0x3D, 0x3F, 0x54, 0x55)
        self.features = struct.pack("<IBBBB", 0x6000, 31, 31, 5, 0)

    def test_sole_controller_and_manual_pin(self):
        self.command.side_effect = [
            struct.pack("<HH", 1, 1),
            self.info,
            self.commands,
            self.features,
        ]
        info = p.probe_adapter(0, True)
        self.assertEqual((info.status, info.selected, info.identity), ("ready", 1, self.identity))
        self.assertNotIn(self.identity, repr(info))
        self.assertEqual([c.args[2] for c in self.command.call_args_list], [3, 4, 2, 0x3D])
        self.command.side_effect = [struct.pack("<HH", 1, 1)]
        self.assertEqual(p.probe_adapter(0, False).status, "adapter_missing")

    def test_same_controller_with_both_indexes_present(self):
        self.command.side_effect = [
            struct.pack("<3H", 2, 0, 1),
            self.other,
            self.info,
            self.commands,
            self.features,
        ]
        info = p.probe_adapter(0, True, self.identity)
        self.assertEqual(info.selected, 1)
        self.assertEqual(info.status, "ready")
        self.assertEqual(self.command.call_args.args[1], 1)

    def test_no_guessing_or_unknown_substitute(self):
        self.command.side_effect = [struct.pack("<3H", 2, 1, 2)]
        self.assertEqual(p.probe_adapter(0, True).status, "adapter_missing")
        self.command.side_effect = [struct.pack("<2H", 1, 1), self.other]
        self.assertEqual(p.probe_adapter(0, True, self.identity).status, "adapter_missing")

    def test_reused_index_rejected_before_slot_change(self):
        self.command.return_value = self.other
        with self.assertRaises(p.ManagementError) as error:
            p.transmit(0, bytes(31), 0.5, self.identity)
        self.assertEqual(error.exception.status, 0x11)
        self.command.assert_called_once()
        self.assertEqual(self.command.call_args.args[2], 4)


class RadioBindingTests(BulbTests):
    async def asyncSetUp(self):
        self.enterContext(patch(f"{PACKAGE}.adapter.async_track_time_interval"))
        self.enterContext(patch(f"{PACKAGE}.ir.async_delete_issue"))
        self.enterContext(patch(f"{PACKAGE}.ir.async_create_issue"))
        self.identity = "a" * 64
        self.radio = self.device.adapter
        self.first = p.AdapterInfo("ready", (0,), True, True, 5, 5, True, 0, self.identity)
        self.second = p.AdapterInfo("ready", (1,), True, True, 5, 5, True, 1, self.identity)
        self.hass.async_add_executor_job.return_value = self.first
        await self.radio.async_attach("test")

    async def test_persisted_binding_and_private_diagnostics(self):
        saved = self.device._storage_data()["adapter_binding"]
        check = AdapterMonitor(self.hass, 0)
        check.restore_binding(saved)
        self.assertEqual(check.identity, self.identity)
        for monitor in (AdapterMonitor(self.hass, 1), AdapterMonitor(self.hass, 0, False)):
            monitor.restore_binding(saved)
            self.assertIsNone(monitor.identity)
        for invalid in (None, {}, {"preferred": 0, "identity": "bad"}):
            monitor = AdapterMonitor(self.hass, 0)
            monitor.restore_binding(invalid)
            self.assertIsNone(monitor.identity)
        self.hass.async_add_executor_job.return_value = self.second
        await self.radio.async_check()
        self.assertEqual(self.radio.name, "hci1")
        self.assertEqual(self.radio.adapter_attributes()["preferred_adapter"], "hci0")
        data = await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertEqual(data["transmitter"]["adapter"], "hci1")
        self.assertNotIn(self.identity, str(data))
        self.assertEqual(self.entry.data["adapter"], 0)
        self.assertEqual(self.device._storage_data()["adapter_binding"], saved)

    async def test_moved_radio_and_pinned_user_share_a_lock(self):
        self.hass.async_add_executor_job.return_value = self.second
        await self.radio.async_check()
        other = AdapterMonitor(self.hass, 1, False)
        self.assertIs(self.radio.lock, other.lock)
        async with other.lock:
            self.assertTrue(self.radio.lock.locked())
        self.radio.detach("test")
        self.assertNotIn((0, True), self.hass.data["b509z2_ble_adapters"])

    async def test_missing_index_retries_only_before_data(self):
        del self.device._async_transmit_frame
        self.hass.async_add_executor_job.side_effect = [
            p.ManagementError(0x54, 0x11),
            self.second,
            True,
        ]
        await self.light.async_turn_on()
        calls = [
            c.args
            for c in self.hass.async_add_executor_job.await_args_list
            if c.args[0] is p.transmit
        ]
        self.assertEqual([args[1] for args in calls], [0, 1])
        self.assertEqual(calls[0][2:], calls[1][2:])
        self.assertEqual(calls[1][-1], self.identity)
        self.assertEqual(self.device.counter, 8)
        self.assertEqual(self.radio.status, "ready")

    async def test_no_second_send_after_uncertain_write(self):
        for error in (p.ManagementError(0x55, 0x11), p.ManagementError(0x54, 0x0C), TimeoutError()):
            self.tx.reset_mock()
            self.tx.side_effect = error
            with self.assertRaises(HomeAssistantError):
                await self.light.async_turn_on()
            self.tx.assert_awaited_once()
            self.assertEqual(self.device.counter, 7)
        self.hass.async_add_executor_job.assert_awaited_once()

    async def test_no_retry_if_no_new_controller(self):
        self.tx.side_effect = p.ManagementError(0x54, 0x11)
        with self.assertRaises(HomeAssistantError) as error:
            await self.light.async_turn_on()
        self.assertEqual(error.exception.translation_key, "adapter_missing")
        self.tx.assert_awaited_once()

    async def test_probe_changes_index_while_waiting_for_lock(self):
        original = self.radio.lock
        async with original:
            task = asyncio.create_task(self.light.async_turn_on())
            await asyncio.sleep(0)
            self.radio.index = 1
            await self.radio.lock.acquire()
        await asyncio.sleep(0)
        self.tx.assert_not_called()
        self.radio.lock.release()
        await task
        self.tx.assert_awaited_once()


class KeyReplacementTests(BulbTests):
    async def asyncSetUp(self):
        self.flow = config_flow.ConfigFlow()
        self.flow.hass = self.hass
        self.hass.async_create_task = asyncio.create_task
        self.flow._get_reconfigure_entry = Mock(return_value=self.entry)
        self.flow.async_update_and_abort = Mock(
            return_value={"type": "abort", "reason": "reconfigure_successful"}
        )
        self.unsubscribe = Mock()
        self.listen = self.enterContext(
            patch.object(bluetooth, "async_register_callback", return_value=self.unsubscribe)
        )
        self.new = "z" * 16
        self.mac = p.normalize_mac(self.entry.data["mac"])

    async def launch(self):
        result = await self.flow.async_step_reconfigure({"beacon_key": self.new})
        self.assertEqual(result["type"], FlowResultType.SHOW_PROGRESS)
        await asyncio.sleep(0)
        self.assertEqual(self.listen.call_args.args[3], bluetooth.BluetoothScanningMode.PASSIVE)

    def reply(self, sequence, mac=None, key=None, age=0):
        sn = sequence.to_bytes(4, "big")
        data = (
            bytes([4])
            + (mac or self.mac)
            + sn
            + p._xxtea_encrypt(sn + bytes([2]) + bytes(11), (key or self.new).encode("ascii"))
        )
        info = SimpleNamespace(time=time.monotonic() - age, manufacturer_data={0xD007: data})
        self.listen.call_args.args[1](info, None)

    async def test_key_masked_and_never_prefilled(self):
        form = await self.flow.async_step_reconfigure()
        field = form["data_schema"].schema["beacon_key"]
        self.assertEqual(field.config["type"], "password")
        self.assertEqual(field.config["autocomplete"], "new-password")
        self.assertNotIn(self.entry.data["beacon_key"], str(form))
        for value in ("", "x" * 15, "x" * 17, "é" * 16):
            state = await self.flow.async_step_reconfigure({"beacon_key": value})
            self.assertEqual(state["errors"], {"beacon_key": "invalid_key"})
        self.listen.assert_not_called()

    async def test_verify_replacement_before_saving(self):
        await self.launch()
        self.reply(1, age=2)
        self.reply(2, key="y" * 16)
        self.reply(3, mac=bytes(6))
        self.reply(4)
        self.reply(4)
        await asyncio.sleep(0)
        self.assertFalse(self.flow._verification.done())
        self.flow.async_update_and_abort.assert_not_called()
        self.reply(5)
        self.assertTrue(await self.flow._verification)
        self.unsubscribe.assert_called_once()
        check = await self.flow.async_step_verify()
        self.assertEqual(check["type"], FlowResultType.SHOW_PROGRESS_DONE)
        await self.flow.async_step_finish_reconfigure()
        self.flow.async_update_and_abort.assert_called_once_with(
            self.entry, data_updates={"beacon_key": self.new}
        )
        self.flow.async_remove()
        self.assertIsNone(self.flow._replacement)
        self.tx.assert_not_called()

    async def test_cancel_keeps_existing_key(self):
        await self.launch()
        self.reply(1)
        pending = self.flow._verification
        self.flow.async_remove()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.unsubscribe.assert_called_once()
        self.flow.async_update_and_abort.assert_not_called()
        self.assertIsNone(self.flow._replacement)
        self.tx.assert_not_called()

    async def test_timeout_preserves_credentials(self):
        timeout = asyncio.timeout(0)
        with patch.object(config_flow.asyncio, "timeout", return_value=timeout):
            await self.launch()
            self.assertFalse(await self.flow._verification)
        result = await self.flow.async_step_finish_reconfigure()
        self.assertEqual(result["reason"], "key_unverified")
        self.unsubscribe.assert_called_once()
        self.flow.async_update_and_abort.assert_not_called()
        self.tx.assert_not_called()

    async def test_missing_receiver_and_legacy_entry(self):
        self.listen.side_effect = RuntimeError()
        await self.flow.async_step_reconfigure({"beacon_key": self.new})
        self.assertFalse(await self.flow._verification)
        self.assertEqual(
            (await self.flow.async_step_finish_reconfigure())["reason"], "key_unverified"
        )
        del self.entry.data["mac"]
        self.assertEqual((await self.flow.async_step_reconfigure())["reason"], "missing_mac")
        self.flow.async_update_and_abort.assert_not_called()

    async def test_reload_only_the_updated_entry(self):
        self.entry.data["beacon_key"] = self.new
        await _async_options_changed(self.hass, self.entry)
        self.hass.config_entries.async_reload.assert_awaited_once_with("test")
        self.assertNotIn(self.new, str(self.device._storage_data()))
