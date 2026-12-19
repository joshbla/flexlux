"""The daily schedule wired into FlexLuxApp, checked offscreen against the
fake monitors, gamma and settings from tests.profiles, with a controlled
clock.

Run with: venv/bin/python -m unittest tests.schedule_integration
"""
from datetime import datetime, timedelta
import unittest
from unittest import mock

from tests.profiles import AppTestCase, LAPTOP, DESK, app_module, monitor

OTHER = monitor("Other", "cg:other", hw=True)


def _dt(hour, minute=0, second=0, day=1):
    return datetime(2000, 1, day, hour, minute, second)


class ScheduleAppTestCase(AppTestCase):
    def setUp(self):
        super().setUp()
        self.now = _dt(14, 0)
        p = mock.patch.object(app_module.FlexLuxApp, "_now_datetime", lambda *_: self.now)
        p.start()
        self.addCleanup(p.stop)

    def at(self, when):
        self.now = when

    def settle(self, app, max_ticks=500):
        """Run slew ticks 200 ms apart until the schedule settles."""
        app._schedule_step()
        for _ in range(max_ticks):
            if not app._slew_timer.isActive():
                return
            self.now += timedelta(milliseconds=200)
            app._schedule_step()
        self.fail("schedule never settled")

    def ctrl(self, app):
        return app._schedule_ctrl


class NotDimmedTest(ScheduleAppTestCase):
    def test_not_dimmed_keeps_daytime_hardware_brightness_at_night(self):
        self.world.hw["Built-in"] = 75
        self.world.connect(LAPTOP)
        app = self.start()
        self.assertEqual(self.value(app, "Built-in"), 175)
        app.night_brightness_slider.setValue(100)
        app.schedule_checkbox.setChecked(True)
        self.at(_dt(23, 0))
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 175)
        self.assertEqual(self.world.hw["Built-in"], 75)


class ManualChangeTest(ScheduleAppTestCase):
    def setUp(self):
        super().setUp()
        self.world.hw["Built-in"] = 40
        self.world.connect(LAPTOP)
        self.app = self.start()
        self.app.schedule_checkbox.setChecked(True)

    def test_wake_up_change_holds_the_monitor_without_pausing(self):
        app = self.app
        self.at(_dt(10, 15))
        self.set_value(app, "Built-in", 165)
        self.assertFalse(self.ctrl(app).paused, "warmth keeps waking")
        self.assertEqual(app._day_brightness["cg:laptop"], 165)
        app._save_settings()

        restarted = self.start()
        self.assertIn("cg:laptop", self.ctrl(restarted)._wake_manual_override)
        self.settle(restarted)
        self.assertEqual(self.value(restarted, "Built-in"), 165)

    def test_night_change_pauses_until_wake_and_survives_restart(self):
        app = self.app
        self.at(_dt(22, 0))
        self.set_value(app, "Built-in", 120)
        self.assertTrue(self.ctrl(app).paused)
        self.assertEqual(self.ctrl(app).paused_until, _dt(10, 0, day=2))
        app._save_settings()

        restarted = self.start()
        self.assertTrue(self.ctrl(restarted).paused)
        self.assertEqual(restarted.schedule_status_label.text(), "Paused")
        self.at(_dt(10, 0, 5, day=2))
        restarted._schedule_step()
        self.assertFalse(self.ctrl(restarted).paused)

    def test_os_change_neither_pauses_nor_holds_during_wake_up(self):
        app = self.app
        self.at(_dt(10, 15))
        self.world.hw["Built-in"] = 90
        app._poll_brightness()
        self.assertFalse(self.ctrl(app).paused)
        self.assertEqual(self.ctrl(app)._wake_manual_override, set())

    def test_pause_drops_a_day_hold_so_resume_does_not_redarken(self):
        app = self.app
        self.set_value(app, "Built-in", 60)
        self.assertEqual(self.ctrl(app).held_darkening, {"cg:laptop": 60})
        app._save_settings()
        self.assertTrue(self.settings().contains("schedule/held_until"))

        app.warmth_checkbox.setChecked(True)
        self.assertTrue(self.ctrl(app).paused)
        self.set_value(app, "Built-in", 160)
        app._resume_schedule()
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 160)
        app._save_settings()
        self.assertFalse(self.settings().contains("schedule/held_until"))


