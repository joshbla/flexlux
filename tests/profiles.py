"""Display setup profiles, fades, safe full black and brightness polling,
checked offscreen against fake monitors, gamma and settings.

Run with: venv/bin/python -m unittest tests.profiles
HOME points at a temporary folder and settings live in a temporary INI file,
so nothing touches the real account, displays or preferences.
"""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HOME = tempfile.mkdtemp(prefix="flexlux-profiles-")
atexit.register(shutil.rmtree, _HOME, True)
os.environ["HOME"] = _HOME
os.environ["LOCALAPPDATA"] = _HOME
os.environ["XDG_DATA_HOME"] = _HOME
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, ROOT)

from PyQt5.QtCore import QRect, QSettings  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from flexlux import app as app_module  # noqa: E402
from flexlux.blackout import blackout_allowed  # noqa: E402
from flexlux.profiles import DisplayProfiles, SetupProfile, monitor_slot  # noqa: E402
from flexlux.schedule import NIGHT  # noqa: E402
from flexlux.transition import Fade  # noqa: E402

_qt = QApplication.instance() or QApplication([])


class World:
    """The monitors currently connected, shared by every fake backend."""

    def __init__(self):
        self.monitors = []
        self.hw = {}
        self.bounds = {}
        self.pending = False
        self.changed = False

    def connect(self, *monitors):
        self.monitors = list(monitors)


def monitor(name, identity, hw=False):
    return {"name": name, "identity": identity, "hw": hw}


class FakeBackend:
    min_brightness = 0

    def __init__(self, world):
        self._world = world
        self._monitors = {m["name"]: m for m in world.monitors}

    def detection_pending(self):
        return self._world.pending

    def list_monitors(self):
        return list(self._monitors)

    def monitors_changed(self):
        return self._world.changed

    def has_hardware_control(self, name):
        return self._monitors[name]["hw"]

    def hardware_probe_failed(self, name):
        return False

    def get_brightness(self, display):
        return self._world.hw.get(display)

    def set_brightness(self, value, display):
        self._world.hw[display] = value

    def get_display_bounds(self, name):
        return self._world.bounds.get(name)

    def gamma_dimming_key(self, name):
        return name

    def warmth_output_key(self, name):
        return name

    def monitor_identity(self, name):
        return self._monitors[name]["identity"]

    def cleanup(self):
        pass


class FakeDesktop:
    def __init__(self, rects):
        self.rects = rects

    def screenCount(self):
        return len(self.rects)

    def screenGeometry(self, index=0):
        return QRect(*self.rects[index])


