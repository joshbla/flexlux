"""Isolated unit and scenario tests for daily schedule math and state."""

from datetime import datetime, timedelta
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from flexlux.schedule import (  # noqa: E402
    DAY,
    NIGHT,
    WAKE_UP,
    WIND_DOWN,
    DailySchedule,
    dimming_progress,
    minute_of_day,
    next_time_of_day,
    pause_until_for_phase,
    scheduled_brightness,
    scheduled_warmth,
    step_toward,
)
from flexlux.schedule_support import (  # noqa: E402
    DEFAULT_SCHEDULE,
    ScheduleController,
)


def _dt(hour, minute=0, second=0, day=1, microsecond=0):
    return datetime(2000, 1, day, hour, minute, second, microsecond)


def _run_slew(ctrl, start, scheduled_ids, values, hw_capable, warmth=0.0, max_ticks=200, tick_ms=200):
    """Advance the controller in slew ticks until settled, mutating values in place."""
    now = start
    ticks = 0
    last_result = None
    while ticks < max_ticks:
        result = ctrl.step(now, scheduled_ids, values, hw_capable, warmth_strength=warmth)
        last_result = result
        if result.warmth_strength is not None:
            warmth = result.warmth_strength
        values.update(result.brightness_updates)
        ticks += 1
        if result.settled:
            break
        now += timedelta(milliseconds=tick_ms)
    return now, warmth, last_result, ticks


class ScheduleMathTests(unittest.TestCase):
    def test_not_dimmed_keeps_daytime_hardware_brightness(self):
        self.assertEqual(scheduled_brightness(0.0, 165, 100), 165.0)
        self.assertEqual(scheduled_brightness(0.5, 165, 100), 165.0)
        self.assertEqual(scheduled_brightness(1.0, 165, 100), 165.0)
        self.assertEqual(scheduled_brightness(1.0, 200, 100), 200.0)
        self.assertEqual(scheduled_brightness(1.0, 100, 100), 100.0)
        # Daytime value below 100 still clamps to the undimmed floor of 100.
        self.assertEqual(scheduled_brightness(1.0, 60, 100), 100.0)

    def test_night_dimming_below_100_still_dims_hardware_then_software(self):
        self.assertAlmostEqual(scheduled_brightness(0.0, 160, 50), 160.0)
        self.assertAlmostEqual(scheduled_brightness(0.5, 160, 50), 105.0)
        self.assertAlmostEqual(scheduled_brightness(1.0, 160, 50), 50.0)
        self.assertAlmostEqual(scheduled_brightness(1.0, 160, 99), 99.0)

    def test_zero_minute_wake_crossing_detection(self):
        sched = DailySchedule(20 * 60, 0, 10 * 60, 10 * 60)
        self.assertTrue(sched.is_valid())
        self.assertTrue(sched.has_zero_wake())
        self.assertTrue(sched.crossed_wake_while_awake(_dt(9, 59, 50), _dt(10, 0, 5)))
        self.assertTrue(sched.crossed_wake_while_awake(_dt(9, 59, 59), _dt(10, 0, 0)))
        # Does not double-fire once past the boundary.
        self.assertFalse(sched.crossed_wake_while_awake(_dt(10, 0, 0), _dt(10, 0, 15)))
        # Sleep gap across the boundary does not count as awake.
        self.assertFalse(sched.crossed_wake_while_awake(_dt(9, 55, 0), _dt(10, 5, 0)))
        # Backward clock jump or missing prior tick does not trigger.
        self.assertFalse(sched.crossed_wake_while_awake(None, _dt(10, 0, 5)))
        self.assertFalse(sched.crossed_wake_while_awake(_dt(10, 0, 5), _dt(9, 59, 55)))

    def test_zero_minute_wake_midnight_wrap(self):
        sched = DailySchedule(20 * 60, 23 * 60, 0, 0)
        self.assertTrue(sched.is_valid())
        self.assertTrue(sched.crossed_wake_while_awake(_dt(23, 59, 50, day=1), _dt(0, 0, 5, day=2)))
        self.assertFalse(sched.crossed_wake_while_awake(_dt(23, 50, 0, day=1), _dt(0, 5, 0, day=2)))

    def test_pause_until_for_phase_prevents_24h_wrap_in_wake_up(self):
        sched = DEFAULT_SCHEDULE  # 20:00-00:00, wake 10:00-11:00
        self.assertEqual(pause_until_for_phase(_dt(10, 15), sched, WAKE_UP), _dt(11, 0))
        self.assertEqual(pause_until_for_phase(_dt(22, 0, day=1), sched, WIND_DOWN), _dt(10, 0, day=2))
        self.assertEqual(pause_until_for_phase(_dt(2, 0, day=2), sched, NIGHT), _dt(10, 0, day=2))
        self.assertEqual(pause_until_for_phase(_dt(14, 0, day=1), sched, DAY), _dt(10, 0, day=2))

    def test_basic_math_helpers(self):
        self.assertAlmostEqual(dimming_progress(WIND_DOWN, 0.5), 0.75)
        self.assertAlmostEqual(dimming_progress(WAKE_UP, 0.5), 0.5)
        self.assertAlmostEqual(scheduled_warmth(0.5, 40), 20.0)
        self.assertEqual(step_toward(10, 15, 2), 12)
        self.assertEqual(step_toward(14, 15, 2), 15)
        self.assertAlmostEqual(minute_of_day(_dt(10, 30, 30)), 630.5)
        self.assertEqual(next_time_of_day(_dt(10, 0), 10 * 60), _dt(10, 0, day=2))


