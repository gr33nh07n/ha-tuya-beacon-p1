"""Simulate both transmitters, negotiated services and ambiguous radio results."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aioesphomeapi import (
    ZERO_NOISE_PSK,
    APIConnectionError,
    ExecuteServiceResponse,
    SupportsResponseType,
    UserService,
    UserServiceArg,
    UserServiceArgType,
)
from homeassistant.exceptions import HomeAssistantError
from test_usability import PACKAGE, BulbTests

from custom_components.b509z2_ble import config_flow, diagnostics, esphome, protocol
from custom_components.b509z2_ble.settings import Settings


def action(response=SupportsResponseType.STATUS, name=esphome.ACTION, args=None):
    return UserService(
        key=42,
        name=name,
        supports_response=response,
        args=args
        if args is not None
        else [
            UserServiceArg(name="frame", type=UserServiceArgType.STRING),
            UserServiceArg(name="duration_ms", type=UserServiceArgType.INT),
        ],
    )


class TransmitterTests(BulbTests):
    def setUp(self):
        super().setUp()
        self.client = SimpleNamespace(
            noise_psk="private test credential",
            is_connected=True,
            execute_service=AsyncMock(return_value=ExecuteServiceResponse(success=True)),
        )
        self.send = self.client.execute_service
        self.service = action()
        self.runtime = SimpleNamespace(
            available=True, client=self.client, services={42: self.service}
        )
        self.node = SimpleNamespace(
            domain="esphome",
            entry_id="node-id",
            title="Private name",
            runtime_data=self.runtime,
        )
        self.entries = {self.entry.entry_id: self.entry, self.node.entry_id: self.node}
        self.hass.config_entries.async_get_entry.side_effect = self.entries.get
        self.local = self.hass.async_add_executor_job
        self.ready = protocol.AdapterInfo("ready", (0,), True, True, 5, 5, True)
        self.local.return_value = self.ready
        self.enterContext(patch(f"{PACKAGE}.adapter.async_track_time_interval"))
        self.create = self.enterContext(patch(f"{PACKAGE}.ir.async_create_issue"))
        self.delete = self.enterContext(patch(f"{PACKAGE}.ir.async_delete_issue"))

    async def attach(self, mode="esphome", **options):
        self.make_bulb(transport=mode, esphome_entry=self.node.entry_id, **options)
        del self.device._async_transmit_frame
        self.monitor = self.device.adapter
        await self.monitor.async_attach(self.entry.entry_id)

    async def test_no_bluez_even_when_no_local_permissions(self):
        self.local.side_effect = AssertionError("unexpected BlueZ access")
        await self.attach(advertising_ms=320)
        await self.light.async_turn_on()
        expected = protocol.build_advertising_data(
            self.entry.data["beacon_key"],
            self.device._prefix,
            7,
            "on",
            adv_name=self.device._adv_name,
        )
        self.send.assert_awaited_once_with(
            self.service,
            {"frame": expected.hex(), "duration_ms": 320},
            return_response=False,
            timeout=esphome.RESPONSE_TIMEOUT,
        )
        self.assertEqual(len(expected), 31)
        self.assertEqual(self.device.counter, 8)
        self.assertEqual(self.monitor.health_attributes()["last_transmitter"], "ESPHome")
        self.assertEqual(self.monitor.status, "ready")
        self.assertTrue(self.light.is_on)
        self.create.assert_not_called()
        report = await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertNotIn("free_slots", report["transmitter"])
        for private in (
            "node-id",
            "Private name",
            "credential",
            self.entry.data["beacon_key"],
            expected.hex(),
        ):
            self.assertNotIn(private, json.dumps(report))
        self.local.assert_not_called()

    async def test_recovery_and_timer_share_one_counter(self):
        await self.attach()
        await self.device.async_recover_after_power_loss()
        await self.device.async_set_countdown(0)
        self.assertEqual(
            [call.args[1]["duration_ms"] for call in self.send.await_args_list], [600, 500, 500]
        )
        self.assertEqual(self.device.counter, 10)
        self.local.assert_not_called()

    async def test_offline_issue_clears_on_reconnect(self):
        self.runtime.available = False
        await self.attach()
        self.create.assert_not_called()
        await self.monitor.async_check()
        self.assertEqual(self.create.call_args.kwargs["translation_key"], "esphome_offline")
        with self.assertRaises(esphome.ESPHomeError):
            await self.light.async_turn_on()
        self.assertEqual(self.device.counter, 7)
        self.send.assert_not_called()
        self.runtime.available = True
        await self.monitor.async_check()
        self.delete.assert_called_once()
        self.assertEqual(self.monitor.status, "ready")
        self.local.assert_not_called()

    async def test_no_unencrypted_or_provisioning_session(self):
        await self.attach()
        for key in (None, "", ZERO_NOISE_PSK):
            self.client.noise_psk = key
            with self.assertRaises(esphome.ESPHomeError) as error:
                await self.light.async_turn_on()
            self.assertEqual(error.exception.reason, "esphome_insecure")
        self.send.assert_not_called()
        self.local.assert_not_called()
        self.assertEqual(self.device.counter, 7)

    async def test_no_plain_proxy_or_incompatible_action(self):
        await self.attach()
        for other in (
            None,
            action(response=SupportsResponseType.NONE),
            action(name="other_send"),
            action(args=[]),
            action(args=list(reversed(self.service.args))),
        ):
            self.runtime.services = {42: other} if other else {}
            with self.assertRaises(esphome.ESPHomeError) as error:
                await self.light.async_turn_on()
            self.assertEqual(error.exception.reason, "esphome_incompatible")
        self.send.assert_not_called()
        self.local.assert_not_called()

    async def test_do_not_follow_replaced_entry_even_if_name_matches(self):
        await self.attach()
        self.entries["replacement"] = self.entries.pop("node-id")
        with self.assertRaises(esphome.ESPHomeError):
            await self.light.async_turn_on()
        self.send.assert_not_called()

    async def test_only_safe_refusals_fall_back(self):
        await self.attach("esphome_first")
        self.local.reset_mock()
        self.local.return_value = True
        for code in ("p1_busy", "p1_unavailable"):
            self.send.return_value = ExecuteServiceResponse(success=False, error_message=code)
            await self.light.async_turn_on()
            self.assertEqual(
                self.local.await_args.args[2].hex(), self.send.await_args.args[1]["frame"]
            )
            self.assertEqual(self.monitor.status, "backup_active")
            self.assertEqual(self.monitor.name, "hci0")
        self.assertEqual(self.device.counter, 9)
        self.assertEqual(self.local.await_count, 2)
        self.client.is_connected = False
        await self.light.async_turn_off()
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual(self.local.await_count, 3)
        self.client.is_connected = True
        self.send.return_value = ExecuteServiceResponse(success=True)
        await self.light.async_turn_on()
        self.assertEqual(self.monitor.last_transmitter, "ESPHome")
        self.assertEqual(self.monitor.status, "ready")
        self.assertEqual(self.local.await_count, 3)

    async def test_no_fallback_after_allowlist_rejection(self):
        await self.attach("esphome_first")
        self.local.reset_mock()
        self.send.return_value = ExecuteServiceResponse(success=False, error_message="p1_invalid")
        with self.assertRaises(esphome.ESPHomeError) as error:
            await self.light.async_turn_on()
        self.assertEqual(error.exception.reason, "esphome_rejected")
        self.assertEqual(self.device.counter, 7)
        self.assertFalse(self.light.is_on)
        self.local.assert_not_called()

    async def test_never_replay_or_reuse_an_ambiguous_write(self):
        await self.attach("esphome_first")
        self.local.reset_mock()
        self.device.counter = 0xFFFFFF
        self.send.side_effect = [
            TimeoutError(),
            APIConnectionError("private error"),
            None,
            ExecuteServiceResponse(success=False, error_message="p1_uncertain"),
            ExecuteServiceResponse(success=False, error_message="unexpected private error"),
        ]
        for counter in range(5):
            with self.assertRaises(esphome.ESPHomeError) as error:
                await self.light.async_turn_on()
            self.assertEqual(error.exception.reason, "esphome_uncertain")
            self.assertEqual(self.monitor.status, "esphome_uncertain")
            self.assertEqual(self.device.counter, counter)
            self.assertEqual(self.store.async_save.await_args.args[0]["next_counter"], counter)
            self.assertFalse(self.light.is_on)
            self.assertEqual(error.exception.translation_key, "esphome_uncertain")
            self.assertFalse(error.exception.translation_placeholders)
            self.assertNotIn("private error", json.dumps(self.monitor.health_attributes()))
        self.local.assert_not_called()

    async def test_delayed_counter_correction_wins(self):
        await self.attach()

        async def wait(*_):
            if self.send.await_count == 1:
                self.device._reply_seq += 1
                self.device.counter = 0
                return True
            return False

        self.device._async_wait_for_reply.side_effect = wait
        await self.light.async_turn_on()
        self.assertEqual(self.send.await_count, 2)
        self.assertEqual(self.device.counter, 1)
        expected = protocol.build_advertising_data(
            self.entry.data["beacon_key"],
            self.device._prefix,
            0,
            "on",
            adv_name=self.device._adv_name,
        )
        self.assertEqual(self.send.await_args.args[1]["frame"], expected.hex())

    async def test_backup_reconnect_before_next_probe(self):
        self.runtime.available = False
        self.local.return_value = protocol.AdapterInfo("permission_denied")
        await self.attach("bluez_first")
        self.local.reset_mock()
        self.runtime.available = True
        self.local.side_effect = PermissionError()
        await self.light.async_turn_on()
        self.local.assert_not_called()
        self.send.assert_awaited_once()
        self.assertEqual(self.monitor.status, "backup_active")
        self.assertEqual(self.device.counter, 8)

    async def test_timeout_deadline_with_a_stalled_client(self):
        await self.attach("esphome_first")
        self.local.reset_mock()

        async def stalled(*args, **kwargs):
            await asyncio.Event().wait()

        self.send.side_effect = stalled
        with (
            patch.object(esphome, "RESPONSE_TIMEOUT", 0.01),
            self.assertRaises(esphome.ESPHomeError) as error,
        ):
            await asyncio.wait_for(self.light.async_turn_on(), 1)
        self.assertEqual(error.exception.reason, "esphome_uncertain")
        self.local.assert_not_called()
        self.assertEqual(self.device.counter, 8)
        self.send.side_effect = None
        await self.light.async_turn_on()
        self.assertEqual(self.device.counter, 9)
        self.assertEqual(self.monitor.status, "ready")

    async def test_real_counter_correction_during_lost_confirmation(self):
        await self.attach("esphome_first")
        self.local.reset_mock()

        def reply_then_drop(*args, **kwargs):
            self.device._reply_seq += 1
            self.device.counter = 42
            raise TimeoutError

        self.send.side_effect = reply_then_drop
        with self.assertRaises(esphome.ESPHomeError):
            await self.light.async_turn_on()
        self.assertEqual(self.device.counter, 42)
        self.assertEqual(self.store.async_save.await_args.args[0]["next_counter"], 42)
        self.local.assert_not_called()

    async def test_local_preferred_missing_adapter(self):
        self.local.return_value = protocol.AdapterInfo("adapter_missing", ())
        await self.attach("bluez_first")
        self.local.reset_mock()
        await self.light.async_turn_on()
        self.local.assert_not_called()
        self.send.assert_awaited_once()
        self.assertEqual(self.monitor.last_transmitter, "ESPHome")
        self.assertEqual(self.monitor.status, "backup_active")

    async def test_local_rejected_before_data_can_use_backup(self):
        await self.attach("bluez_first")
        self.local.side_effect = protocol.ManagementError(protocol.MGMT_OP_READ_ADV_FEATURES, 0x0A)
        await self.light.async_turn_on()
        self.send.assert_awaited_once()
        self.assertEqual(self.local.await_args.args[2].hex(), self.send.await_args.args[1]["frame"])
        self.assertEqual(self.device.counter, 8)

    async def test_local_data_failure_never_uses_backup(self):
        await self.attach("bluez_first")
        self.local.side_effect = protocol.ManagementError(protocol.MGMT_OP_ADD_EXT_ADV_DATA, 0x11)
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_on()
        self.send.assert_not_called()

    async def test_cancel_and_reject_never_falls_back(self):
        await self.attach("esphome_first")
        self.local.reset_mock()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def reject(*args, **kwargs):
            entered.set()
            await finish.wait()
            return ExecuteServiceResponse(success=False, error_message="p1_unavailable")

        self.send.side_effect = reject
        task = asyncio.create_task(self.light.async_turn_on())
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.local.assert_not_called()
        self.assertEqual(self.device.counter, 8)

    async def test_shared_node_serialises_bulbs_with_different_modes(self):
        await self.attach("esphome_first")
        first = self.light
        await self.attach("esphome")
        entered, finish = asyncio.Event(), asyncio.Event()

        async def pause(*args, **kwargs):
            entered.set()
            await finish.wait()
            return ExecuteServiceResponse(success=True)

        self.send.side_effect = pause
        one = asyncio.create_task(first.async_turn_on())
        await asyncio.wait_for(entered.wait(), 1)
        two = asyncio.create_task(self.light.async_turn_on())
        await asyncio.sleep(0.02)
        self.assertEqual(self.send.await_count, 1)
        finish.set()
        await asyncio.gather(one, two)
        self.assertEqual(self.send.await_count, 2)

    async def test_options_require_compatible_node_and_preserve_saved_offline(self):
        flow = config_flow.OptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        self.local.return_value = ()
        result = await flow.async_step_init({"transport": "esphome"})
        self.assertEqual(result["errors"]["esphome_entry"], "select_esphome")
        values = {"transport": "esphome", "esphome_entry": "node-id"}
        self.runtime.available = False
        result = await flow.async_step_init(values)
        self.assertEqual(result["errors"]["esphome_entry"], "esphome_offline")
        self.runtime.available = True
        result = await flow.async_step_init(values)
        self.entry.options = result["data"]
        self.assertEqual(Settings.from_entry(self.entry).esphome_entry, "node-id")
        self.runtime.available = False
        result = await flow.async_step_init({**values, "night_limit": 12})
        self.assertEqual(result["data"]["night_limit"], 12)
        result = await flow.async_step_init({**values, "transport": "bluez"})
        self.assertNotIn("esphome_entry", result["data"])
