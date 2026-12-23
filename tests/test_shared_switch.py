"""Exercise the shared-switch estimates with a simulated BLE receiver and light."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_usability import PACKAGE, BulbTests

from custom_components.b509z2_ble import config_flow, diagnostics
from custom_components.b509z2_ble.const import DOMAIN
from custom_components.b509z2_ble.sensor import MainsPowerSensor
from custom_components.b509z2_ble.shared_switch import sibling_entry

SIBLING = "light.neighbour"
REGISTRY_ID = "a" * 32


class SiblingSettingsTests(BulbTests):
    async def test_registry_reference_and_clear(self):
        flow = config_flow.OptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        sibling = SimpleNamespace(id=REGISTRY_ID, entity_id=SIBLING)
        with patch.object(config_flow, "sibling_entry", return_value=sibling):
            saved = await flow.async_step_init({"sibling_light": SIBLING})
            self.entry.options = saved["data"]
            self.assertEqual(self.entry.options["sibling_light"], REGISTRY_ID)
            sibling.entity_id = "light.renamed"
            schema = (await flow.async_step_init())["data_schema"]
            field = next(key for key in schema.schema if key == "sibling_light")
            self.assertEqual(field.description["suggested_value"], "light.renamed")
            cleared = await flow.async_step_init({})
            self.assertNotIn("sibling_light", cleared["data"])
        with patch.object(config_flow, "sibling_entry", return_value=None):
            form = await flow.async_step_init({"sibling_light": SIBLING})
            self.assertEqual(form["errors"], {"sibling_light": "invalid_sibling"})

    def test_reject_unsuitable_registry_entries(self):
        registry = Mock()
        with patch(f"{PACKAGE}.shared_switch.er.async_get", return_value=registry):
            for platform in ("group", DOMAIN, "template", "mqtt"):
                entry = SimpleNamespace(domain="light", platform=platform, disabled_by=None)
                registry.async_get.return_value = entry
                if platform == "mqtt":
                    self.assertIs(sibling_entry(self.hass, SIBLING), entry)
                else:
                    self.assertIsNone(sibling_entry(self.hass, SIBLING))
            entry.disabled_by = "user"
            self.assertIsNone(sibling_entry(self.hass, SIBLING))
            entry.disabled_by = None
            entry.domain = "switch"
            self.assertIsNone(sibling_entry(self.hass, SIBLING))
            registry.async_get.return_value = None
            self.assertIsNone(sibling_entry(self.hass, SIBLING))


class MainsFixture(BulbTests):
    async def asyncSetUp(self):
        self.now = 1000
        for name in (PACKAGE, f"{PACKAGE}.shared_switch"):
            self.enterContext(patch(f"{name}.time", monotonic=lambda: self.now))
        self.enterContext(patch(f"{PACKAGE}.async_call_later"))
        self.enterContext(patch(f"{PACKAGE}.bluetooth.async_scanner_by_source", return_value=None))
        self.entry_for = self.enterContext(
            patch(
                f"{PACKAGE}.shared_switch.sibling_entry",
                return_value=SimpleNamespace(entity_id=SIBLING, id=REGISTRY_ID),
            )
        )
        self.track = self.enterContext(
            patch(
                f"{PACKAGE}.shared_switch.async_track_state_change_event",
                side_effect=lambda *_: Mock(),
            )
        )
        self.other = SimpleNamespace(state="off", attributes={})
        self.hass.states.get.return_value = self.other
        await self.start()

    async def start(self, state="off", sibling=REGISTRY_ID):
        self.make_bulb(sibling_light=sibling)
        self.sensor = MainsPowerSensor(self.device)
        self.sensor.async_write_ha_state = Mock()
        await self.sensor.async_added_to_hass()
        await self.restore(state, brightness=62, color_temp_kelvin=3100)

    def sibling(self, when, state):
        self.now = when
        self.other.state = state
        self.track.call_args.args[2](Mock())

    def receive(self, when, sequence, age=0, verified=True, body=b"\x02"):
        self.now = when
        packet = dict(kind="other", cmd=4, payload=body, recv_sn=sequence)
        info = SimpleNamespace(
            time=when - age,
            rssi=-65,
            address=self.entry.data["mac"],
            source="adapter",
            manufacturer_data={0xD007: b"sample"},
        )
        with patch(f"{PACKAGE}.parse_beacon_packet", return_value=packet if verified else None):
            self.device._handle_bluetooth_event(info, None)

    def expire(self, when):
        self.now = when
        self.device._expire_heartbeat(None)

    def assert_passive(self):
        self.tx.assert_not_awaited()
        self.hass.services.async_call.assert_not_called()
        self.assertEqual(self.device.counter, 7)
        self.assertEqual(self.light.brightness, 62)
        self.assertEqual(self.light.color_temp_kelvin, 3100)


class MainsTests(MainsFixture):
    def test_short_cut_despite_stale_sibling_off(self):
        self.receive(1001, 400)
        self.assertEqual(self.sensor.native_value, "likely_on")
        self.assertFalse(self.light.is_on)
        self.receive(1041, 9285)
        self.assertTrue(self.light.is_on)
        self.sibling(1052, "off")
        self.sibling(1073, "off")
        self.receive(1074, 9286)
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.light.extra_state_attributes, {"power_source": "shared_switch"})
        self.assertTrue(self.light.assumed_state)
        self.light.async_write_ha_state.assert_called_once()
        self.assert_passive()

    def test_long_cut_bluetooth_returns_first(self):
        self.receive(1001, 50)
        self.sibling(1069, "unavailable")
        self.assertEqual(self.sensor.native_value, "likely_on")
        self.expire(1092)
        self.assertEqual(self.sensor.native_value, "likely_off")
        self.assertFalse(self.light.is_on)
        self.receive(1198, 40045)
        self.assertEqual(self.sensor.native_value, "likely_on")
        self.assertFalse(self.light.is_on)
        self.sibling(1208, "off")
        self.assertTrue(self.light.is_on)
        self.sibling(1210, "on")
        self.assertTrue(self.light.is_on)
        self.assert_passive()

    async def test_bluetooth_expires_first_sibling_returns_first(self):
        await self.start("on")
        self.receive(1001, 100)
        self.expire(1092)
        self.assertIsNone(self.sensor.native_value)
        self.assertTrue(self.light.is_on)
        self.sibling(1120, "unavailable")
        self.assertEqual(self.sensor.native_value, "likely_off")
        self.assertFalse(self.light.is_on)
        self.sibling(9000, "on")
        self.assertIsNone(self.sensor.native_value)
        self.assertFalse(self.light.is_on)
        self.receive(9020, 10100)
        self.assertTrue(self.light.is_on)
        self.assert_passive()

    async def test_joint_link_failure_preserves_previous_power(self):
        for power in ("off", "on"):
            await self.start(power)
            self.receive(1001, 130)
            self.sibling(1080, "unavailable")
            self.expire(1092)
            self.assertFalse(self.light.is_on)
            self.receive(1261, 144)
            self.sibling(1270, "on")
            self.assertEqual(self.light.is_on, power == "on")
            self.assert_passive()
            self.now = 1000
            self.other.state = "off"

    def test_independent_changes_and_missed_packets(self):
        self.receive(1001, 4)
        self.sibling(1004, "on")
        self.sibling(1006, "off")
        self.sibling(1050, "unavailable")
        self.receive(1070, 7)
        self.sibling(1075, "on")
        self.receive(1090, 8)
        self.expire(1181)
        self.assertIsNone(self.sensor.native_value)
        self.receive(1215, 15)
        self.light.async_write_ha_state.assert_not_called()
        self.assert_passive()

    def test_stale_invalid_and_startup_samples_do_not_arm(self):
        self.receive(1001, 10, age=10)
        self.receive(1002, 11, verified=False)
        self.receive(1020, 12, age=8)
        self.assertIsNone(self.sensor.native_value)
        self.receive(1021, 13, body=b"\x03")
        self.receive(1022, 12001)
        self.receive(1040, 24001, age=10)
        self.receive(1060, 12002)
        self.assertEqual(self.sensor.native_value, "likely_on")
        self.light.async_write_ha_state.assert_not_called()
        self.assert_passive()

    def test_wrap_and_out_of_order(self):
        for when, value in enumerate((0xFFFFFFFE, 0xFFFFFFFE, 1, 0xFFFFFFFD, 2, 3, 8), 1001):
            self.receive(when, value)
        self.light.async_write_ha_state.assert_not_called()
        self.assert_passive()

    def test_no_restart_from_unrelated_old_outages(self):
        self.receive(1001, 20)
        self.expire(1092)
        self.sibling(3800, "unavailable")
        self.assertIsNone(self.sensor.native_value)
        self.sibling(4100, "on")
        self.receive(30000, 2020)
        self.light.async_write_ha_state.assert_not_called()
        self.assert_passive()

    def test_no_initial_unavailable_or_restored_evidence(self):
        self.other.state = "unavailable"
        self.receive(1001, 10)
        self.expire(1092)
        self.assertIsNone(self.sensor.native_value)
        self.other.attributes["restored"] = True
        self.sibling(1093, "off")
        self.receive(1095, 2000)
        self.other.attributes.clear()
        self.receive(1110, 10000)
        self.sibling(1111, "unknown")
        self.receive(1130, 23000)
        self.light.async_write_ha_state.assert_not_called()
        self.assert_passive()

    def pending(self):
        self.receive(1001, 20)
        self.sibling(1065, "unavailable")
        self.expire(1092)
        self.receive(1201, 30000)

    async def test_explicit_off_blocks_pending_restart(self):
        self.pending()
        await self.light.async_turn_off()
        self.sibling(1205, "on")
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.light.extra_state_attributes["power_source"], "command")
        self.assertEqual(self.sent(), [("off", None)])

    def test_power_report_wins(self):
        self.pending()
        self.light._handle_dp_update(1, 1, b"\x00")
        self.sibling(1210, "on")
        self.assertFalse(self.light.is_on)
        self.assertFalse(self.light.assumed_state)
        self.assertEqual(self.light.extra_state_attributes["power_source"], "bulb")
        self.assert_passive()

    def test_expiry_wins_even_when_already_off(self):
        self.pending()
        self.device._timer_expired(True)
        self.sibling(1210, "on")
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.light.extra_state_attributes["power_source"], "timer")
        self.assert_passive()

    def test_delayed_return_is_bounded(self):
        self.pending()
        for when in range(1221, 1510, 20):
            self.receive(when, 30000 + (when - 1201) // 20)
        self.sibling(1510, "on")
        self.assertFalse(self.light.is_on)
        self.assert_passive()

    async def test_no_sibling_means_no_inference(self):
        await self.start(sibling=None)
        self.receive(1001, 1)
        self.receive(1040, 5555)
        self.assertEqual(self.sensor.native_value, "likely_on")
        self.expire(1131)
        self.assertIsNone(self.sensor.native_value)
        self.track.assert_not_called()
        self.assertIsNone(self.light.extra_state_attributes)
        self.light.async_write_ha_state.assert_not_called()
        self.assert_passive()

    async def test_rename_removal_and_unloading(self):
        self.receive(1001, 1)
        original = self.device.mains._unsubscribe
        self.entry_for.return_value.entity_id = "light.renamed"
        self.receive(1020, 2)
        original.assert_called_once()
        self.assertEqual(self.track.call_args.args[1], "light.renamed")
        self.entry_for.return_value = None
        self.expire(1111)
        self.assertIsNone(self.sensor.native_value)
        self.assertFalse(self.light.is_on)
        self.entry_for.return_value = SimpleNamespace(entity_id=SIBLING)
        self.receive(1121, 5555)
        remove = self.device.mains._unsubscribe
        with patch(f"{PACKAGE}.ir.async_delete_issue"):
            self.device.stop_listening()
        remove.assert_called_once()
        self.receive(1140, 9999)
        self.light.async_write_ha_state.assert_not_called()
        self.assert_passive()

    async def test_diagnostics_keep_sibling_private(self):
        self.receive(1001, 1)
        report = str(await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry))
        self.assertNotIn(REGISTRY_ID, report)
        self.assertNotIn(SIBLING, report)
        self.assert_passive()

    async def test_command_then_immediate_switch(self):
        self.receive(1001, 45)
        await self.light.async_turn_off()
        self.receive(1031, 9045)
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.sent(), [("off", None)])
        self.assertEqual(self.light.extra_state_attributes["power_source"], "shared_switch")

    def test_ordinary_heartbeats_over_many_hours(self):
        self.receive(1001, 22)
        self.sibling(1100, "unavailable")
        self.expire(1101)
        self.assertEqual(self.sensor.native_value, "likely_off")
        self.sibling(44200, "on")
        self.receive(44201, 2182)
        self.assertEqual(self.sensor.native_value, "likely_on")
        self.assertFalse(self.light.is_on)
        self.assert_passive()

    def test_old_packets_cannot_reverse_loss(self):
        self.receive(1001, 300)
        self.sibling(1055, "unavailable")
        self.expire(1092)
        self.receive(1100, 300)
        self.receive(1101, 299)
        self.assertEqual(self.sensor.native_value, "likely_off")
        self.receive(1200, 5400)
        self.sibling(1210, "off")
        self.assertTrue(self.light.is_on)
        self.assert_passive()

    async def test_mark_off_while_both_links_down(self):
        await self.start("on")
        self.receive(1001, 1)
        self.sibling(1055, "unavailable")
        self.expire(1092)
        await self.device.async_mark_power(False)
        self.sibling(1100, "on")
        self.receive(1120, 10001)
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.light.extra_state_attributes["power_source"], "manual")
        self.assert_passive()