class NightDimmingTest(ScheduleAppTestCase):
    def test_dragging_night_dimming_down_and_back_up_recovers(self):
        self.world.hw["Built-in"] = 60
        self.world.connect(LAPTOP)
        app = self.start()
        app.schedule_checkbox.setChecked(True)
        self.at(_dt(1, 0, day=2))
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 50)
        for level in range(48, 9, -2):
            app.night_brightness_slider.setValue(level)
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 10)
        for level in range(12, 71, 2):
            app.night_brightness_slider.setValue(level)
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 70)
        self.assertFalse(self.ctrl(app).paused)


class WakeTest(ScheduleAppTestCase):
    def test_zero_minute_wake_brightens_an_awake_screen_when_opted_in(self):
        self.world.hw["Built-in"] = 40
        self.world.connect(LAPTOP)
        app = self.start()
        app.schedule_checkbox.setChecked(True)
        app.morning_brighten_checkbox.setChecked(True)
        app.day_start_edit.setTime(app.wake_start_edit.time())
        app._on_schedule_times_edited()
        self.assertTrue(self.ctrl(app).schedule.has_zero_wake())
        self.at(_dt(9, 59, 50, day=2))
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 50)
        self.at(_dt(10, 0, 5, day=2))
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 150)

    def test_without_morning_opt_in_wake_never_raises_brightness(self):
        self.world.hw["Built-in"] = 40
        self.world.connect(LAPTOP)
        app = self.start()
        app.schedule_checkbox.setChecked(True)
        self.at(_dt(1, 0, day=2))
        self.settle(app)
        self.at(_dt(10, 30, day=2))
        self.settle(app)
        self.at(_dt(12, 0, day=2))
        self.settle(app)
        self.assertEqual(self.value(app, "Built-in"), 50)


class DisplayScopeTest(ScheduleAppTestCase):
    def test_unlinked_primary_alone_is_dimmed(self):
        self.world.hw = {"Built-in": 60, "Other": 60}
        self.world.connect(LAPTOP, OTHER)
        app = self.start()
        app.link_checkbox.setChecked(False)
        app._on_primary_clicked(0)
        app.schedule_checkbox.setChecked(True)
        self.at(_dt(1, 0, day=2))
        self.settle(app)
        self.assertEqual((self.value(app, "Built-in"), self.value(app, "Other")), (50, 160))
        self.set_value(app, "Other", 130)
        self.assertFalse(self.ctrl(app).paused, "a monitor outside the schedule is the user's")

    def test_a_fading_monitor_is_left_to_its_fade(self):
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Desk", 40)
        app._save_settings()
        self.replug(app, LAPTOP)
        self.replug(app, LAPTOP, DESK)
        desk = app.monitor_names.index("Desk")
        self.assertTrue(app._fading(desk))
        app.schedule_checkbox.setChecked(True)
        self.at(_dt(1, 0, day=2))
        before = self.value(app, "Desk")
        self.settle(app)
        self.assertEqual(self.value(app, "Desk"), before)
        self.finish_fade(app)
        self.assertEqual(self.value(app, "Desk"), 40)

    def test_profile_day_brightness_follows_the_monitor_key(self):
        self.world.hw["Built-in"] = 70
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app.schedule_checkbox.setChecked(True)
        self.assertEqual(app._day_brightness["cg:laptop"], 170)
        app._save_settings()
        restarted = self.start()
        self.assertEqual(restarted._day_brightness["cg:laptop"], 170)
        self.assertEqual(restarted._day_brightness["cg:desk"], 100)


if __name__ == "__main__":
    unittest.main()