class FakeGamma:
    def __init__(self, world):
        self.levels = {m["name"]: 1.0 for m in world.monitors}
        self.rejected = set()

    def keys(self):
        return list(self.levels)

    def set_warmth(self, rgb, keys):
        return True

    def set_dimming(self, key, level):
        if key in self.rejected:
            return False
        self.levels[key] = level
        return True

    def clear_dimming(self, key):
        return True

    def dimming_rejected(self, key):
        return False

    def reapply(self):
        return []

    def restore(self):
        pass

    def can_unlock_full_range(self):
        return False


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.clock = Clock()
        self.ini = os.path.join(tempfile.mkdtemp(dir=_HOME), "settings.ini")
        self.gammas = []

        def gamma():
            g = FakeGamma(self.world)
            self.gammas.append(g)
            return g

        patches = [
            mock.patch.object(app_module, "QSettings", lambda *_: QSettings(self.ini, QSettings.IniFormat)),
            mock.patch.object(app_module, "get_backend", lambda: FakeBackend(self.world)),
            mock.patch.object(app_module, "get_gamma_controller", gamma),
            mock.patch.object(app_module, "get_key_interceptor", lambda: None),
            mock.patch.object(app_module, "PanelTyping", mock.MagicMock()),
            mock.patch.object(app_module.autostart, "is_enabled", lambda: False),
            mock.patch.object(app_module, "time", self.clock),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.apps = []

    def tearDown(self):
        for app in self.apps:
            for name in ("_poll_timer", "_gamma_timer", "_schedule_timer", "_slew_timer", "_screen_check_timer",
                         "_redetect_timer", "_refresh_timer", "_fade_timer", "_save_timer"):
                getattr(app, name).stop()
            app.tray_icon.hide()
            app.deleteLater()

    def settings(self):
        return QSettings(self.ini, QSettings.IniFormat)

    def start(self):
        app = app_module.FlexLuxApp()
        self.apps.append(app)
        return app

    def replug(self, app, *monitors):
        app._on_screens_changed()
        self.world.connect(*monitors)
        app._refresh_monitors("test replug")

    def finish_fade(self, app):
        self.clock.now += app._FADE_DURATION_S + 1
        if app._fade is not None:
            app._fade_step()

    def value(self, app, name):
        return app.sliders[app.monitor_names.index(name)].value()

    def set_value(self, app, name, value):
        app.sliders[app.monitor_names.index(name)].setValue(value)

    def level(self, name):
        return self.gammas[-1].levels[name]


LAPTOP = monitor("Built-in", "cg:laptop", hw=True)
DESK = monitor("Desk", "cg:desk")
TWIN_A = monitor("Twin", None)
TWIN_B = monitor("Twin 2", None)


class ProfileTest(AppTestCase):
    def test_each_setup_restores_its_own_values_and_link(self):
        self.world.hw["Built-in"] = 50
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        self.assertEqual(self.value(app, "Built-in"), 150, "first start keeps the hardware reading")
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Built-in", 170)
        self.set_value(app, "Desk", 60)
        app._save_settings()

        self.replug(app, LAPTOP)
        self.assertEqual(self.value(app, "Built-in"), 170, "a first-seen setup keeps live values")
        self.assertIsNone(app._fade)
        self.set_value(app, "Built-in", 120)
        app._save_settings()

        self.replug(app, LAPTOP, DESK)
        self.assertFalse(app.link_checkbox.isChecked(), "link restored without the change propagating")
        self.assertEqual(self.value(app, "Built-in"), 120, "the fade starts from the live value")
        self.assertEqual(self.value(app, "Desk"), 100, "a newly connected monitor starts undimmed")
        self.clock.now += app._FADE_DURATION_S / 2
        app._fade_step()
        self.assertTrue(120 < self.value(app, "Built-in") < 170)
        self.finish_fade(app)
        self.assertEqual((self.value(app, "Built-in"), self.value(app, "Desk")), (170, 60))
        self.assertAlmostEqual(self.level("Desk"), app._gamma_level_for_value(60))

        self.replug(app, LAPTOP)
        self.finish_fade(app)
        self.assertEqual(self.value(app, "Built-in"), 120, "the laptop-only setup was not overwritten")

    def test_saving_during_a_fade_records_its_destination(self):
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Desk", 40)
        app._save_settings()
        self.replug(app, LAPTOP)
        self.replug(app, LAPTOP, DESK)
        self.clock.now += 5
        app._fade_step()
        app._save_settings()
        setup = app._setup_id
        saved = DisplayProfiles(self.settings()).load(setup, ["cg:desk"])
        self.assertEqual(saved.brightness["cg:desk"], 40)

    def test_moving_a_slider_takes_it_out_of_the_fade(self):
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Desk", 40)
        self.set_value(app, "Built-in", 180)
        self.replug(app, LAPTOP)
        self.set_value(app, "Built-in", 120)
        self.replug(app, LAPTOP, DESK)
        self.set_value(app, "Desk", 80)
        self.finish_fade(app)
        self.assertEqual((self.value(app, "Built-in"), self.value(app, "Desk")), (180, 80))

    def test_changing_connections_freeze_the_profile_and_settle(self):
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Desk", 70)
        app._on_screens_changed()
        self.assertTrue(app._refresh_timer.isActive())
        self.assertEqual(app._refresh_timer.interval(), 3000)
        self.set_value(app, "Desk", 30)
        app._save_settings()
        saved = DisplayProfiles(self.settings()).load(app._setup_id, ["cg:desk"])
        self.assertEqual(saved.brightness["cg:desk"], 70, "changes while settling are not saved")

    def test_monitors_without_unique_identity_are_not_restored(self):
        self.world.connect(TWIN_A, TWIN_B)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Twin", 30)
        self.replug(app, TWIN_A)
        self.replug(app, TWIN_A, TWIN_B)
        self.assertIsNone(app._fade, "names of identical monitors may have swapped")

    def test_values_saved_by_name_move_into_the_first_setup(self):
        s = self.settings()
        s.setValue("brightness/Desk", 45)
        s.setValue("brightness/Built-in", 160)
        s.setValue("schedule/day_brightness/Built-in", 170)
        s.setValue("link_monitors", False)
        s.sync()
        self.world.hw["Built-in"] = 20
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        self.assertFalse(app.link_checkbox.isChecked())
        self.finish_fade(app)
        self.assertEqual((self.value(app, "Built-in"), self.value(app, "Desk")), (160, 45))
        self.assertEqual(app._day_brightness["cg:laptop"], 170)
        s = self.settings()
        self.assertTrue(s.contains("brightness/Desk") and s.contains("link_monitors")
                        and s.contains("schedule/day_brightness/Built-in"), "kept for an older version")

    def test_each_old_name_is_imported_once_into_a_first_seen_setup(self):
        s = self.settings()
        s.setValue("brightness/Desk", 45)
        s.setValue("brightness/Built-in", 160)
        s.setValue("link_monitors", False)
        s.sync()
        self.world.hw["Built-in"] = 20
        self.world.connect(LAPTOP)
        app = self.start()
        self.finish_fade(app)
        self.assertEqual(self.value(app, "Built-in"), 160)
        self.set_value(app, "Built-in", 130)
        self.replug(app, LAPTOP, DESK)
        self.assertFalse(app.link_checkbox.isChecked(), "the old global link choice applies")
        self.finish_fade(app)
        self.assertEqual((self.value(app, "Built-in"), self.value(app, "Desk")), (130, 45),
                         "Desk imported later; Built-in not imported twice")
        app._save_settings()
        self.replug(app, DESK)
        self.finish_fade(app)
        self.assertEqual(self.value(app, "Desk"), 45, "a new setup starts from the live value")

    def test_provisional_detection_writes_no_profile(self):
        self.world.pending = True
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app._on_primary_clicked(1)
        app._save_settings()
        self.assertEqual(self.settings().childGroups().count("display_setups"), 0)
        self.assertFalse(self.settings().contains(app._primary_key))
        self.world.pending = False
        self.world.changed = True
        app._check_screens()
        self.assertEqual(app._refresh_timer.interval(), 0, "finished detection needs no settling")
        app._refresh_monitors("detection finished")
        app._save_settings()
        self.assertIn("display_setups", self.settings().childGroups())

    def test_saved_values_survive_hardware_control_being_unavailable(self):
        self.world.hw["Built-in"] = 50
        self.world.connect(LAPTOP)
        app = self.start()
        self.set_value(app, "Built-in", 175)
        app._day_brightness["cg:laptop"] = 180
        app._save_settings()
        self.replug(app, monitor("Built-in", "cg:laptop"))
        self.finish_fade(app)
        self.assertEqual(self.value(app, "Built-in"), 100)
        app._save_settings()
        saved = DisplayProfiles(self.settings()).load(app._setup_id, ["cg:laptop"])
        self.assertEqual((saved.brightness["cg:laptop"], saved.day_brightness["cg:laptop"]), (175, 180))
        self.replug(app, LAPTOP)
        self.finish_fade(app)
        self.assertEqual(self.value(app, "Built-in"), 175, "restored once control is back")
        self.replug(app, monitor("Built-in", "cg:laptop"))
        self.set_value(app, "Built-in", 80)
        app._save_settings()
        saved = DisplayProfiles(self.settings()).load(app._setup_id, ["cg:laptop"])
        self.assertEqual((saved.brightness["cg:laptop"], saved.day_brightness["cg:laptop"]), (80, 100),
                         "the user's own change replaces them")

    def test_completed_detection_reads_monitors_shown_at_a_default(self):
        self.world.pending = True
        self.world.hw = {"Built-in": 50, "Desk": 70}
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        self.assertEqual(self.value(app, "Desk"), 100)
        self.world.pending = False
        self.replug(app, LAPTOP, monitor("Desk", "cg:desk", hw=True))
        self.assertEqual(self.value(app, "Desk"), 170, "the fresh reading, not the provisional default")

    def test_software_dimming_survives_hardware_recovery_and_poll(self):
        self.world.connect(DESK)
        app = self.start()
        self.set_value(app, "Desk", 60)
        app._save_settings()
        self.world.hw["Desk"] = 70
        self.replug(app, monitor("Desk", "cg:desk", hw=True))
        self.finish_fade(app)
        self.assertEqual(self.world.hw["Desk"], app.min_brightness)
        app._poll_brightness()
        self.assertEqual(self.value(app, "Desk"), 60)

    def test_completed_detection_keeps_an_edit_made_while_provisional(self):
        self.world.pending = True
        self.world.hw = {"Built-in": 50, "Desk": 70}
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Desk", 60)
        self.world.pending = False
        self.replug(app, LAPTOP, monitor("Desk", "cg:desk", hw=True))
        self.assertEqual(self.value(app, "Desk"), 60)

    def test_background_reading_replaces_a_default_without_counting_as_a_change(self):
        # Windows reads brightness in the background, so the first reading
        # can arrive after detection, with no detection_pending.
        desk = monitor("Desk", "cg:desk", hw=True)
        self.world.hw = {"Built-in": 50}
        self.world.connect(LAPTOP, desk)
        app = self.start()
        app._schedule_enabled = True
        self.assertEqual(self.value(app, "Desk"), 100)
        app._save_settings()
        saved = DisplayProfiles(self.settings()).load(app._setup_id, ["cg:desk"])
        self.assertNotIn("cg:desk", saved.brightness, "a default is not saved as a preference")
        self.world.hw["Desk"] = 70
        with mock.patch.object(app, "_schedule_phase", return_value=(NIGHT, 1.0)), \
                mock.patch.object(app, "_pause_schedule") as pause:
            app._poll_brightness()
            pause.assert_not_called()
        self.assertEqual(self.value(app, "Desk"), 170)
        self.assertEqual(app._day_brightness["cg:desk"], 170)
        self.assertTrue(app.link_checkbox.isChecked())
        del self.world.hw["Desk"]
        self.world.changed = True
        self.replug(app, LAPTOP, desk)
        self.assertEqual(self.value(app, "Desk"), 170, "a real reading passes through a refresh")

    def test_refresh_never_moves_values_between_identical_monitors(self):
        self.world.connect(TWIN_A, TWIN_B)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Twin", 0)
        self.set_value(app, "Twin 2", 150)
        self.replug(app, TWIN_A, TWIN_B)
        self.assertEqual((self.value(app, "Twin"), self.value(app, "Twin 2")), (100, 100))
        self.set_value(app, "Twin", 0)
        self.replug(app, TWIN_A)
        self.assertEqual(self.value(app, "Twin"), 100, "not trusted before the refresh either")

    def test_quit_saves_a_pending_change(self):
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Desk", 55)
        self.assertTrue(app._save_timer.isActive())
        app._shutdown()
        saved = DisplayProfiles(self.settings()).load(app._setup_id, ["cg:desk"])
        self.assertEqual(saved.brightness["cg:desk"], 55)


class LegacyImportTest(unittest.TestCase):
    def setUp(self):
        self.settings = QSettings(os.path.join(tempfile.mkdtemp(dir=_HOME), "s.ini"), QSettings.IniFormat)
        self.profiles = DisplayProfiles(self.settings)

    def test_names_shared_by_identical_monitors_are_not_imported(self):
        for name, value in (("LG", 30), ("LG 2", 70), ("Dell", 50)):
            self.settings.setValue(f"brightness/{name}", value)
        self.profiles.migrate_legacy("s", [("a", "LG"), ("b", "LG 2"), ("c", "Dell")])
        self.assertEqual(self.profiles.load("s", ["a", "b", "c"]).brightness, {"c": 50})

    def test_saved_setups_and_lone_monitors_get_no_link_import(self):
        self.settings.setValue("link_monitors", False)
        self.profiles.migrate_legacy("one", [("a", "A")])
        self.assertIsNone(self.profiles.load("one", ["a"]))
        self.profiles.save("two", SetupProfile(link=True))
        self.profiles.migrate_legacy("two", [("a", "A"), ("b", "B")])
        self.assertTrue(self.profiles.load("two", ["a", "b"]).link)


LAPTOP_RECT = (0, 0, 1440, 900)
DESK_RECT = (1440, 0, 2560, 1440)


class BlackoutTest(AppTestCase):
    def setUp(self):
        super().setUp()
        self.desktop = FakeDesktop([LAPTOP_RECT, DESK_RECT])
        self.world.bounds = {"Built-in": LAPTOP_RECT, "Desk": DESK_RECT}
        self.overlay = mock.MagicMock()
        for p in (mock.patch.object(app_module.QApplication, "desktop", lambda: self.desktop),
                  mock.patch.object(app_module, "OverlayWindow", self.overlay)):
            p.start()
            self.addCleanup(p.stop)
        self.world.connect(LAPTOP, DESK)
        self.app = self.start()
        self.app.link_checkbox.setChecked(False)

    def assert_floor(self, name):
        self.assertEqual(self.level(name), self.app._MIN_ORDINARY_GAMMA)
        self.assertFalse(self.app.restore_dark_action.isVisible())

    def test_mirrored_monitors_never_go_black(self):
        app = self.app
        self.desktop.rects = [LAPTOP_RECT]
        self.world.bounds["Desk"] = LAPTOP_RECT
        self.set_value(app, "Desk", 0)
        self.assert_floor("Desk")
        self.desktop.rects = [LAPTOP_RECT, LAPTOP_RECT]
        app._refresh_blackouts()
        self.assert_floor("Desk")

    def test_unplugging_the_readable_monitor_lifts_black(self):
        app = self.app
        self.set_value(app, "Desk", 0)
        self.assertEqual(self.level("Desk"), 0.0)
        self.world.bounds["Built-in"] = None
        app._refresh_blackouts()
        self.assert_floor("Desk")

    def test_linked_zero_stays_readable(self):
        app = self.app
        app.link_checkbox.setChecked(True)
        self.set_value(app, "Desk", 0)
        self.assert_floor("Desk")
        self.assert_floor("Built-in")

    def test_overlay_fallback_follows_the_same_rule(self):
        app = self.app
        self.gammas[-1].rejected.add("Desk")
        self.set_value(app, "Desk", 0)
        self.assertIsNone(app._gamma_keys[1], "fell back to the overlay")
        overlay = self.overlay.return_value
        self.assertEqual(overlay.setTransparency.call_args[0][0], 255)
        self.assertTrue(app.restore_dark_action.isVisible())
        self.set_value(app, "Built-in", 30)
        self.assertLess(overlay.setTransparency.call_args[0][0], 255)
        self.assertFalse(app.restore_dark_action.isVisible())

    def test_zero_goes_black_only_while_another_screen_is_readable(self):
        app = self.app
        self.set_value(app, "Desk", 0)
        self.assertEqual(self.level("Desk"), 0.0)
        self.assertTrue(app.restore_dark_action.isVisible())
        self.set_value(app, "Built-in", 30)
        self.assertEqual(self.level("Desk"), app._MIN_ORDINARY_GAMMA, "peer too dim: back to the floor")
        self.set_value(app, "Built-in", 0)
        self.assertEqual((self.level("Desk"), self.level("Built-in")),
                         (app._MIN_ORDINARY_GAMMA, app._MIN_ORDINARY_GAMMA), "never both black")
        self.set_value(app, "Built-in", 150)
        self.assertEqual(self.level("Desk"), 0.0)

    def test_linking_or_a_connection_change_lifts_black_at_once(self):
        app = self.app
        self.set_value(app, "Desk", 0)
        app.link_checkbox.setChecked(True)
        self.assertEqual(self.level("Desk"), app._MIN_ORDINARY_GAMMA)
        app.link_checkbox.setChecked(False)
        self.assertEqual(self.level("Desk"), 0.0)
        app._on_screens_changed()
        self.assertEqual(self.level("Desk"), app._MIN_ORDINARY_GAMMA)
        self.assertFalse(app.restore_dark_action.isVisible())

    def test_tray_rescue_restores_black_screens(self):
        app = self.app
        self.set_value(app, "Desk", 0)
        app.restore_dark_action.trigger()
        self.assertEqual(self.value(app, "Desk"), 100)
        self.assertFalse(app.restore_dark_action.isVisible())


class OverlayTargetTest(AppTestCase):
    def test_unplaceable_monitor_dims_no_screen(self):
        self.world.connect(LAPTOP, DESK)
        app = self.start()
        app._gamma_keys = [None, None]
        bounds = {"Built-in": (0, 0, 1440, 900), "Desk": None}
        desktop = FakeDesktop([(0, 0, 1440, 900), (1440, 0, 2560, 1440)])
        with mock.patch.object(app_module.QApplication, "desktop", return_value=desktop), \
                mock.patch.object(app._backend, "get_display_bounds", side_effect=bounds.get), \
                mock.patch.object(app_module, "OverlayWindow") as overlay:
            self.assertEqual(app._screen_for_monitor(0), 0)
            self.assertIsNone(app._ensure_overlay_for_monitor(1))
            overlay.assert_not_called()
            bounds["Desk"] = (0, 0, 0, 0)
            self.assertIsNone(app._screen_for_monitor(1), "an offline display's empty bounds match nothing")


class KeyAndPollTest(AppTestCase):
    def setUp(self):
        super().setUp()
        self.world.hw = {"Built-in": 50, "Other": 50}
        self.world.connect(LAPTOP, monitor("Other", "cg:other", hw=True))
        self.app = self.start()

    def test_brightness_up_never_darkens_a_brighter_monitor(self):
        app = self.app
        app.link_checkbox.setChecked(False)
        self.set_value(app, "Built-in", 150)
        self.set_value(app, "Other", 50)
        app._on_brightness_key("up", True)
        self.assertEqual((self.value(app, "Built-in"), self.value(app, "Other")), (150, 56))
        app._on_brightness_key("down", True)
        self.assertEqual(self.value(app, "Built-in"), 150)

    def test_os_changes_neither_unlink_nor_pause(self):
        app = self.app
        app._schedule_enabled = True
        with mock.patch.object(app, "_schedule_phase", return_value=(NIGHT, 1.0)), \
                mock.patch.object(app, "_pause_schedule") as pause:
            self.world.hw["Built-in"] = 80
            app._poll_brightness()
            self.assertEqual(self.value(app, "Built-in"), 180)
            self.assertTrue(app.link_checkbox.isChecked())
            pause.assert_not_called()
            app._on_brightness_key("up", False)
            self.world.hw["Built-in"] = 30
            app._poll_brightness()
            pause.assert_called_once()


class PureLogicTest(unittest.TestCase):
    def test_blackout_rule(self):
        self.assertFalse(blackout_allowed(2, [0, 100, 0], [0, 0, 1], 40), "shared overlay darkens peer")
        self.assertFalse(blackout_allowed(0, [0, 100, 0], [0, 0, 1], 40), "no bright independent peer")
        self.assertTrue(blackout_allowed(0, [0, 100, 100], [0, 1, None], 40))
        self.assertFalse(blackout_allowed(0, [0, 100, 100], [0, None, None], 40), "peer offline")
        self.assertFalse(blackout_allowed(0, [0, 20, 100], [0, 1, None], 40), "peer too dim")
        self.assertFalse(blackout_allowed(0, [0, 100], [0, 0], 40), "mirrored")
        self.assertFalse(blackout_allowed(2, [100, 100, 0], [0, 1, None], 40), "own screen unknown")
        self.assertFalse(blackout_allowed(0, [0, 0], [0, 1], 40), "both at zero")

    def test_fade_eases_and_cancels(self):
        fade = Fade({0: (100, 200), 1: (50, 0)}, 20, 0)
        self.assertEqual(fade.value(0, 0), 100)
        self.assertEqual(fade.value(0, 10), 150)
        self.assertEqual(fade.value(1, 25), 0)
        fade.cancel(1)
        self.assertNotIn(1, fade)
        self.assertTrue(fade.finished(20))

    def test_corrupt_saved_values_are_skipped(self):
        settings = QSettings(os.path.join(_HOME, "corrupt.ini"), QSettings.IniFormat)
        profiles = DisplayProfiles(settings)
        profiles.save("s", SetupProfile(link=False, brightness={"k": 10}))
        settings.setValue("display_setups/s/monitors/" + monitor_slot("k")
                          + "/brightness", "junk")
        loaded = profiles.load("s", ["k"])
        self.assertEqual((loaded.link, loaded.brightness), (False, {}))
        self.assertIsNone(profiles.load("other", ["k"]))


if __name__ == "__main__":
    unittest.main()