class NotDimmedControllerTests(unittest.TestCase):
    def test_not_dimmed_at_100_preserves_hardware_brightness_all_night(self):
        ctrl = ScheduleController(night_warmth=40, night_brightness=100)
        values = {"hw": 175, "ov": 100}
        hw = {"hw": True, "ov": False}
        ctrl.set_enabled(True, _dt(14, 0), values)

        # Wind-down and night apply warmth but keep daytime hardware brightness.
        end_at, warmth, res, _ = _run_slew(ctrl, _dt(22, 0), ["hw", "ov"], values, hw, warmth=0.0)
        self.assertTrue(res.settled)
        self.assertEqual(values["hw"], 175)
        self.assertEqual(values["ov"], 100)
        self.assertAlmostEqual(warmth, scheduled_warmth(ctrl.phase_and_progress(end_at)[1], 40) / 100)

        _, warmth, res, _ = _run_slew(ctrl, _dt(2, 0, day=2), ["hw", "ov"], values, hw, warmth=warmth)
        self.assertTrue(res.settled)
        self.assertEqual(values["hw"], 175)
        self.assertEqual(values["ov"], 100)
        self.assertAlmostEqual(warmth, 0.4)


class ZeroMinuteWakeTests(unittest.TestCase):
    def _make_zero_wake_controller(self, morning_brighten=True):
        sched = DailySchedule(20 * 60, 0, 10 * 60, 10 * 60)
        return ScheduleController(
            schedule=sched,
            night_warmth=36,
            night_brightness=50,
            morning_brighten=morning_brighten,
            morning_brightness=60,
        )

    def test_zero_minute_wake_brightens_when_awake(self):
        ctrl = self._make_zero_wake_controller(morning_brighten=True)
        values = {"hw": 50, "ov": 50}
        hw = {"hw": True, "ov": False}
        ctrl.set_enabled(True, _dt(9, 59, 50), {"hw": 140, "ov": 100})
        # Observe an awake night tick before wake_start.
        res = ctrl.step(_dt(9, 59, 50), ["hw", "ov"], values, hw, warmth_strength=0.36)
        self.assertEqual(res.phase, NIGHT)
        self.assertEqual(values, {"hw": 50, "ov": 50})

        # Next ordinary 15s tick crosses the 0-minute wake while awake.
        _, warmth, res, _ = _run_slew(ctrl, _dt(10, 0, 5), ["hw", "ov"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        self.assertEqual(res.phase, DAY)
        self.assertEqual(values["hw"], 160)
        self.assertEqual(values["ov"], 100)
        self.assertEqual(ctrl.day_brightness["hw"], 160)
        self.assertEqual(ctrl.day_brightness["ov"], 100)
        self.assertAlmostEqual(warmth, 0.0)

    def test_zero_minute_wake_respects_morning_brighten_off(self):
        ctrl = self._make_zero_wake_controller(morning_brighten=False)
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(9, 59, 50), {"hw": 150})
        ctrl.step(_dt(9, 59, 50), ["hw"], values, hw, warmth_strength=0.36)

        _, warmth, res, _ = _run_slew(ctrl, _dt(10, 0, 5), ["hw"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        self.assertEqual(values["hw"], 50)
        self.assertAlmostEqual(warmth, 0.0)

    def test_zero_minute_wake_does_not_catch_up_when_asleep_through_wake(self):
        ctrl = self._make_zero_wake_controller(morning_brighten=True)
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(9, 0, 0), {"hw": 150})
        ctrl.step(_dt(9, 0, 0), ["hw"], values, hw, warmth_strength=0.36)

        # Computer slept from 09:00 through the 10:00 wake until 10:05.
        _, warmth, res, _ = _run_slew(ctrl, _dt(10, 5, 0), ["hw"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        self.assertEqual(values["hw"], 50)
        self.assertAlmostEqual(warmth, 0.0)

    def test_zero_minute_wake_works_after_auto_resume_when_awake(self):
        ctrl = self._make_zero_wake_controller(morning_brighten=True)
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(22, 0, day=1), {"hw": 140})
        ctrl.pause(_dt(22, 0, day=1))
        self.assertEqual(ctrl.paused_until, _dt(10, 0, day=2))

        # Awake tick just before wake_start while still paused.
        res = ctrl.step(_dt(9, 59, 50, day=2), ["hw"], values, hw, warmth_strength=0.36)
        self.assertFalse(res.active)
        self.assertTrue(ctrl.paused)

        # Next tick crosses wake_start: auto-resumes and runs 0-minute wake brightening.
        _, warmth, res, _ = _run_slew(ctrl, _dt(10, 0, 5, day=2), ["hw"], values, hw, warmth=0.36)
        self.assertFalse(ctrl.paused)
        self.assertEqual(values["hw"], 160)
        self.assertAlmostEqual(warmth, 0.0)

    def test_zero_minute_wake_does_not_fire_on_enable_in_day(self):
        ctrl = self._make_zero_wake_controller(morning_brighten=True)
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.step(_dt(9, 59, 50), ["hw"], values, hw, warmth_strength=0.0)
        ctrl.set_enabled(True, _dt(10, 0, 5), values)
        _, _, res, _ = _run_slew(ctrl, _dt(10, 0, 5), ["hw"], values, hw, warmth=0.0)
        self.assertTrue(res.settled)
        self.assertEqual(values["hw"], 50)


class LateWakeSlewAndNoCatchupTests(unittest.TestCase):
    def test_late_wake_slew_completes_after_crossing_day_start(self):
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,  # wake 10:00-11:00
            morning_brighten=True,
            morning_brightness=60,
        )
        values = {"hw": 50, "ov": 50}
        hw = {"hw": True, "ov": False}
        ctrl.set_enabled(True, _dt(10, 59, 56), {"hw": 140, "ov": 100})

        # Wake starts slewing 4 seconds before 11:00; needs 11 seconds (55 ticks) to reach 160.
        end_time, _, res, ticks = _run_slew(
            ctrl, _dt(10, 59, 56), ["hw", "ov"], values, hw, warmth=0.0
        )
        self.assertTrue(res.settled)
        self.assertGreater(end_time, _dt(11, 0, 0))
        self.assertEqual(res.phase, DAY)
        self.assertEqual(values["hw"], 160)
        self.assertEqual(values["ov"], 100)
        self.assertEqual(ticks, 55)

        # Once settled, daytime darkening is no longer raised back up.
        ctrl.on_manual_brightness("hw", 70, _dt(11, 5, 0), ["hw", "ov"])
        values["hw"] = 70
        res = ctrl.step(_dt(11, 5, 15), ["hw", "ov"], values, hw, warmth_strength=0.0)
        self.assertEqual(res.brightness_updates, {})

    def test_normal_awake_wake_finishes_final_step_at_day_start(self):
        # Short 2-minute wake (10:58-11:00) where the last 15s tick before day_start
        # settles below morning_target and must finish reaching 160 in DAY.
        ctrl = ScheduleController(
            schedule=DailySchedule(20 * 60, 0, 10 * 60 + 58, 11 * 60),
            morning_brighten=True,
            morning_brightness=60,
        )
        values = {"hw": 144}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(10, 59, 30), {"hw": 140})

        # 15 seconds before day_start (progress=0.125), target is round(160 - 110*0.125) = 146.
        res = ctrl.step(_dt(10, 59, 45), ["hw"], values, hw, warmth_strength=None)
        values.update(res.brightness_updates)
        self.assertEqual(values["hw"], 146)
        self.assertTrue(res.settled)

        # Next 15s tick lands in DAY and slews to full morning brightness (160).
        _, _, res, _ = _run_slew(ctrl, _dt(11, 0, 0), ["hw"], values, hw, warmth=None)
        self.assertEqual(res.phase, DAY)
        self.assertEqual(values["hw"], 160)
        self.assertTrue(res.settled)

    def test_disabling_morning_brighten_mid_late_slew_stops_raising(self):
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,
            morning_brighten=True,
            morning_brightness=60,
        )
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(10, 59, 58), {"hw": 140})

        now = _dt(10, 59, 58)
        for _ in range(15):
            res = ctrl.step(now, ["hw"], values, hw, warmth_strength=0.0)
            values.update(res.brightness_updates)
            now += timedelta(milliseconds=200)
        stopped_at = values["hw"]
        self.assertGreater(now, _dt(11, 0, 0))
        self.assertLess(stopped_at, 160)

        ctrl.set_morning_brighten(False)
        res = ctrl.step(now, ["hw"], values, hw, warmth_strength=0.0)
        self.assertEqual(res.brightness_updates, {})
        self.assertEqual(values["hw"], stopped_at)

    def test_manual_adjustment_during_late_wake_slew_cancels_slew(self):
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,
            morning_brighten=True,
            morning_brightness=60,
        )
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(10, 59, 56), {"hw": 140})

        # Slew across 11:00 up to 100, then user picks 120 manually in DAY.
        now = _dt(10, 59, 56)
        for _ in range(25):
            res = ctrl.step(now, ["hw"], values, hw, warmth_strength=0.0)
            values.update(res.brightness_updates)
            now += timedelta(milliseconds=200)
        self.assertEqual(values["hw"], 100)
        self.assertGreater(now, _dt(11, 0, 0))

        values["hw"] = 120
        ctrl.on_manual_brightness("hw", 120, now, ["hw"])
        res = ctrl.step(now + timedelta(milliseconds=200), ["hw"], values, hw, warmth_strength=0.0)
        self.assertEqual(res.brightness_updates, {})
        self.assertEqual(ctrl.day_brightness["hw"], 120)

    def test_documented_no_catchup_when_asleep_through_entire_wake(self):
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,  # wake 10:00-11:00
            morning_brighten=True,
            morning_brightness=60,
        )
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(2, 0), {"hw": 150})
        ctrl.step(_dt(2, 0), ["hw"], values, hw, warmth_strength=0.36)

        # Computer slept from 02:00 until 12:30 (missed entire 10:00-11:00 wake).
        _, warmth, res, _ = _run_slew(ctrl, _dt(12, 30), ["hw"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        self.assertEqual(values["hw"], 50)
        self.assertAlmostEqual(warmth, 0.0)

    def test_sleep_mid_wake_into_day_does_not_catch_up_hours_later(self):
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,
            morning_brighten=True,
            morning_brightness=60,
        )
        values = {"hw": 50}
        hw = {"hw": True}
        ctrl.set_enabled(True, _dt(10, 15), {"hw": 150})
        _, _, _, _ = _run_slew(ctrl, _dt(10, 15), ["hw"], values, hw, warmth=0.27)
        mid_wake_value = values["hw"]
        self.assertGreater(mid_wake_value, 50)
        self.assertLess(mid_wake_value, 160)

        # Computer sleeps from 10:15 until 13:00 (DAY).
        _, warmth, res, _ = _run_slew(ctrl, _dt(13, 0), ["hw"], values, hw, warmth=0.27)
        self.assertTrue(res.settled)
        self.assertEqual(values["hw"], mid_wake_value)
        self.assertAlmostEqual(warmth, 0.0)


class WakeManualAdjustmentTests(unittest.TestCase):
    def test_manual_wake_brightness_does_not_stick_warmth_orange_all_day(self):
        # Default settings: morning_brighten=False, wake 10:00-11:00.
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,
            night_warmth=36,
            night_brightness=50,
            morning_brighten=False,
        )
        values = {"a": 50, "b": 50}
        hw = {"a": True, "b": True}
        ctrl.set_enabled(True, _dt(10, 15), {"a": 140, "b": 140})
        warmth = 0.27

        # User raises monitor A brightness at 10:15 AM during WAKE_UP.
        values["a"] = 165
        ctrl.on_manual_brightness("a", 165, _dt(10, 15), ["a", "b"])
        self.assertFalse(ctrl.paused)
        self.assertEqual(ctrl.day_brightness["a"], 165)

        # Warmth continues fading to neutral through WAKE_UP, while A stays at 165.
        end_at, warmth, _, _ = _run_slew(ctrl, _dt(10, 30), ["a", "b"], values, hw, warmth=warmth)
        self.assertAlmostEqual(warmth, scheduled_warmth(ctrl.phase_and_progress(end_at)[1], 36) / 100)
        self.assertEqual(values["a"], 165)

        _, warmth, _, _ = _run_slew(ctrl, _dt(11, 0), ["a", "b"], values, hw, warmth=warmth)
        self.assertAlmostEqual(warmth, 0.0)
        self.assertEqual(values["a"], 165)

        # Afternoon stays neutral and at 165; evening wind-down dims smoothly from 165.
        res = ctrl.step(_dt(14, 0), ["a", "b"], values, hw, warmth_strength=warmth)
        self.assertEqual(res.brightness_updates, {})
        self.assertIsNone(res.warmth_strength)

        end_at, warmth, _, _ = _run_slew(ctrl, _dt(22, 0), ["a", "b"], values, hw, warmth=warmth)
        self.assertAlmostEqual(warmth, scheduled_warmth(ctrl.phase_and_progress(end_at)[1], 36) / 100)
        self.assertLess(values["a"], 165)

    def test_manual_wake_brightness_with_morning_brighten_on_keeps_user_level(self):
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,
            night_warmth=36,
            night_brightness=50,
            morning_brighten=True,
            morning_brightness=50,  # 150
        )
        values = {"a": 75, "b": 75}
        hw = {"a": True, "b": True}
        ctrl.set_enabled(True, _dt(10, 15), {"a": 140, "b": 140})

        # User overrides monitor A to 180; monitor B keeps waking normally.
        values["a"] = 180
        ctrl.on_manual_brightness("a", 180, _dt(10, 15), ["a", "b"])
        self.assertFalse(ctrl.paused)

        end_at, warmth, _, _ = _run_slew(ctrl, _dt(10, 45), ["a", "b"], values, hw, warmth=0.27)
        self.assertAlmostEqual(warmth, scheduled_warmth(ctrl.phase_and_progress(end_at)[1], 36) / 100)
        self.assertEqual(values["a"], 180)
        self.assertEqual(ctrl.day_brightness["a"], 180)
        self.assertGreater(values["b"], 110)

        # Awake tick just before day_start, then crossing into DAY completes B at 150.
        _, warmth, _, _ = _run_slew(ctrl, _dt(10, 59, 45), ["a", "b"], values, hw, warmth=warmth)
        _, warmth, _, _ = _run_slew(ctrl, _dt(11, 0), ["a", "b"], values, hw, warmth=warmth)
        self.assertAlmostEqual(warmth, 0.0)
        self.assertEqual(values["a"], 180)
        self.assertEqual(values["b"], 150)

    def test_wake_override_persists_across_export_and_load(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_warmth=36, night_brightness=50)
        values = {"a": 165}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(10, 15), values)
        ctrl.on_manual_brightness("a", 165, _dt(10, 15), ["a"])
        exported = ctrl.export_state()

        restored = ScheduleController()
        restored.load_state(exported, _dt(10, 20), ["a"], values, hw)
        _, warmth, res, _ = _run_slew(restored, _dt(10, 20), ["a"], values, hw, warmth=0.27)
        self.assertTrue(res.settled)
        self.assertEqual(values["a"], 165)
        self.assertLess(warmth, 0.27)

    def test_manual_wake_darkening_below_100_holds_without_orange_warmth(self):
        ctrl = ScheduleController(
            schedule=DEFAULT_SCHEDULE,
            night_warmth=36,
            night_brightness=50,
            morning_brighten=True,
            morning_brightness=50,
        )
        values = {"a": 100}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(10, 15), {"a": 160})

        values["a"] = 65
        ctrl.on_manual_brightness("a", 65, _dt(10, 15), ["a"])
        self.assertFalse(ctrl.paused)

        _, warmth, _, _ = _run_slew(ctrl, _dt(11, 0), ["a"], values, hw, warmth=0.27)
        self.assertAlmostEqual(warmth, 0.0)
        self.assertEqual(values["a"], 65)

    def test_manual_warmth_during_wake_pauses_only_until_day_start(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_warmth=36)
        values = {"a": 140}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(10, 15), values)

        ctrl.on_manual_warmth(_dt(10, 15))
        self.assertTrue(ctrl.paused)
        self.assertEqual(ctrl.paused_until, _dt(11, 0))

        # Still paused at 10:50.
        res = ctrl.step(_dt(10, 50), ["a"], values, hw, warmth_strength=0.30)
        self.assertFalse(res.active)

        # At 11:00 (day_start), resumes automatically and clears warmth to neutral.
        _, warmth, res, _ = _run_slew(ctrl, _dt(11, 0), ["a"], values, hw, warmth=0.30)
        self.assertFalse(ctrl.paused)
        self.assertAlmostEqual(warmth, 0.0)


