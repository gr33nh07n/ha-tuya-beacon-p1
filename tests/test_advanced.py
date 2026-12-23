"""Advanced lighting controls using Home Assistant entities and a simulated radio."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.components.light import ColorMode, LightEntityFeature
from homeassistant.exceptions import HomeAssistantError
from test_shared_switch import REGISTRY_ID, MainsFixture
from test_usability import PACKAGE, BulbTests

from custom_components.b509z2_ble import async_unload_entry, config_flow
from custom_components.b509z2_ble.button import FavouriteButton
from custom_components.b509z2_ble.settings import Settings
from custom_components.b509z2_ble.switch import NightModeSwitch
from custom_components.b509z2_ble.transition import MAX_STEPS, Appearance


class AdvancedOptionsTests(BulbTests):
    def flow(self):
        flow = config_flow.OptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        return flow

    async def test_previous_options_unchanged_until_save(self):
        self.make_bulb(adapter=2, warm_kelvin=2800, cool_kelvin=5500, advertising_ms=350)
        old = self.entry.options.copy()
        flow = self.flow()
        form = await flow.async_step_init()
        self.assertEqual(self.entry.options, old)
        result = await flow.async_step_init(form["data_schema"]({}))
        self.entry.options = result["data"]
        self.assertEqual(self.device.settings, Settings.from_entry(self.entry))
        self.assertNotIn("beacon_key", self.entry.options)

    async def test_advanced_limits_and_required_evidence(self):
        flow = self.flow()
        form = await flow.async_step_init()
        for values in [
            {"night_limit": 0},
            {"night_limit": 101},
            {"night_kelvin": 999},
            {"transition_seconds": -1},
            {"transition_seconds": 301},
            {"power_return": "invalid"},
            {"favourite_2": {"brightness": 101}},
            {"favourite_1": {"rgb": [0, 256, 0]}},
            {"favourite_4": {"mode": "invalid"}},
        ]:
            with self.subTest(values=values), self.assertRaises(config_flow.vol.Invalid):
                form["data_schema"](values)
        for values, reason in [
            ({"reapply_settings": True}, "need_sibling"),
            ({"night_limit": 3.2}, "whole_number"),
            ({"favourite_3": {"kelvin": 3100.5}}, "whole_number"),
            ({"favourite_1": {"mode": "colour", "rgb": [0, 0, 0]}}, "black_colour"),
        ]:
            result = await flow.async_step_init(values)
            self.assertIn(reason, result["errors"].values())

    async def test_favourite_options_round_trip(self):
        flow = self.flow()
        values = {"mode": "colour", "brightness": 48, "rgb": [0, 255, 0], "kelvin": 3000}
        result = await flow.async_step_init({"favourite_1": values, "auto_adapter": False})
        self.entry.options = result["data"]
        current = Settings.from_entry(self.entry)
        self.assertFalse(current.auto_adapter)
        self.assertEqual(current.favourites[0].target(), dict(hs_color=(120, 100), brightness=122))
        form = await flow.async_step_init()
        self.assertEqual(form["data_schema"]({})["favourite_1"], values)
        self.assertEqual(len(current.favourites), 4)

    async def test_translated_advanced_controls(self):
        root = Path(config_flow.__file__).parent
        for lang in ("en", "it"):
            data = json.loads((root / "translations" / f"{lang}.json").read_text())
            self.assertEqual(
                set(data["selector"]["power_return"]["options"]),
                {"previous", "unknown", "assume_off", "assume_on"},
            )
            self.assertEqual(
                set(data["selector"]["favourite_mode"]["options"]), {"white", "colour"}
            )
            self.assertIn("{number}", data["entity"]["button"]["favourite"]["name"])
            self.assertTrue(data["entity"]["switch"]["night_mode"]["name"])
            self.assertIn("verify_key", data["config"]["progress"])
            self.assertIn("key_unverified", data["config"]["abort"])


class PowerBehaviourTests(MainsFixture):
    async def prepare(self, behaviour, state, *, reapply=False, **attributes):
        self.other.state = "off"
        self.make_bulb(sibling_light=REGISTRY_ID, power_return=behaviour, reapply_settings=reapply)
        self.pending = []
        self.entry.async_create_task = lambda hass, coro, *a, **kw: self.pending.append(coro)
        self.light.hass = self.hass
        await self.restore(state, **attributes)
        self.receive(self.now + 1, 100)

    async def test_restart_policies_after_short_and_long_cuts(self):
        for long in (False, True):
            for prior in ("on", "off", "unknown"):
                for behaviour, result in [
                    ("assume_on", True),
                    ("assume_off", False),
                    ("unknown", None),
                    ("previous", {"on": True, "off": False, "unknown": None}[prior]),
                ]:
                    with self.subTest(long=long, prior=prior, behaviour=behaviour):
                        await self.prepare(behaviour, prior, brightness=62, color_temp_kelvin=3100)
                        if long:
                            self.sibling(self.now + 40, "unavailable")
                            self.expire(self.now + 51)
                            self.assertFalse(self.light.is_on)
                        self.receive(self.now + 30, 9000)
                        if long:
                            self.sibling(self.now + 10, "on")
                        self.assertIs(self.light.is_on, result)
                        if result is None:
                            self.assertIsNone(self.light.state)
                        self.assertEqual(self.device.mains.cycles_today, 1)
                        self.assertFalse(self.pending)
                        self.assert_passive()

    async def test_link_outage_never_reapplies(self):
        await self.prepare("assume_off", "on", reapply=True, brightness=80)
        self.sibling(1040, "unavailable")
        self.expire(1092)
        self.receive(1110, 104)
        self.sibling(1130, "on")
        self.assertTrue(self.light.is_on)
        self.assertEqual(self.device.activity.source, "previous")
        self.assertFalse(self.pending)
        self.tx.assert_not_called()

    async def test_reapply_waits_for_sibling_and_runs_once(self):
        await self.prepare(
            "previous", "on", reapply=True, brightness=102, hs_color=[240, 75], color_mode="hs"
        )
        self.sibling(1050, "unavailable")
        self.expire(1092)
        self.receive(1150, 12000)
        self.assertFalse(self.pending)
        self.sibling(1160, "off")
        self.receive(1170, 12001)
        self.assertEqual(len(self.pending), 1)
        await self.pending.pop()
        self.assertEqual(self.sent(), [("color", (240, 75, 40)), ("work_mode", 1)])
        self.assertEqual(self.device.activity.source, "reapplied")
        self.assertEqual(self.device.activity.command, "reapply")
        self.sibling(1172, "on")
        self.receive(1190, 12002)
        self.assertFalse(self.pending)

    async def test_white_reapply_after_short_cut(self):
        await self.prepare("assume_on", "off", reapply=True, brightness=128, color_temp_kelvin=4250)
        self.receive(1040, 8000)
        await self.pending.pop()
        self.assertEqual(self.sent(), [("temperature", 500), ("brightness", 505), ("work_mode", 0)])

    async def test_reapply_never_forces_off_or_unknown_on(self):
        for behaviour, state in [("assume_off", "on"), ("previous", "off"), ("unknown", "on")]:
            await self.prepare(behaviour, state, reapply=True, brightness=100)
            self.receive(self.now + 40, 9000)
            self.assertFalse(self.pending)
            self.tx.assert_not_called()
        await self.prepare("assume_on", "off", reapply=True)
        self.receive(self.now + 40, 8000)
        self.assertFalse(self.pending)

    async def test_manual_action_supersedes_reapply(self):
        await self.prepare("assume_on", "on", reapply=True, brightness=160)
        self.receive(1040, 14000)
        await self.device.async_mark_power(False)
        await self.pending.pop()
        self.assertFalse(self.light.is_on)
        self.tx.assert_not_called()

    async def test_stale_reapply_is_discarded(self):
        await self.prepare("assume_on", "on", reapply=True, brightness=160)
        self.receive(1040, 14000)
        self.expire(1131)
        await self.pending.pop()
        self.tx.assert_not_called()

    async def test_reapply_loses_sibling_mid_action(self):
        await self.prepare("assume_on", "on", reapply=True, brightness=100, color_temp_kelvin=2700)
        self.receive(1050, 24000)
        watchers = len(self.device.mains._listeners)
        self.tx.side_effect = lambda *_: self.sibling(1051, "unavailable")
        await self.pending.pop()
        self.tx.assert_awaited_once()
        self.assertEqual(self.device.counter, 8)
        self.assertEqual(len(self.device.mains._listeners), watchers)
        self.assertIsNone(self.device.activity.command)
        self.assertEqual(self.device.activity.source, "shared_switch")

    async def test_newer_command_wins_mid_reapply(self):
        await self.prepare("assume_on", "on", reapply=True, brightness=100, color_temp_kelvin=2700)
        self.receive(1050, 24000)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pause(*args):
            entered.set()
            await release.wait()

        self.tx.side_effect = pause
        applying = asyncio.create_task(self.pending.pop())
        await asyncio.wait_for(entered.wait(), 1)
        off = asyncio.create_task(self.light.async_turn_off())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(applying, off), 1)
        self.assertEqual([name for name, _ in self.sent()], ["temperature", "off"])
        self.assertEqual(self.device.activity.command, "turn_off")
        self.assertFalse(self.light.is_on)

    async def test_new_cut_aborts_existing_reapply(self):
        await self.prepare("assume_on", "on", reapply=True, brightness=100, color_temp_kelvin=2700)
        self.receive(1050, 24000)

        def power_lost(*args):
            self.sibling(1100, "unavailable")
            self.expire(1141)

        self.tx.side_effect = power_lost
        await self.pending.pop()
        self.tx.assert_awaited_once()
        self.assertEqual(self.device.mains.state, "likely_off")
        self.assertFalse(self.light.is_on)
        self.assertIsNone(self.device.activity.command)

    async def test_reapply_failure_keeps_last_command(self):
        await self.prepare("assume_on", "on", reapply=True, brightness=160)
        self.device.activity.command = "brightness"
        self.receive(1040, 14000)
        self.tx.side_effect = TimeoutError()
        with self.assertLogs(f"{PACKAGE}.light", level="WARNING"):
            await self.pending.pop()
        self.assertEqual(self.device.activity.source, "shared_switch")
        self.assertEqual(self.device.activity.command, "brightness")

    async def test_night_limit_applies_to_recovery(self):
        await self.prepare(
            "assume_on", "on", reapply=True, brightness=160, hs_color=[240, 77], color_mode="hs"
        )
        self.device.activity.night_mode = True
        self.receive(1040, 14000)
        await self.pending.pop()
        self.assertEqual(self.sent(), [("brightness", 154), ("temperature", 44), ("work_mode", 0)])
        self.assertEqual(self.light.brightness, 38)
        self.assertEqual(self.light.color_temp_kelvin, 2200)

    async def test_unknown_through_reload_and_correction(self):
        await self.prepare("unknown", "on", brightness=90, color_temp_kelvin=2600)
        self.receive(1040, 14000)
        self.assertIsNone(self.light.is_on)
        old = self.light.extra_restore_state_data
        self.make_bulb(sibling_light=REGISTRY_ID, power_return="unknown")
        await self.restore("unknown", old)
        self.assertIsNone(self.light.is_on)
        self.assertEqual(self.light.brightness, 90)
        await self.device.async_mark_power(True)
        self.assertTrue(self.light.is_on)
        self.tx.assert_not_called()


class NightAndFavouriteTests(BulbTests):
    async def asyncSetUp(self):
        self.make_bulb(slider_window_ms=0, night_limit=20, night_kelvin=2450)
        self.night = NightModeSwitch(self.device)
        self.night.async_write_ha_state = Mock()
        await self.restore("off", brightness=204, color_mode="hs", hs_color=(120, 75))

    async def test_no_wake_and_night_before_on(self):
        await self.night.async_turn_on()
        self.assertTrue(self.night.is_on)
        self.night.async_write_ha_state.assert_called_once()
        self.tx.assert_not_called()
        self.assertTrue(self.device._storage_data()["night_mode"])
        self.assertEqual(
            self.night.extra_state_attributes, dict(max_brightness_pct=20, color_temp_kelvin=2450)
        )
        await self.light.async_turn_on()
        self.assertEqual(
            self.sent(), [("brightness", 205), ("temperature", 100), ("work_mode", 0), ("on", None)]
        )
        self.assertEqual(self.light.brightness, 51)
        self.assertEqual(self.light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(self.light.color_temp_kelvin, 2450)

    async def test_enable_caps_without_brightening(self):
        self.device.activity.is_on = True
        self.light._brightness = 10
        await self.night.async_turn_on()
        self.assertEqual(self.light.brightness, 10)
        self.assertEqual(self.light.color_temp_kelvin, 2450)
        self.assertEqual(self.device.activity.command, "night_mode")
        self.assertNotIn(("on", None), self.sent())
        self.tx.reset_mock()
        await self.night.async_turn_off()
        self.assertNotIn("night_mode", self.device._storage_data())
        self.tx.assert_not_called()
        await self.light.async_turn_on(brightness=200, hs_color=(220, 85))
        self.assertEqual(self.light.hs_color, (220, 85))
        self.assertEqual(self.light.brightness, 200)

    async def test_failed_enable_keeps_switch_off(self):
        self.device.activity.is_on = True
        self.tx.side_effect = TimeoutError()
        with self.assertRaises(HomeAssistantError):
            await self.night.async_turn_on()
        self.assertFalse(self.night.is_on)
        self.night.async_write_ha_state.assert_not_called()
        self.assertEqual(self.light.color_mode, ColorMode.HS)
        self.assertEqual(self.light.brightness, 204)

    async def test_night_clamps_all_routes_and_survives_reload(self):
        await self.night.async_turn_on()
        saved = self.device._storage_data()
        self.make_bulb(slider_window_ms=0, night_limit=20, night_kelvin=2450, warm_kelvin=2700)
        self.device.activity.restore(saved)
        await self.restore("off", brightness=255)
        self.assertTrue(NightModeSwitch(self.device).is_on)
        self.tx.assert_not_called()
        await self.light.async_turn_on(color_temp_kelvin=5100, brightness=222)
        await self.light.async_turn_on(hs_color=(70, 88), brightness=177)
        await FavouriteButton(self.device, 2).async_press()
        await self.device.async_recover_after_power_loss()
        self.assertEqual(self.light.color_temp_kelvin, 2700)
        self.assertEqual(self.light.brightness, 51)
        self.assertEqual(self.device.activity.source, "recovery")
        self.assertEqual(self.device.activity.command, "recovery")
        self.assertEqual(
            self.sent()[-5:],
            [
                ("bootstrap", None),
                ("brightness", 205),
                ("temperature", 0),
                ("work_mode", 0),
                ("on", None),
            ],
        )
        for command, value in self.sent():
            self.assertNotEqual(command, "color")
            if command == "brightness":
                self.assertLessEqual(value, 205)

    async def test_configured_favourites(self):
        self.make_bulb(
            favourite_1=dict(mode="colour", rgb=[0, 0, 255], brightness=40, kelvin=2200),
            favourite_2=dict(mode="white", rgb=[255, 0, 255], brightness=80, kelvin=3100),
        )
        await self.restore("off", brightness=100)
        buttons = [FavouriteButton(self.device, i) for i in range(4)]
        self.assertEqual(len({b.unique_id for b in buttons}), 4)
        self.assertEqual(
            buttons[0].extra_state_attributes, dict(hs_color=(240, 100), brightness=102)
        )
        await buttons[0].async_press()
        self.assertEqual(self.sent(), [("on", None), ("color", (240, 100, 40)), ("work_mode", 1)])
        self.tx.reset_mock()
        await buttons[1].async_press()
        self.assertEqual(self.sent(), [("temperature", 244), ("brightness", 801), ("work_mode", 0)])
        self.assertEqual(self.device.activity.command, "favourite")
        self.assertEqual(self.light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(self.light.brightness, 204)

    async def test_disabled_light_no_radio(self):
        self.device._light = None
        with self.assertRaises(HomeAssistantError) as error:
            await FavouriteButton(self.device, 0).async_press()
        self.assertEqual(error.exception.translation_key, "light_disabled")
        self.tx.assert_not_called()


class TransitionTests(BulbTests):
    async def asyncSetUp(self):
        await self.restore("on", brightness=40, color_temp_kelvin=2700)

    def no_delay(self):
        async def skip(awaitable, **_kwargs):
            awaitable.close()
            raise TimeoutError

        self.enterContext(patch(f"{PACKAGE}.light.asyncio.wait_for", side_effect=skip))

    def test_interpolation_and_budget(self):
        a = Appearance(10, (350, 20))
        b = Appearance(110, (10, 80))
        self.assertEqual(a.blend(b, 0.5), Appearance(60, (0, 50)))
        self.assertEqual(b.blend(a, 0.5), Appearance(60, (0, 50)))
        white = Appearance(120, 4200)
        self.assertEqual(a.blend(white, 0.5), Appearance(65, (350, 10)))
        self.assertEqual(white.blend(b, 0.5), Appearance(115, (10, 40)))
        self.assertEqual(white.blend(Appearance(130, 5200), 0.5), Appearance(125, 4700))
        for seconds in (0.01, 4, 30, 3000):
            steps = a.steps(b, seconds, 0.75, starting=False, stopping=False)
            self.assertLessEqual(len(steps), MAX_STEPS)
            self.assertEqual(steps[-1][1], b)
            self.assertEqual(steps[0][0], 0)
            self.assertLessEqual(steps[-1][0], seconds)
            self.assertEqual([i for i, _ in steps], sorted(i for i, _ in steps))

    async def test_level_fade_and_last_command(self):
        self.no_delay()
        self.assertTrue(self.light.supported_features & LightEntityFeature.TRANSITION)
        await self.light.async_turn_on(brightness=200, transition=3)
        self.assertEqual(
            self.sent(),
            [("brightness", round(10 + (level - 1) * 990 / 254)) for level in (80, 120, 160, 200)],
        )
        self.assertEqual(self.light.brightness, 200)
        self.assertEqual(self.device.activity.command, "brightness")
        self.assertEqual(self.device.counter, 11)
        self.assertIsNone(self.device._effect)

    async def test_white_then_colour_and_back(self):
        self.no_delay()
        await self.light.async_turn_on(color_temp_kelvin=5500, transition=3)
        self.assertEqual([name for name, _ in self.sent()], ["temperature"] * 4)
        self.assertEqual(self.light.color_temp_kelvin, 5500)
        self.tx.reset_mock()
        await self.light.async_turn_on(hs_color=[240, 90], brightness=102, transition=4)
        self.assertEqual(self.sent()[1], ("work_mode", 1))
        self.assertEqual(self.sent()[-1], ("color", (240, 90, 40)))
        self.assertEqual(self.sent().count(("work_mode", 1)), 1)
        self.assertEqual(self.light.hs_color, (240, 90))
        self.tx.reset_mock()
        await self.light.async_turn_on(color_temp_kelvin=2900, brightness=153, transition=5)
        self.assertEqual(
            self.sent()[-3:], [("temperature", 200), ("brightness", 602), ("work_mode", 0)]
        )
        self.assertEqual(self.light.color_mode, ColorMode.COLOR_TEMP)
        self.assertEqual(self.device.activity.command, "temperature")

    async def test_fade_off_restores_brightness_on_next_start(self):
        self.no_delay()
        await self.light.async_turn_off(transition=4)
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.sent()[-2:], [("brightness", 10), ("off", None)])
        self.assertEqual(self.light.brightness, 40)
        saved = self.light.extra_restore_state_data
        self.make_bulb()
        await self.restore("off", saved)
        await self.light.async_turn_on()
        self.assertEqual(self.sent(), [("brightness", 162), ("on", None)])
        self.assertEqual(self.light.brightness, 40)
        self.assertFalse(self.light._preload_level)

    async def test_fade_on_from_off_preloads_first_step(self):
        self.no_delay()
        self.device.activity.is_on = False
        await self.light.async_turn_on(brightness=220, transition=6)
        self.assertLess(self.sent()[0][1], 300)
        self.assertEqual(self.sent()[0][0], "brightness")
        self.assertEqual(self.sent()[2], ("on", None))
        self.assertEqual(self.sent().count(("on", None)), 1)
        self.assertEqual(self.light.brightness, 220)
        self.assertTrue(self.light.is_on)

    async def test_no_restore_after_partial_fade_failure(self):
        self.no_delay()
        self.tx.side_effect = [None, TimeoutError()]
        with self.assertRaises(HomeAssistantError):
            await self.light.async_turn_on(transition=3, brightness=200)
        self.assertEqual(self.light.brightness, 80)
        self.assertIsNone(self.device.activity.command)
        self.assertIsNone(self.device._running_effect)
        self.assertEqual(self.device.counter, 8)

    async def test_default_fade_explicit_zero_and_favourites(self):
        self.no_delay()
        self.make_bulb(transition_seconds=6, slider_window_ms=0)
        await self.restore("on", brightness=120, color_temp_kelvin=2700)
        await self.light.async_turn_on(brightness=160, transition=0)
        self.tx.assert_awaited_once()
        self.tx.reset_mock()
        await FavouriteButton(self.device, 1).async_press()
        self.assertGreater(self.tx.await_count, 2)
        self.assertEqual(self.light.brightness, 255)
        self.assertEqual(self.device.activity.command, "favourite")
        self.tx.reset_mock()
        await self.light.async_turn_off(transition=0)
        self.assertEqual(self.sent(), [("off", None)])

    async def test_new_command_interrupts_a_long_wait(self):
        fade = asyncio.create_task(self.light.async_turn_on(transition=300, brightness=240))
        await asyncio.sleep(0)
        self.assertTrue(self.device._lock.locked())
        self.assertFalse(self.device.adapter.lock.locked())
        await asyncio.wait_for(self.light.async_turn_off(), 1)
        await asyncio.wait_for(fade, 1)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.sent()[-1], ("off", None))
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.device.activity.command, "turn_off")

    async def test_expiry_cancels_fade_during_transmission(self):
        self.tx.side_effect = lambda *_: self.device._timer_expired(True)
        await asyncio.wait_for(self.light.async_turn_on(transition=100, brightness=250), 1)
        self.tx.assert_awaited_once()
        self.assertFalse(self.light.is_on)
        self.assertEqual(self.device.activity.source, "timer")
        self.assertIsNone(self.device.activity.command)
        self.assertEqual(self.device.counter, 8)

    async def test_unload_wakes_fade_and_releases_lock(self):
        task = asyncio.create_task(self.light.async_turn_off(transition=300))
        await asyncio.sleep(0)
        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        with patch(f"{PACKAGE}.ir.async_delete_issue"):
            self.assertTrue(await asyncio.wait_for(async_unload_entry(self.hass, self.entry), 1))
        await task
        self.tx.assert_awaited_once()
        self.assertFalse(self.device._lock.locked())
        self.assertTrue(self.device._unloaded)

    async def test_night_fade_never_exceeds_cap(self):
        self.no_delay()
        self.device.activity.night_mode = True
        self.light._brightness = 5
        self.light._color_temp_kelvin = 2200
        await self.light.async_turn_on(brightness=255, hs_color=(0, 100), transition=3)
        self.assertEqual(self.light.brightness, 38)
        self.assertTrue(all(name == "brightness" and level <= 154 for name, level in self.sent()))