class StaleHoldRepairTests(unittest.TestCase):
    def test_schedule_off_clears_held_darkening(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE)
        values = {"a": 160}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(14, 0), values)

        # User darkens during DAY -> held until tomorrow's day_start.
        values["a"] = 60
        ctrl.on_manual_brightness("a", 60, _dt(14, 0), ["a"])
        self.assertEqual(ctrl.held_darkening, {"a": 60})

        # Turn schedule off, raise brightness while off, turn schedule back on.
        ctrl.set_enabled(False, _dt(15, 0))
        self.assertEqual(ctrl.held_darkening, {})
        self.assertIsNone(ctrl.held_until)

        values["a"] = 160
        ctrl.set_enabled(True, _dt(16, 0), values)
        res = ctrl.step(_dt(16, 0), ["a"], values, hw, warmth_strength=0.0)
        self.assertEqual(res.brightness_updates, {})
        self.assertEqual(values["a"], 160)

    def test_pause_clears_held_darkening_before_resume(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_brightness=50)
        values = {"a": 160}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(14, 0), values)

        values["a"] = 60
        ctrl.on_manual_brightness("a", 60, _dt(14, 0), ["a"])
        self.assertEqual(ctrl.held_darkening, {"a": 60})

        # User pauses via warmth, raises brightness to 160, then resumes in DAY.
        ctrl.on_manual_warmth(_dt(15, 0))
        self.assertEqual(ctrl.held_darkening, {})
        self.assertIsNone(ctrl.held_until)

        values["a"] = 160
        ctrl.on_manual_brightness("a", 160, _dt(15, 5), ["a"])
        self.assertEqual(ctrl.day_brightness["a"], 160)

        ctrl.resume(_dt(15, 10))
        res = ctrl.step(_dt(15, 10), ["a"], values, hw, warmth_strength=0.0)
        self.assertEqual(res.brightness_updates, {})
        self.assertEqual(values["a"], 160)

    def test_pause_during_wind_down_clears_old_day_hold_on_resume(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_brightness=50)
        values = {"a": 160}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(14, 0), values)

        # Hold 60 during DAY, then override to 160 at 20:30 (WIND_DOWN) -> pauses.
        values["a"] = 60
        ctrl.on_manual_brightness("a", 60, _dt(14, 0), ["a"])
        values["a"] = 160
        ctrl.on_manual_brightness("a", 160, _dt(20, 30), ["a"])
        self.assertTrue(ctrl.paused)
        self.assertEqual(ctrl.held_darkening, {})

        # Resume at 20:30 goes to the scheduled wind-down brightness (~134), NOT stale 60.
        ctrl.resume(_dt(20, 30))
        _, _, res, _ = _run_slew(ctrl, _dt(20, 30), ["a"], values, hw, warmth=0.0)
        self.assertTrue(res.settled)
        self.assertGreater(values["a"], 120)

    def test_time_edit_updates_held_until_and_expires_when_crossing_into_day(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE)  # day_start = 11:00
        values = {"a": 160}
        ctrl.set_enabled(True, _dt(14, 0, day=1), values)

        values["a"] = 60
        ctrl.on_manual_brightness("a", 60, _dt(14, 0, day=1), ["a"])
        self.assertEqual(ctrl.held_until, _dt(11, 0, day=2))

        # Edit day_start earlier to 08:00 while still in DAY -> held_until updates.
        self.assertTrue(ctrl.set_schedule(DailySchedule(20 * 60, 0, 7 * 60, 8 * 60), _dt(14, 5, day=1), values))
        self.assertEqual(ctrl.held_until, _dt(8, 0, day=2))

        # Next morning at 07:30 (WAKE_UP), edit day_start to 07:00 so now becomes DAY -> hold clears.
        self.assertTrue(ctrl.set_schedule(DailySchedule(20 * 60, 0, 6 * 60, 7 * 60), _dt(7, 30, day=2), values))
        self.assertEqual(ctrl.held_darkening, {})
        self.assertIsNone(ctrl.held_until)

    def test_time_edit_updates_or_clears_paused_until(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE)
        ctrl.set_enabled(True, _dt(21, 0, day=1), {"a": 140})
        ctrl.pause(_dt(21, 0, day=1))
        self.assertEqual(ctrl.paused_until, _dt(10, 0, day=2))

        # Moving wake_start to 07:00 updates paused_until.
        ctrl.set_schedule(DailySchedule(20 * 60, 0, 7 * 60, 8 * 60), _dt(21, 5, day=1))
        self.assertTrue(ctrl.paused)
        self.assertEqual(ctrl.paused_until, _dt(7, 0, day=2))

        # Moving schedule so current time is now WAKE_UP ends the pause immediately.
        ctrl.set_schedule(DailySchedule(16 * 60, 18 * 60, 20 * 60, 22 * 60), _dt(21, 10, day=1))
        self.assertFalse(ctrl.paused)
        self.assertIsNone(ctrl.paused_until)

    def test_load_state_discards_stale_and_corrupt_holds(self):
        ctrl = ScheduleController()
        now = _dt(15, 0, day=1)
        data = {
            "enabled": True,
            "paused": False,
            "wind_down_start": 20 * 60,
            "night_start": 0,
            "wake_start": 10 * 60,
            "day_start": 11 * 60,
            "held_until": _dt(11, 0, day=2).isoformat(),
            # "a" is currently undimmed (160) so its saved hold is stale; "b" is genuinely held at 60.
            "held_darkening": {"a": 50, "b": 60, "c": "corrupt"},
            "day_brightness": {"a": 160, "b": "corrupt"},
        }
        ctrl.load_state(data, now, ["a", "b", "c"], {"a": 160, "b": 60, "c": 80}, {"a": True, "b": True, "c": False})
        self.assertEqual(ctrl.held_darkening, {"b": 60})
        self.assertEqual(ctrl.day_brightness["a"], 160)
        self.assertEqual(ctrl.day_brightness["b"], 100)

        # When paused or disabled, saved holds are discarded on load.
        data["paused"] = True
        data["paused_until"] = _dt(10, 0, day=2).isoformat()
        ctrl.load_state(data, now, ["a", "b"], {"a": 60, "b": 60}, {"a": True, "b": True})
        self.assertEqual(ctrl.held_darkening, {})
        self.assertIsNone(ctrl.held_until)

    def test_hand_over_clears_holds_when_leaving_schedule(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE)
        ctrl.set_enabled(True, _dt(14, 0), {"a": 150, "b": 150})
        ctrl.on_manual_brightness("a", 60, _dt(14, 0), ["a", "b"])
        self.assertEqual(ctrl.held_darkening, {"a": 60})

        ctrl.hand_over(
            scheduled_before={"a", "b"},
            connected_before={"a", "b"},
            scheduled_now={"b"},
            current_values={"a": 60, "b": 150},
            now=_dt(14, 5),
        )
        self.assertEqual(ctrl.held_darkening, {})
        self.assertIsNone(ctrl.held_until)


class NightDimmingAdjustmentTests(unittest.TestCase):
    def test_dragging_night_dimming_down_then_up_recovers_without_over_darkening(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_brightness=50)
        values = {"a": 50}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(1, 0), {"a": 160})

        # Simulate rapid slider drag from 50 down to 10 (calling step on each pixel) then back to 70.
        now = _dt(1, 0)
        for level in range(49, 9, -2):
            ctrl.set_night_brightness(level, now, ["a"], values, hw)
            res = ctrl.step(now, ["a"], values, hw, warmth_strength=0.36)
            values.update(res.brightness_updates)
        self.assertLess(values["a"], 50)

        for level in range(12, 71, 2):
            ctrl.set_night_brightness(level, now, ["a"], values, hw)
            res = ctrl.step(now, ["a"], values, hw, warmth_strength=0.36)
            values.update(res.brightness_updates)

        _, _, res, _ = _run_slew(ctrl, now, ["a"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        self.assertEqual(values["a"], 70)

    def test_raising_night_dimming_to_100_restores_daytime_hardware_brightness(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_brightness=50)
        values = {"a": 50}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(1, 0), {"a": 170})

        ctrl.set_night_brightness(100, _dt(1, 0), ["a"], values, hw)
        _, _, res, _ = _run_slew(ctrl, _dt(1, 0), ["a"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        self.assertEqual(values["a"], 170)

    def test_adjusting_night_dimming_respects_pre_existing_darker_monitor(self):
        # Monitor A is at scheduled 50; Monitor B was already left dark at 30 from yesterday.
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_brightness=50)
        values = {"a": 50, "b": 30}
        hw = {"a": True, "b": True}
        ctrl.set_enabled(True, _dt(1, 0), {"a": 160, "b": 160})

        # Drag down to 10 (darkens both A and B to 10), then up to 80.
        now = _dt(1, 0)
        ctrl.set_night_brightness(10, now, ["a", "b"], values, hw)
        now, _, _, _ = _run_slew(ctrl, now, ["a", "b"], values, hw, warmth=0.36)
        self.assertEqual(values, {"a": 10, "b": 10})

        ctrl.set_night_brightness(80, now, ["a", "b"], values, hw)
        _, _, res, _ = _run_slew(ctrl, now, ["a", "b"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        # Monitor A reaches 80; Monitor B recovers to its pre-drag 30 and stops there.
        self.assertEqual(values["a"], 80)
        self.assertEqual(values["b"], 30)

    def test_adjusting_night_dimming_respects_held_darkening(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_brightness=50)
        values = {"a": 160}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(14, 0, day=1), values)
        values["a"] = 40
        ctrl.on_manual_brightness("a", 40, _dt(14, 0, day=1), ["a"])

        # At night, held=40 keeps screen at 40. Dragging night dimming to 15 then 80 returns to 40.
        now = _dt(1, 0, day=2)
        ctrl.set_night_brightness(15, now, ["a"], values, hw)
        now, _, _, _ = _run_slew(ctrl, now, ["a"], values, hw, warmth=0.36)
        self.assertEqual(values["a"], 15)

        ctrl.set_night_brightness(80, now, ["a"], values, hw)
        _, _, res, _ = _run_slew(ctrl, now, ["a"], values, hw, warmth=0.36)
        self.assertTrue(res.settled)
        self.assertEqual(values["a"], 40)

    def test_adjusting_night_dimming_during_day_never_brightens_dim_screen(self):
        ctrl = ScheduleController(schedule=DEFAULT_SCHEDULE, night_brightness=50)
        values = {"a": 50}
        hw = {"a": True}
        ctrl.set_enabled(True, _dt(14, 0), {"a": 160})

        ctrl.set_night_brightness(100, _dt(14, 0), ["a"], values, hw)
        res = ctrl.step(_dt(14, 0), ["a"], values, hw, warmth_strength=0.0)
        self.assertEqual(res.brightness_updates, {})
        self.assertEqual(values["a"], 50)


if __name__ == "__main__":
    unittest.main()
