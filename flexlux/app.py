import logging
import time
from datetime import datetime
from PyQt5.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout, QSystemTrayIcon, QMenu,
                             QAction, QLabel, QMessageBox, QStackedWidget, QPushButton,
                             QAbstractSpinBox, QGridLayout, QLayout)
from PyQt5.QtGui import QIcon, QCursor, QColor, QPainter
from PyQt5.QtCore import Qt, QEvent, QTimer, QSettings, QTime, QLocale

from flexlux import VERSION
from flexlux.blackout import blackout_allowed
from flexlux.brightness import get_backend, get_key_interceptor
from flexlux.gamma import get_gamma_controller, warmth_rgb, warmth_kelvin
from flexlux.mac_typing import PanelTyping
from flexlux.overlay import OverlayWindow
from flexlux.platform_ui import get_ui_config
from flexlux.primary import migrate_primary, setup_key
from flexlux.profiles import DisplayProfiles, SetupProfile, monitor_slot, setup_hash
from flexlux.transition import Fade
from flexlux.schedule import DailySchedule, WIND_DOWN, NIGHT, WAKE_UP
from flexlux.schedule_support import ScheduleController
from flexlux.utils import resource_path
from flexlux.widgets import BrightnessSlider, PanelCheckBox, PanelTimeEdit, PrimaryToggle
from flexlux import autostart

log = logging.getLogger("FlexLux")

_SLIDER_HEIGHT = 28
_SLIDER_HANDLE_STYLE = """
    QSlider::handle:horizontal {
        width: 24px;
        background-color: white;
        border-radius: 11px;
        margin: -8px 0;
    }
"""


def _slider_style(groove_background):
    return f"""
    .BrightnessSlider {{
        min-height: {_SLIDER_HEIGHT}px;
        max-height: {_SLIDER_HEIGHT}px;
    }}
    QSlider::groove:horizontal {{
        height: 6px;
        {groove_background}
    }}
    {_SLIDER_HANDLE_STYLE}
    """


_HW_GROOVE = "background-color: darkgray;"
_OVERLAY_ONLY_GROOVE = ("background: qlineargradient(x1:0, y1:0, x2:1, y2:0, "
                        "stop:0 darkgray, stop:0.499 darkgray, stop:0.5 #333333, stop:1 #333333);")
_WARMTH_GROOVE = "background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 darkgray, stop:1 #d9822b);"
_CHECKBOX_STYLE = "QCheckBox { color: #888888; font-size: 10px; }"
_NAV_BUTTON_STYLE = """
    QPushButton {
        color: #888888; background: transparent; border: none;
        font-size: 12px; padding: 2px 4px;
    }
    QPushButton:hover { color: #dddddd; }
"""
_TIME_EDIT_STYLE = """
    QTimeEdit {
        color: #cccccc; background-color: #1c1c1c;
        border: 1px solid #333333; border-radius: 3px;
        padding: 2px 4px; font-size: 11px;
    }
    QTimeEdit:disabled { color: #444444; border-color: #222222; }
"""
_SMALL_LABEL_STYLE = "color: #666666; font-size: 10px;"
_VALUE_LABEL_STYLE = "color: #aaaaaa; font-size: 10px;"
# Dark at the left like the Artificial half of the brightness slider it mirrors.
_NIGHT_BRIGHTNESS_GROOVE = "background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #262626, stop:1 darkgray);"
_WARNING_LABEL_STYLE = "color: #c08040; font-size: 10px;"


class FlexLuxApp(QWidget):
    def __init__(self):
        super().__init__()
        self._ui = get_ui_config()
        self._panel_typing = None
        if self._ui.panel_needs_typing_help:
            self._panel_typing = PanelTyping(self)
        self.max_brightness = 100
        self.settings = QSettings("FlexLux", "FlexLux")
        self._save_timer = QTimer()
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(300)
        self._save_timer.timeout.connect(self._save_settings)
        self._syncing = False
        self._key_interceptor = None
        self._accessibility_notified = False
        self._last_hide_time = 0.0
        self._gamma_unlock_offered = False
        # Applied warmth (0.0-1.0). The schedule moves it in finer steps than
        # the slider shows.
        self._warmth_strength = 0.0
        # Daily schedule state, keyed by monitor key.
        self._schedule_ctrl = ScheduleController(warmth_step=self._SCHEDULE_WARMTH_STEP,
                                                 brightness_step=self._SCHEDULE_BRIGHTNESS_STEP)
        # Choice for the current display set only.
        self._primary_id = None
        self._scheduled_keys = set()
        # True while FlexLux itself moves the controls, so the change is not
        # mistaken for the user's.
        self._driving = False
        self._schedule_moved_hw_at = 0.0
        # Large scheduled changes (startup, resume, wake from sleep) move in
        # small steps on this timer instead of jumping.
        self._slew_timer = QTimer()
        self._slew_timer.setInterval(self._SCHEDULE_SLEW_INTERVAL_MS)
        self._slew_timer.timeout.connect(self._schedule_step)
        self._profiles = DisplayProfiles(self.settings)
        # The saved profile of the connected setup. While frozen (detection
        # still provisional, or connections changing) nothing is written to
        # any profile, so a half-detected setup never overwrites one.
        self._setup_id = None
        self._profile_frozen = True
        # Monitor keys whose slider shows only a default, not a reading or an
        # edit: detecting again reads them afresh rather than keeping it.
        self._placeholders = set()
        # Saved values this detection cannot show (a monitor whose hardware
        # control is unavailable for now), kept as saved until the user
        # changes that monitor. Monitor key -> saved value.
        self._kept_brightness = {}
        self._kept_day = {}
        # Moves the monitors to a setup's saved values after it connects.
        self._fade = None
        self._fade_timer = QTimer()
        self._fade_timer.setInterval(self._FADE_INTERVAL_MS)
        self._fade_timer.timeout.connect(self._fade_step)
        # Full black at slider zero is lifted at once while connections change.
        self._blackout_suspended = False
        self._unmapped_logged = set()
        # When the user last pressed a brightness key the OS handled itself,
        # so polling can tell that change from the OS's own (auto-brightness).
        self._user_key_at = 0.0
        self._gamma = get_gamma_controller()
        self._detect_monitors()
        self._create_overlays()
        self.initUI()
        self._restore_settings()
        self.hide_timer = QTimer()
        self.hide_timer.timeout.connect(self.check_focus_and_hide)
        # Connections often come and go several times while a dock or KVM
        # switches, so monitors are detected again only once they stay quiet.
        self._settling_signature = None
        self._refresh_timer = QTimer()
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(self._SETTLE_MS)
        self._refresh_timer.timeout.connect(lambda: self._refresh_monitors("Display connections settled"))
        # Swapping one screen for another (closing the laptop lid while docked,
        # waking from sleep) can keep the screen count the same, so watch the
        # screens themselves rather than how many there are.
        app = QApplication.instance()
        app.screenAdded.connect(lambda _: self._on_screens_changed())
        app.screenRemoved.connect(lambda _: self._on_screens_changed())
        self._screen_check_timer = QTimer()
        self._screen_check_timer.setInterval(self._SCREEN_CHECK_INTERVAL_MS)
        self._screen_check_timer.timeout.connect(self._check_screens)
        self._screen_check_timer.start()
        # Retries detection while a monitor's hardware control does not answer
        # yet, as when it is still waking up at login.
        self._redetect_attempts = 0
        self._redetect_timer = QTimer()
        self._redetect_timer.setSingleShot(True)
        self._redetect_timer.setInterval(self._REDETECT_RETRY_MS)
        self._redetect_timer.timeout.connect(self._retry_detection)
        self._last_redetect_at = 0.0
        self._schedule_redetect_retry()
        self._poll_timer = QTimer()
        self._poll_timer.setInterval(self._POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll_brightness)
        if any(self._hw_capable):
            self._poll_timer.start()
        self._gamma_timer = QTimer()
        self._gamma_timer.setInterval(self._GAMMA_REAPPLY_INTERVAL_MS)
        self._gamma_timer.timeout.connect(self._reapply_gamma)
        if self._gamma is not None:
            self._gamma_timer.start()
        self._schedule_timer = QTimer()
        self._schedule_timer.setInterval(self._SCHEDULE_CHECK_INTERVAL_MS)
        self._schedule_timer.timeout.connect(self._schedule_step)
        self._schedule_timer.start()

        interceptor = get_key_interceptor()
        if interceptor is not None:
            interceptor.brightness_key_pressed.connect(self._on_brightness_key)
            if interceptor.start():
                self._key_interceptor = interceptor
                self._update_key_intercept_state()
            elif interceptor.failure_reason == "permission":
                self._notify_accessibility_permission()

        QApplication.instance().aboutToQuit.connect(self._shutdown)

    @property
    def _schedule_enabled(self):
        return self._schedule_ctrl.enabled

    @_schedule_enabled.setter
    def _schedule_enabled(self, enabled):
        self._schedule_ctrl.enabled = enabled

    @property
    def _day_brightness(self):
        return self._schedule_ctrl.day_brightness

    def _detect_monitors(self):
        self._screens = self._screen_signature()
        # Monitor name -> last hardware brightness read, and (brightness
        # before, time) when a run of FlexLux writes began, so polling can tell
        # a write that never took effect from a change made on the monitor.
        self._hw_read = {}
        self._hw_write_check = {}
        self._backend = None
        try:
            self._backend = get_backend()
            self.monitor_names = self._backend.list_monitors()
        except Exception as e:
            log.warning("Brightness backend init failed: %s", e)
            if self._backend:
                self._backend.cleanup()
            self._backend = None
            self.monitor_names = []
        self._provisional = self._detection_pending()

        self.min_brightness = self._backend.min_brightness if self._backend else 0

        if self._backend and self.monitor_names:
            self._hw_capable = [self._backend.has_hardware_control(n) for n in self.monitor_names]
            self._gamma_keys = [self._gamma_key_for(n) for n in self.monitor_names]
            self._warmth_keys = [self._warmth_key_for(n) for n in self.monitor_names]
            self._identities = [self._backend.monitor_identity(n) for n in self.monitor_names]
        else:
            self._hw_capable = []
            self._gamma_keys = []
            self._warmth_keys = []
            self._identities = []

        if not self.monitor_names:
            self.monitor_names = ["Display"]
            self._hw_capable = [False]
            self._gamma_keys = [None]
            self._warmth_keys = [None]
            self._identities = [None]

    def _detection_pending(self):
        """True while the backend is still discovering monitors in the
        background, so the current list and capabilities are provisional."""
        # Not every backend provides it yet.
        pending = getattr(self._backend, 'detection_pending', None)
        return pending is not None and pending()

    def _warmth_key_for(self, name):
        """The backend's key for this monitor's own gamma output, or None when
        the backend cannot identify it. The key may be missing from the gamma
        controller when that output's gamma could not be read."""
        if self._gamma is None:
            return None
        key = self._backend.warmth_output_key(name)
        if key is None:
            log.info("Cannot tell which display output %s is; as primary, warmth would "
                     "still tint every display", name)
        elif key not in self._gamma.keys():
            log.warning("Gamma for %s (display %s) is unavailable; as primary, it gets no warmth "
                        "and no other display is tinted", name, key)
        return key

    def _identity_is_unique(self, monitor_idx):
        identity = self._identities[monitor_idx]
        return identity is not None and self._identities.count(identity) == 1

    def _monitor_key(self, monitor_idx):
        """Key that follows a monitor across detections: its identity, or
        its name for a monitor without a unique one."""
        if self._identity_is_unique(monitor_idx):
            return self._identities[monitor_idx]
        return "name:" + self.monitor_names[monitor_idx]

    def _restorable(self, monitor_idx):
        """Whether saved values can be trusted to belong to this monitor. A
        monitor without a unique identity is keyed by name, and names of
        identical monitors depend on enumeration order, so only a lone one
        is trusted."""
        identity = self._identities[monitor_idx]
        if identity is not None:
            return self._identities.count(identity) == 1
        return self._identities.count(None) == 1

    def _gamma_key_for(self, name):
        """Gamma controller key for a monitor dimmed through gamma, else None."""
        key = self._backend.gamma_dimming_key(name)
        if key is None:
            return None
        if self._gamma is None or key not in self._gamma.keys():
            log.warning("Gamma dimming unavailable for %s; falling back to overlay", name)
            return None
        return key

    def _create_overlays(self):
        self.overlays = []
        self._screen_to_overlay = {}
        self._overlay_for_monitor = [None] * len(self.monitor_names)
        if self._ui.hide_transparent_overlay:
            return
        for mon_idx in range(len(self.monitor_names)):
            if self._gamma_keys[mon_idx] is None:
                self._ensure_overlay_for_monitor(mon_idx)

    def _ensure_overlay_for_monitor(self, monitor_idx):
        """Return the overlay index for monitor_idx, creating the overlay if needed."""
        existing = self._overlay_for_monitor[monitor_idx]
        if existing is not None:
            return existing
        desktop = QApplication.desktop()
        if len(self.monitor_names) > 1 and desktop.screenCount() > 1:
            screen_key = self._screen_for_monitor(monitor_idx)
            if screen_key is None:
                name = self.monitor_names[monitor_idx]
                if name not in self._unmapped_logged:
                    self._unmapped_logged.add(name)
                    log.warning("Cannot tell which screen shows %s; it is not dimmed by software, "
                                "rather than dimming another screen", name)
                return None
            geometry = desktop.screenGeometry(screen_key)
        else:
            screen_key = None
            geometry = None
        if screen_key not in self._screen_to_overlay:
            self._screen_to_overlay[screen_key] = len(self.overlays)
            self.overlays.append(OverlayWindow(geometry))
        ov_idx = self._screen_to_overlay[screen_key]
        self._overlay_for_monitor[monitor_idx] = ov_idx
        return ov_idx

    def _screen_for_monitor(self, monitor_idx):
        """Index of the Qt screen showing this monitor, or None when the
        backend cannot place it. With one screen, every monitor shows it."""
        desktop = QApplication.desktop()
        if desktop.screenCount() == 1:
            return 0
        if not self._backend:
            return None
        bounds = self._backend.get_display_bounds(self.monitor_names[monitor_idx])
        if bounds is None:
            return None
        # The size must match too: a display that just went offline can
        # report an empty rectangle at the main screen's origin.
        for s in range(desktop.screenCount()):
            if tuple(bounds) == desktop.screenGeometry(s).getRect():
                return s
        return None

    def _blacked_out(self, monitor_idx):
        """Whether this monitor at zero goes fully black: only while the
        monitors are unlinked and another one stays readable on a screen of
        its own. Nothing else ever takes a monitor fully black."""
        if (self._blackout_suspended or self._provisional or self.link_checkbox is None
                or self.link_checkbox.isChecked() or self.sliders[monitor_idx].value() != 0):
            return False
        return blackout_allowed(monitor_idx, [s.value() for s in self.sliders],
                                [self._screen_for_monitor(i) for i in range(len(self.monitor_names))],
                                self._BLACKOUT_PEER_MIN)

    def _refresh_blackouts(self):
        """Re-evaluate every monitor at zero after anything its blackout
        depends on changes, and offer the tray rescue while one is black."""
        any_black = False
        for i, slider in enumerate(self.sliders):
            if slider.value() == 0:
                self._apply_artificial_dimming(i)
                any_black = any_black or self._blacked_out(i)
        self.restore_dark_action.setVisible(any_black)

    def _suspend_blackouts(self):
        if not self._blackout_suspended:
            self._blackout_suspended = True
            self._refresh_blackouts()

    def _restore_blacked_out(self):
        """Tray rescue: bring every monitor at zero back to undimmed."""
        for i, slider in enumerate(self.sliders):
            if slider.value() == 0:
                log.info("Restoring %s from black", self.monitor_names[i])
                slider.setValue(100)

    def _restore_settings(self, values_before=None, linked_before=None):
        """Show the connected setup's saved preferences.

        values_before: monitor key -> slider value from before the monitors
        were detected again, for monitors whose values can be trusted to be
        theirs and show more than a default; linked_before: whether they were
        linked. Each
        monitor starts where it is (its value from before, else its hardware
        reading, else undimmed) and, when this setup was saved before, fades
        to its saved value. A setup seen for the first time keeps the live
        values. Nothing is restored or saved while detection is provisional.
        """
        connected = [self._monitor_key(i) for i in range(len(self.monitor_names))]
        self._stop_fade()
        self._placeholders = set()
        self._kept_brightness = {}
        self._kept_day = {}
        profile = None
        if self._provisional:
            self._setup_id = None
            log.info("Monitor detection still running; display setup preferences wait for it")
        else:
            self._setup_id = setup_hash(connected)
            migrate_primary(self.settings, connected)
            self._profiles.migrate_legacy(self._setup_id, [
                (connected[i], name) for i, name in enumerate(self.monitor_names) if self._restorable(i)])
            profile = self._profiles.load(self._setup_id, connected)
            log.info("Display setup %s: %s", self._setup_id[:8],
                     "restoring saved preferences" if profile is not None else "first seen")
        if self.link_checkbox is not None:
            if profile is not None and profile.link is not None:
                linked = profile.link
            elif linked_before is not None:
                linked = linked_before
            else:
                linked = True
            self.link_checkbox.blockSignals(True)
            self.link_checkbox.setChecked(linked)
            self.link_checkbox.blockSignals(False)
        targets = self._restore_brightness(connected, values_before, profile)
        # Needed before warmth is applied below, since it decides which
        # displays the warmth reaches.
        self._primary_key = setup_key(connected)
        self._primary_id = self.settings.value(self._primary_key)
        primary = self._primary_index()
        if primary is not None:
            log.info("Restored primary monitor for this setup: %s", self.monitor_names[primary])
        # The monitors connected and driven by the schedule when settings were
        # last saved, so monitors that changed hands since (unplugged or
        # plugged in while FlexLux ran or was closed) get the same handover as
        # when the user changes the primary.
        snapshot = None
        if self.settings.contains("schedule/driven") and self.settings.contains("schedule/connected"):
            snapshot = (set(self.settings.value("schedule/connected", type=list)),
                        set(self.settings.value("schedule/driven", type=list)))
        self._scheduled_keys = self._keys_in_schedule()
        self._update_primary_toggles()
        if self.warmth_slider is not None:
            self._set_warmth_controls(
                self.settings.value("warmth/enabled", False, type=bool),
                self.settings.value("warmth/level", self._WARMTH_DEFAULT_LEVEL, type=int))
        self._load_schedule(connected, targets, profile)
        if snapshot is not None and not self._provisional:
            connected_before, scheduled_before = snapshot
            self._hand_over(scheduled_before, connected_before)
        self._sync_schedule_widgets()
        self._blackout_suspended = False
        self._profile_frozen = self._provisional
        self._refresh_blackouts()
        self._schedule_step()
        if not self._profile_frozen:
            # Records a first-seen setup, so it is restored next time.
            self._save_timer.start()

    def _restore_brightness(self, connected, values_before, profile):
        """Set each slider's starting value without writing hardware it
        already matches, and start the fade to the saved values. Returns
        each monitor's value once the fade ends."""
        changes = {}
        targets = []
        for i, key in enumerate(connected):
            upper = 200 if self._hw_capable[i] else 100
            target = None
            if profile is not None and key in profile.brightness and self._restorable(i):
                saved = profile.brightness[key]
                target = max(0, min(upper, saved))
                if target != saved:
                    self._kept_brightness[key] = saved
            write_hardware = placeholder = False
            if values_before is not None and key in values_before and self._restorable(i):
                start = values_before[key]
            else:
                start, write_hardware, placeholder = self._starting_value(i, target)
            start = max(0, min(upper, start))
            slider = self.sliders[i]
            slider.blockSignals(True)
            slider.setValue(start)
            slider.blockSignals(False)
            if write_hardware:
                self._on_slider_changed(i, start)
            else:
                self._apply_artificial_dimming(i)
            if placeholder:
                self._placeholders.add(key)
            if target is not None and target != start:
                changes[i] = (start, target)
            targets.append(start if target is None else target)
        if changes:
            log.info("Fading %d monitor(s) to this setup's saved brightness", len(changes))
            self._fade = Fade(changes, self._FADE_DURATION_S, time.monotonic())
            self._fade_timer.start()
        return targets

    def _starting_value(self, monitor_idx, target):
        """Where a monitor not shown before starts: its hardware reading
        without artificial dimming. Returns (value, whether hardware must be
        written to match it, whether the value is only a default)."""
        if self._hw_capable[monitor_idx]:
            name = self.monitor_names[monitor_idx]
            reading = self._get_hardware_brightness(name)
            if reading is not None:
                self._hw_read[name] = reading
                return self._slider_from_hw(reading), False, False
            if target is not None:
                # Unknown hardware goes straight to the saved level, and only
                # artificial dimming fades in.
                return max(100, target), True, False
        # A monitor without hardware control yet may gain it (detection still
        # running) or its reading may arrive later (background reads).
        return 100, False, target is None

    def _stop_fade(self):
        """Leave every monitor where the fade has brought it."""
        self._fade_timer.stop()
        self._fade = None

    def _fading(self, monitor_idx):
        return self._fade is not None and monitor_idx in self._fade

    def _cancel_fade_for(self, monitor_idx):
        if self._fade is None:
            return
        self._fade.cancel(monitor_idx)
        if self._fade.is_empty():
            self._stop_fade()

    def _fade_step(self):
        now = time.monotonic()
        self._driving = True
        try:
            for i in self._fade.monitors():
                value = self._fade.value(i, now)
                if value != self.sliders[i].value():
                    self._set_scheduled_brightness(i, value)
        finally:
            self._driving = False
        if self._fade.finished(now):
            log.info("Fade to the display setup's saved brightness finished")
            self._stop_fade()
            self._save_timer.start()
            self._schedule_step()

    def _load_schedule(self, connected, targets, profile):
        """Restore the schedule for the connected monitors. targets: each
        monitor's value once any fade ends."""
        s = self.settings
        if not s.contains("schedule/enabled") and s.contains("warmth/schedule_enabled"):
            # The old warmth-only window becomes the daily schedule; its times
            # do not carry over.
            s.setValue("schedule/enabled", s.value("warmth/schedule_enabled", False, type=bool))
            for key in ("warmth/schedule_enabled", "warmth/schedule_start", "warmth/schedule_end"):
                s.remove(key)
            log.info("Moved the warmth schedule setting to the daily schedule")
        # v1.9.0 saved its default night brightness here before anyone could
        # pick it; the new default replaces it under a new key.
        s.remove("schedule/night_brightness")
        data = {
            "enabled": s.value("schedule/enabled", False, type=bool),
            "paused": s.value("schedule/paused", False, type=bool),
            "paused_until": s.value("schedule/paused_until"),
            "wind_down_start": s.value("schedule/wind_down_start"),
            "night_start": s.value("schedule/night_start"),
            "wake_start": s.value("schedule/wake_start"),
            "day_start": s.value("schedule/day_start"),
            "night_warmth": s.value("schedule/night_warmth"),
            "night_dimming": s.value("schedule/night_dimming"),
            "morning_brighten": s.value("schedule/morning_brighten", False, type=bool),
            "morning_brightness": s.value("schedule/morning_brightness"),
            "held_until": s.value("schedule/held_until"),
            "held_darkening": {},
            "wake_override_until": s.value("schedule/wake_override_until"),
            "wake_override": [],
            "day_brightness": {},
        }
        for i, key in enumerate(connected):
            slot = monitor_slot(key)
            if s.contains(f"schedule/held_darkening/{slot}"):
                data["held_darkening"][key] = s.value(f"schedule/held_darkening/{slot}")
            if s.contains(f"schedule/wake_override/{slot}"):
                data["wake_override"].append(key)
            # A monitor the schedule has not seen in this setup keeps its
            # setting as its daytime brightness, minus any darkening.
            if profile is not None and key in profile.day_brightness and self._restorable(i):
                day = profile.day_brightness[key]
                data["day_brightness"][key] = day
                if day != max(100, min(200 if self._hw_capable[i] else 100, day)):
                    self._kept_day[key] = day
        self._schedule_ctrl.load_state(data, self._now_datetime(), connected, dict(zip(connected, targets)),
                                       dict(zip(connected, self._hw_capable)))

    def _save_settings(self):
        if not self._profile_frozen:
            self._profiles.save(self._setup_id, self._current_profile())
            self.settings.setValue("schedule/connected",
                                   sorted(self._monitor_key(i) for i in range(len(self.monitor_names))))
            self.settings.setValue("schedule/driven", sorted(self._scheduled_keys))
        if self.warmth_slider is not None:
            self.settings.setValue("warmth/enabled", self.warmth_checkbox.isChecked())
            self.settings.setValue("warmth/level", self.warmth_slider.value())
        state = self._schedule_ctrl.export_state()
        s = self.settings
        for name in ("enabled", "paused", "wind_down_start", "night_start", "wake_start", "day_start",
                     "night_warmth", "night_dimming", "morning_brighten", "morning_brightness"):
            s.setValue(f"schedule/{name}", state[name])
        for name in ("paused_until", "held_until", "wake_override_until"):
            if state[name] is None:
                s.remove(f"schedule/{name}")
            else:
                s.setValue(f"schedule/{name}", state[name])
        s.remove("schedule/held_darkening")
        if state["held_until"] is not None:
            for monitor_key, value in state["held_darkening"].items():
                s.setValue(f"schedule/held_darkening/{monitor_slot(monitor_key)}", value)
        s.remove("schedule/wake_override")
        if state["wake_override_until"] is not None:
            for monitor_key in state["wake_override"]:
                s.setValue(f"schedule/wake_override/{monitor_slot(monitor_key)}", True)
        s.sync()

    def _current_profile(self):
        """The connected setup's preferences as they stand, with monitors
        still fading recorded at their destination."""
        profile = SetupProfile(link=None if self.link_checkbox is None else self.link_checkbox.isChecked())
        for i in range(len(self.monitor_names)):
            key = self._monitor_key(i)
            # A default is no preference: next time the monitor starts from
            # its reading instead.
            if not self._restorable(i) or key in self._placeholders:
                continue
            if key in self._kept_brightness:
                profile.brightness[key] = self._kept_brightness[key]
            elif self._fading(i):
                profile.brightness[key] = self._fade.target(i)
            else:
                profile.brightness[key] = self.sliders[i].value()
            if key in self._kept_day:
                profile.day_brightness[key] = self._kept_day[key]
            else:
                profile.day_brightness[key] = self._day_brightness[key]
        return profile

    def adjust_window_size(self):
        screen_width = QApplication.desktop().screenGeometry().width()
        self.layout().activate()
        self.setFixedSize(int(0.15 * screen_width), self.layout().sizeHint().height())

    def _fit_current_page(self):
        """Size the stack to the visible page; it otherwise takes the tallest one."""
        page = self._pages.currentWidget()
        # Unpolished labels have not taken their stylesheet fonts yet.
        page.ensurePolished()
        self._pages.setFixedHeight(page.sizeHint().height())

    def _on_page_changed(self, _index):
        self._fit_current_page()
        self.adjust_window_size()
        if self.isVisible():
            self.updatePosition()

    def _build_sliders(self, layout):
        # Page 0 holds the everyday controls; page 1 holds schedule settings.
        self._pages = QStackedWidget(self)
        main_page = QWidget(self._pages)
        self._pages.addWidget(main_page)
        layout.addWidget(self._pages)
        layout = QVBoxLayout(main_page)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(4)

        # The zone names apply to every slider, so they head the column once.
        zone_style = "color: #555555; font-size: 9px;"
        zone_row = QHBoxLayout()
        zone_row.setContentsMargins(0, 0, 0, 0)
        zone_row.setSpacing(0)
        for text, stretch in (("Artificial", 1), ("|", 0), ("Natural", 1)):
            zone_label = QLabel(text)
            zone_label.setAlignment(Qt.AlignCenter)
            zone_label.setStyleSheet(zone_style if stretch else "color: #333333; font-size: 9px;")
            zone_row.addWidget(zone_label, stretch)
        layout.addLayout(zone_row)
        layout.addSpacing(2)

        self.sliders = []
        self.primary_toggles = []
        multi = len(self.monitor_names) > 1

        for i, name in enumerate(self.monitor_names):
            hw = self._hw_capable[i]

            if multi:
                if i > 0:
                    layout.addSpacing(6)
                label = QLabel(name)
                label.setStyleSheet("color: #888888; font-size: 10px; margin: 0; padding: 0;")
                layout.addWidget(label)
                self.primary_toggles.append(self._add_primary_toggle(label, i))

            slider = BrightnessSlider(self, 0, 200, snap_to=100)
            slider.setValue(100)
            slider.setAccessibleName(f"Brightness for {name}")
            slider.setStyleSheet(_slider_style(_HW_GROOVE if hw else _OVERLAY_ONLY_GROOVE))
            slider.valueChanged[int].connect(lambda value, idx=i: self._snap_and_update(idx, value))
            layout.addWidget(slider)
            self.sliders.append(slider)

        self.link_checkbox = None
        if multi:
            self.link_checkbox = PanelCheckBox("Link Monitors")
            self.link_checkbox.setStyleSheet(_CHECKBOX_STYLE)
            # The setup's own choice is restored with its other preferences.
            self.link_checkbox.setChecked(True)
            self.link_checkbox.toggled.connect(lambda _: self._on_schedule_scope_changed())
            layout.addSpacing(6)
            layout.addWidget(self.link_checkbox)
        # Describing a value needs every slider and Link Monitors.
        for i, slider in enumerate(self.sliders):
            slider.set_describe(lambda value, idx=i: self._describe_brightness(idx, value))

        self.warmth_checkbox = None
        self.warmth_slider = None
        if self._gamma is not None:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            layout.addSpacing(4)
            self.warmth_checkbox = PanelCheckBox("Warmth")
            self.warmth_checkbox.setStyleSheet(_CHECKBOX_STYLE)
            self.warmth_slider = BrightnessSlider(self, 0, 100, describe=self._describe_warmth)
            self.warmth_slider.setAccessibleName("Screen warmth")
            self.warmth_slider.setStyleSheet(_slider_style(_WARMTH_GROOVE))
            row.addWidget(self.warmth_checkbox)
            row.addWidget(self.warmth_slider, 1)
            layout.addLayout(row)
            self._wire_warmth_controls()

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        layout.addSpacing(4)
        self.schedule_checkbox = PanelCheckBox("Schedule")
        self.schedule_checkbox.setStyleSheet(_CHECKBOX_STYLE)
        self.schedule_checkbox.setAccessibleName("Daily schedule")
        self.schedule_status_label = QLabel()
        self.schedule_status_label.setStyleSheet(_SMALL_LABEL_STYLE)
        self.schedule_resume_button = self._make_nav_button("Resume", "Resume schedule")
        self.schedule_resume_button.setToolTip("Go back to the scheduled warmth and brightness")
        self.schedule_resume_button.clicked.connect(self._resume_schedule)
        self.schedule_more_button = self._make_nav_button("›", "Schedule settings")
        self.schedule_more_button.clicked.connect(lambda: self._pages.setCurrentIndex(1))
        row.addWidget(self.schedule_checkbox)
        row.addWidget(self.schedule_status_label, 1)
        row.addWidget(self.schedule_resume_button)
        row.addWidget(self.schedule_more_button)
        layout.addLayout(row)
        self._pages.addWidget(self._build_schedule_page())
        self._fit_current_page()
        self._pages.currentChanged.connect(self._on_page_changed)
        self._wire_schedule_controls()

    def _add_primary_toggle(self, label, monitor_idx):
        """Place a primary toggle over the empty right end of a monitor's name
        label, so no other control moves or the panel grows."""
        name = self.monitor_names[monitor_idx]
        toggle = PrimaryToggle(label, name)
        toggle.setStyleSheet("font-size: 10px;")
        toggle.setAccessibleName(f"Primary monitor: {name}")
        toggle.clicked.connect(lambda _, idx=monitor_idx: self._on_primary_clicked(idx))
        row = QHBoxLayout(label)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        # The label's own size hint keeps deciding its height.
        row.setSizeConstraint(QLayout.SetNoConstraint)
        row.addStretch(1)
        row.addWidget(toggle, 0, Qt.AlignRight | Qt.AlignVCenter)
        return toggle

    @staticmethod
    def _make_nav_button(text, accessible_name):
        button = QPushButton(text)
        button.setStyleSheet(_NAV_BUTTON_STYLE)
        button.setCursor(Qt.PointingHandCursor)
        button.setAccessibleName(accessible_name)
        return button

    def _add_night_slider(self, grid, row, title, groove, describe):
        """A titled slider with its current value shown above its right end."""
        label = QLabel(title)
        label.setStyleSheet(_SMALL_LABEL_STYLE)
        value_label = QLabel()
        value_label.setStyleSheet(_VALUE_LABEL_STYLE)
        value_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        slider = BrightnessSlider(self, 0, 100, describe=describe)
        slider.setAccessibleName(title)
        slider.setStyleSheet(_slider_style(groove))
        grid.addWidget(label, row, 0, 1, 2)
        grid.addWidget(value_label, row, 2, 1, 2)
        grid.addWidget(slider, row + 1, 0, 1, 4)
        return slider, value_label

    def _build_schedule_page(self):
        page = QWidget(self._pages)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(2)
        back_button = self._make_nav_button("‹", "Back")
        back_button.clicked.connect(lambda: self._pages.setCurrentIndex(0))
        title = QLabel("Schedule")
        title.setStyleSheet("color: #aaaaaa; font-size: 11px;")
        header.addWidget(back_button)
        header.addWidget(title)
        header.addStretch(1)
        layout.addLayout(header)

        self.schedule_page_checkbox = PanelCheckBox("Warm and dim the screen every evening")
        self.schedule_page_checkbox.setStyleSheet(_CHECKBOX_STYLE)
        self.schedule_page_checkbox.setAccessibleName("Daily schedule")
        layout.addWidget(self.schedule_page_checkbox)

        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(6)
        self.wind_down_start_edit = self._make_time_edit("Wind down starts at")
        self.night_start_edit = self._make_time_edit("Wind down ends at")
        self.wake_start_edit = self._make_time_edit("Wake up starts at")
        self.day_start_edit = self._make_time_edit("Wake up ends at")
        for row, (text, start, end) in enumerate((
                ("Wind down", self.wind_down_start_edit, self.night_start_edit),
                ("Wake up", self.wake_start_edit, self.day_start_edit))):
            label = QLabel(text)
            label.setStyleSheet(_SMALL_LABEL_STYLE)
            to_label = QLabel("to")
            to_label.setStyleSheet(_SMALL_LABEL_STYLE)
            grid.addWidget(label, row, 0)
            grid.addWidget(start, row, 1)
            grid.addWidget(to_label, row, 2)
            grid.addWidget(end, row, 3)

        self.night_warmth_slider = None
        self.night_warmth_value_label = None
        if self._gamma is not None:
            self.night_warmth_slider, self.night_warmth_value_label = self._add_night_slider(
                grid, 2, "Night warmth", _WARMTH_GROOVE, lambda value: f"{warmth_kelvin(value / 100)}K")
        self.night_brightness_slider, self.night_brightness_value_label = self._add_night_slider(
            grid, 4, "Night dimming", _NIGHT_BRIGHTNESS_GROOVE, self._describe_night_dimming)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addLayout(grid)

        self.morning_brighten_checkbox = PanelCheckBox("Brighten back in the morning")
        self.morning_brighten_checkbox.setStyleSheet(_CHECKBOX_STYLE)
        self.morning_brighten_checkbox.setToolTip(
            "During wake up, bring each screen to the morning brightness below. "
            "Off: the schedule only ever darkens.")
        layout.addWidget(self.morning_brighten_checkbox)
        morning_grid = QGridLayout()
        morning_grid.setHorizontalSpacing(6)
        morning_grid.setVerticalSpacing(6)
        self.morning_brightness_slider, self.morning_brightness_value_label = self._add_night_slider(
            morning_grid, 0, "Morning brightness", _HW_GROOVE, self._describe_morning_brightness)
        layout.addLayout(morning_grid)

        self.schedule_warning_label = QLabel("Wake up must start after wind down ends.")
        self.schedule_warning_label.setStyleSheet(_WARNING_LABEL_STYLE)
        # Keep its room so showing it never outgrows the panel's fixed height.
        policy = self.schedule_warning_label.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.schedule_warning_label.setSizePolicy(policy)
        self.schedule_warning_label.hide()
        layout.addWidget(self.schedule_warning_label)
        layout.addStretch(1)
        return page

    def _make_time_edit(self, accessible_name):
        edit = PanelTimeEdit()
        edit.setDisplayFormat(QLocale.system().timeFormat(QLocale.ShortFormat))
        edit.setButtonSymbols(QAbstractSpinBox.NoButtons)
        edit.setAlignment(Qt.AlignCenter)
        edit.setStyleSheet(_TIME_EDIT_STYLE)
        edit.setAccessibleName(accessible_name)
        if self._panel_typing is not None:
            self._panel_typing.watch(edit.lineEdit())
        return edit

    def _clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                self._clear_layout(item.layout())

    @staticmethod
    def _screen_signature():
        return tuple((s.name(), s.model(), s.serialNumber(), s.geometry().getRect()) for s in QApplication.screens())

    def _on_screens_changed(self, settle_ms=None):
        """A connection changed: lift any full black at once, commit and
        freeze the setup's preferences, stop a fade, and detect monitors
        again once connections stay quiet (each change restarts the wait)."""
        self._redetect_attempts = 0
        self._suspend_blackouts()
        if not self._profile_frozen:
            self._save_settings()
            self._profile_frozen = True
        self._stop_fade()
        self._settling_signature = self._screen_signature()
        self._refresh_timer.start(self._SETTLE_MS if settle_ms is None else settle_ms)

    def _check_screens(self):
        signature = self._screen_signature()
        if self._refresh_timer.isActive():
            if signature != self._settling_signature:
                self._on_screens_changed()
            return
        was_provisional = self._provisional
        backend_changed = self._backend is not None and self._backend.monitors_changed()
        if self._screens != signature:
            self._on_screens_changed()
        elif backend_changed:
            # Finished background detection needs no settling.
            self._on_screens_changed(0 if was_provisional else None)

    def _schedule_redetect_retry(self):
        failed = [n for n in self.monitor_names
                  if self._backend and self._backend.hardware_probe_failed(n)]
        if failed and self._redetect_attempts < self._REDETECT_MAX_ATTEMPTS:
            self._redetect_timer.start()
        else:
            self._redetect_timer.stop()

    def _retry_detection(self):
        # Rebuilding the panel under the user's pointer would drop a drag.
        if self.isVisible():
            self._redetect_timer.start()
            return
        if self._refresh_timer.isActive():
            # Connections are still changing; their refresh detects again.
            return
        self._redetect_attempts += 1
        self._refresh_monitors(f"Retrying hardware brightness detection "
                               f"({self._redetect_attempts}/{self._REDETECT_MAX_ATTEMPTS})")

    def _redetect_after_failed_write(self, monitor_idx):
        """Detect monitors again, at most once per cooldown. Returns False
        during the cooldown so the caller treats the reading as an ordinary
        external change."""
        now = time.monotonic()
        if now - self._last_redetect_at < self._FAILED_WRITE_REDETECT_COOLDOWN_S:
            return False
        if any(s.isSliderDown() for s in self.sliders):
            # Polling sees the same mismatch again once the drag ends.
            return True
        self._last_redetect_at = now
        self._redetect_attempts = 0
        name = self.monitor_names[monitor_idx]
        if not self._refresh_timer.isActive():
            QTimer.singleShot(0, lambda: self._refresh_monitors(
                f"Brightness change on {name} did not take effect"))
        return True

    def _refresh_monitors(self, reason):
        log.info("%s, refreshing monitors", reason)
        self._refresh_timer.stop()
        self._save_settings()
        self._stop_fade()
        # Names of identical monitors depend on enumeration order, so their
        # values could land on the other one.
        values_before = {}
        software_only = set()
        for i, slider in enumerate(self.sliders):
            key = self._monitor_key(i)
            if self._restorable(i) and key not in self._placeholders:
                values_before[key] = slider.value()
                if not self._hw_capable[i]:
                    software_only.add(key)
        linked_before = None if self.link_checkbox is None else self.link_checkbox.isChecked()

        for overlay in self.overlays:
            overlay.close()

        # Flush and stop the old backend's writer thread so its queued writes
        # cannot land after the new backend's.
        if self._backend:
            self._backend.cleanup()
        # The display set changed: put back the old displays' ramps and
        # capture fresh ones for the new set.
        if self._gamma is not None:
            self._gamma.restore()
        self._gamma = get_gamma_controller()
        self._detect_monitors()
        self._create_overlays()

        layout = self.layout()
        self._clear_layout(layout)
        self._build_sliders(layout)

        self.adjust_window_size()
        self._restore_settings(values_before, linked_before)
        # A previously software-only slider can already be at its destination.
        # Without a value change, the newly available backlight would never
        # be set and its first poll would erase the restored software dimming.
        for i, slider in enumerate(self.sliders):
            if (self._hw_capable[i] and self._restorable(i) and self._monitor_key(i) in software_only
                    and slider.value() <= 100 and not self._fading(i)):
                self._set_hardware_brightness(self.min_brightness, self.monitor_names[i])

        self._poll_timer.stop()
        if any(self._hw_capable):
            self._poll_timer.start()
        self._schedule_redetect_retry()
        self._gamma_timer.stop()
        if self._gamma is not None:
            self._gamma_timer.start()

        # Reconcile key interception against the new monitor set. We do not
        # construct the interceptor here if it was never created at startup —
        # only refresh its intercept state if it already exists.
        if self._key_interceptor is not None:
            self._update_key_intercept_state()

    def initUI(self):
        layout = QVBoxLayout()
        # Leave room for the outline drawn in paintEvent.
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)

        self._build_sliders(layout)

        self.setStyleSheet("background-color: #111111;")
        self.setLayout(layout)

        self.adjust_window_size()

        self.setWindowFlags(self._ui.app_window_flags)

        self.setWindowTitle('FlexLux')
        self.setWindowIcon(QIcon(resource_path('assets/icon.png')))

        # System tray setup
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(QIcon(resource_path('assets/icon.png')))

        self.tray_menu = QMenu()
        self.autostart_action = QAction("Launch at Startup", self)
        self.autostart_action.setCheckable(True)
        self.autostart_action.setChecked(autostart.is_enabled())
        self.autostart_action.triggered.connect(self._toggle_autostart)
        self.about_action = QAction("About", self)
        self.about_action.triggered.connect(self._show_about)
        self.reset_action = QAction("Reset Settings", self)
        self.reset_action.triggered.connect(self._reset_settings)
        self.gamma_unlock_action = QAction("Allow Stronger Warmth...", self)
        self.gamma_unlock_action.triggered.connect(self._unlock_gamma_range)
        self.gamma_unlock_action.setVisible(False)
        self.schedule_action = QAction("Daily Schedule", self)
        self.schedule_action.setCheckable(True)
        self.schedule_action.triggered.connect(self._set_schedule_enabled)
        self.resume_schedule_action = QAction("Resume Schedule", self)
        self.resume_schedule_action.triggered.connect(self._resume_schedule)
        self.resume_schedule_action.setVisible(False)
        # Reachable from a screen that is still readable when another is black.
        self.restore_dark_action = QAction("Restore Black Screens", self)
        self.restore_dark_action.triggered.connect(self._restore_blacked_out)
        self.restore_dark_action.setVisible(False)
        self.quit_action = QAction("Quit", self)
        self.quit_action.triggered.connect(QApplication.instance().quit)
        self.tray_menu.addAction(self.restore_dark_action)
        self.tray_menu.addAction(self.schedule_action)
        self.tray_menu.addAction(self.resume_schedule_action)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.autostart_action)
        self.tray_menu.addAction(self.about_action)
        self.tray_menu.addAction(self.reset_action)
        self.tray_menu.addAction(self.gamma_unlock_action)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.quit_action)
        if not self._ui.use_manual_tray_menu:
            self.tray_icon.setContextMenu(self.tray_menu)

        self.tray_icon.show()
        self.tray_icon.activated.connect(self.on_tray_icon_activated)

        if self._ui.use_event_filter:
            QApplication.instance().installEventFilter(self)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QColor("#3a3a3a"))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))

    def _set_hardware_brightness(self, value, display):
        """Set hardware brightness (0-100) using the platform-appropriate backend."""
        if not self._backend:
            return
        if display in self._hw_read and abs(value - self._hw_read[display]) > self._POLL_THRESHOLD:
            now = time.monotonic()
            check = self._hw_write_check.get(display)
            if check is None or now - check[1] > self._WRITE_CHECK_WINDOW_S:
                self._hw_write_check[display] = (self._hw_read[display], now)
        self._backend.set_brightness(value, display=display)

    def _get_hardware_brightness(self, display):
        """Read current hardware brightness (0-100), or None if unavailable."""
        if not self._backend:
            return None
        try:
            return self._backend.get_brightness(display=display)
        except Exception as e:
            log.debug("Could not read brightness for %s: %s", display, e)
            return None

    def _expected_hw_from_slider(self, monitor_idx):
        """Compute expected hardware brightness from current slider position."""
        value = self.sliders[monitor_idx].value()
        if value <= 100:
            return self.min_brightness
        brightness_percent = (value - 100) / 100
        return int(self.min_brightness + (self.max_brightness - self.min_brightness) * brightness_percent)

    def _slider_from_hw(self, hw_brightness):
        """Convert hardware brightness (0-100) to slider value (100-200)."""
        if hw_brightness <= self.min_brightness:
            return 100
        percent = (hw_brightness - self.min_brightness) / (self.max_brightness - self.min_brightness)
        return 100 + int(round(percent * 100))

    def _set_poll_speed(self, fast=False):
        """Switch between fast (panel open) and slow (background) polling."""
        if not hasattr(self, '_poll_timer'):
            return
        interval = self._POLL_INTERVAL_FAST_MS if fast else self._POLL_INTERVAL_MS
        self._poll_timer.setInterval(interval)
        if any(self._hw_capable):
            self._poll_timer.start()

    def _poll_brightness(self):
        """Detect external brightness changes and update sliders accordingly."""
        settling = time.monotonic() - self._schedule_moved_hw_at < self._SCHEDULE_POLL_GRACE_S
        user_key = time.monotonic() - self._user_key_at < self._USER_KEY_WINDOW_S
        for i, name in enumerate(self.monitor_names):
            if not self._hw_capable[i] or settling or self._fading(i):
                continue
            actual = self._get_hardware_brightness(name)
            if actual is None:
                continue
            self._hw_read[name] = actual
            key = self._monitor_key(i)
            if key in self._placeholders:
                self._adopt_first_reading(i, actual)
                continue
            expected = self._expected_hw_from_slider(i)
            if abs(actual - expected) <= self._POLL_THRESHOLD:
                self._hw_write_check.pop(name, None)
                continue

            check = self._hw_write_check.get(name)
            if (check is not None and time.monotonic() - check[1] <= self._WRITE_CHECK_WINDOW_S
                    and abs(actual - check[0]) <= self._POLL_THRESHOLD
                    and self._redetect_after_failed_write(i)):
                return
            self._hw_write_check.pop(name, None)

            new_slider = self._slider_from_hw(actual)
            log.info("External brightness change on %s: expected hw=%d, actual=%d, slider -> %d",
                     name, expected, actual, new_slider)

            # Linking and the schedule are left alone: the change may be the
            # OS's own (auto-brightness), not the user's. Only a brightness
            # key just pressed can pause the schedule.
            self.sliders[i].blockSignals(True)
            self.sliders[i].setValue(new_slider)
            self.sliders[i].blockSignals(False)

            self._on_manual_brightness(i, pause=user_key)
            self._apply_artificial_dimming(i)
            self._refresh_blackouts()

            self._save_timer.start()

        self._update_key_intercept_state()

    def _adopt_first_reading(self, monitor_idx, reading):
        """A monitor showing only a default got its first hardware reading
        (background reads): start from it as from a reading at detection,
        rather than as a change on the monitor."""
        key = self._monitor_key(monitor_idx)
        value = self._slider_from_hw(reading)
        log.info("First brightness reading for %s: slider -> %d", self.monitor_names[monitor_idx], value)
        self._placeholders.discard(key)
        slider = self.sliders[monitor_idx]
        slider.blockSignals(True)
        slider.setValue(value)
        slider.blockSignals(False)
        self._day_brightness[key] = max(100, value)
        self._apply_artificial_dimming(monitor_idx)
        self._refresh_blackouts()
        self._save_timer.start()
        QTimer.singleShot(0, self._schedule_step)

    def _notify_accessibility_permission(self):
        """One-time non-blocking tray notification prompting for Accessibility.

        Shown at most once per app run, only on macOS, only when the
        interceptor failed specifically due to a missing Accessibility grant.
        """
        if self._accessibility_notified:
            return
        self._accessibility_notified = True
        self.tray_icon.showMessage(
            "FlexLux: Accessibility permission needed",
            "Grant FlexLux Accessibility under System Settings > Privacy & "
            "Security > Accessibility to enable brightness-key support.",
            QSystemTrayIcon.Warning, 5000)

    def _update_key_intercept_state(self):
        """Update which brightness key directions the interceptor should suppress.

        Keys are intercepted if ANY hardware-capable monitor's state requires
        it: down is intercepted whenever any such slider is at or below the
        overlay/hardware boundary (software handles dimming), and up is
        intercepted whenever any such slider is in the overlay zone (so the OS
        does not fight the overlay by raising hardware brightness).
        """
        if not self._key_interceptor:
            return
        intercept_down = False
        intercept_up = False
        for i, name in enumerate(self.monitor_names):
            if not self._hw_capable[i]:
                continue
            value = self.sliders[i].value()
            if value < 100:
                intercept_up = True
            if value <= 100:
                intercept_down = True
        self._key_interceptor.set_state(intercept_down, intercept_up)

    def _on_brightness_key(self, direction, intercepted):
        """Handle a brightness key press detected by the event tap."""
        if intercepted:
            linked = self.link_checkbox is not None and self.link_checkbox.isChecked()
            for i, name in enumerate(self.monitor_names):
                if not self._hw_capable[i]:
                    continue
                value = self.sliders[i].value()
                # Only monitors in the artificial zone move: the key never
                # brings a brighter monitor down to the boundary.
                if direction == "down":
                    if value > 100:
                        continue
                    new_value = max(self._KEY_MIN_VALUE, value - self._KEY_STEP)
                else:
                    if value >= 100:
                        continue
                    new_value = min(100, value + self._KEY_STEP)
                # When monitors are linked, _snap_and_update propagates the
                # value to every other slider, so driving one is enough and
                # avoids the propagation loop double-applying the step.
                self.sliders[i].setValue(new_value)
                if linked:
                    return
        else:
            # The OS changed hardware brightness itself. Wait briefly for the
            # new value to settle on the hardware before polling it back so we
            # read the post-key state rather than a mid-transition one.
            self._user_key_at = time.monotonic()
            QTimer.singleShot(200, self._poll_brightness)

    _POLL_INTERVAL_MS = 5000
    _POLL_INTERVAL_FAST_MS = 500
    _POLL_THRESHOLD = 3
    _KEY_STEP = 6
    # Keys stop at the readable floor; only the slider reaches full black.
    _KEY_MIN_VALUE = 1
    # A reading this soon after a brightness key the OS handled is the user's.
    _USER_KEY_WINDOW_S = 3
    _SETTLE_MS = 3000
    _FADE_DURATION_S = 20
    _FADE_INTERVAL_MS = 200
    # How bright another monitor must be for one at zero to go fully black.
    _BLACKOUT_PEER_MIN = 40
    _GAMMA_REAPPLY_INTERVAL_MS = 2000
    _WARMTH_DEFAULT_LEVEL = 40
    _SCHEDULE_CHECK_INTERVAL_MS = 15000
    _SCHEDULE_SLEW_INTERVAL_MS = 200
    # Per slew tick: the default night warmth (2500K) arrives in about nine
    # seconds, and a full 100-step brightness change in ten.
    _SCHEDULE_WARMTH_STEP = 0.008
    _SCHEDULE_BRIGHTNESS_STEP = 2
    # Hardware brightness lags scheduled writes, so polling ignores
    # differences for this long after one rather than calling them manual.
    _SCHEDULE_POLL_GRACE_S = 10
    _SCREEN_CHECK_INTERVAL_MS = 3000
    _REDETECT_RETRY_MS = 30000
    _REDETECT_MAX_ATTEMPTS = 10
    # A reading within this long of FlexLux's write that still shows the
    # brightness from before it means the write went nowhere.
    _WRITE_CHECK_WINDOW_S = 30
    _FAILED_WRITE_REDETECT_COOLDOWN_S = 60

    def _snap_and_update(self, monitor_idx, value):
        if not self._hw_capable[monitor_idx] and value > 100:
            self.sliders[monitor_idx].setValue(100)
            return
        if not self._driving:
            self._cancel_fade_for(monitor_idx)
            key = self._monitor_key(monitor_idx)
            self._kept_brightness.pop(key, None)
            self._kept_day.pop(key, None)
            self._on_manual_brightness(monitor_idx)
        self._on_slider_changed(monitor_idx, value)
        if self.link_checkbox and self.link_checkbox.isChecked() and not self._syncing:
            self._syncing = True
            for i, s in enumerate(self.sliders):
                if i != monitor_idx:
                    clamped = min(value, 200 if self._hw_capable[i] else 100)
                    s.setValue(clamped)
            self._syncing = False

    _MAX_ARTIFICIAL_DARKNESS = 0.9
    _MIN_ORDINARY_GAMMA = 0.1

    @classmethod
    def _overlay_alpha_for_value(cls, value, black=False):
        """Compute overlay alpha (0-229, or 255 when black) for a slider value."""
        if black:
            return 255
        if value >= 100:
            return 0
        darkness_percent = (100 - max(0, value)) / 100
        return int(darkness_percent * cls._MAX_ARTIFICIAL_DARKNESS * 255)

    def _recalc_overlay(self, overlay_idx):
        """Set an overlay's transparency to the darkest value across all monitors sharing it."""
        max_alpha = 0
        for i, ov_idx in enumerate(self._overlay_for_monitor):
            if ov_idx == overlay_idx:
                alpha = self._overlay_alpha_for_value(self.sliders[i].value(), self._blacked_out(i))
                max_alpha = max(max_alpha, alpha)
        self.overlays[overlay_idx].setTransparency(max_alpha)

    @classmethod
    def _gamma_level_for_value(cls, value, black=False):
        """Compute gamma output level (0.0-1.0) for a slider value.

        The same safe floor and linear curve as the overlay (1.0 at 100 down
        to 0.1 at 0) keep the screen readable. black: a monitor at 0 while
        another stays readable on a screen of its own.
        """
        if black:
            return 0.0
        if value >= 100:
            return 1.0
        clamped = max(0, value)
        return cls._MIN_ORDINARY_GAMMA + (1.0 - cls._MIN_ORDINARY_GAMMA) * (clamped / 100)

    def _fallback_monitor_to_overlay(self, monitor_idx):
        key = self._gamma_keys[monitor_idx]
        if key is None:
            return
        if not self._gamma.clear_dimming(key):
            log.warning("Waiting for gamma reset on %s before using overlay", self.monitor_names[monitor_idx])
            return
        log.warning("Gamma dimming rejected for %s; falling back to overlay",
                    self.monitor_names[monitor_idx])
        self._gamma_keys[monitor_idx] = None
        self._apply_artificial_dimming(monitor_idx)

    def _fallback_rejected_gamma_dimming(self):
        if self._gamma is None:
            return
        for i, key in enumerate(self._gamma_keys):
            if key is not None and self._gamma.dimming_rejected(key):
                self._fallback_monitor_to_overlay(i)

    def _describe_brightness(self, monitor_idx, value):
        """What a brightness slider's value does to its monitor, in words."""
        if value > 100:
            return f"Brightness {value - 100}%"
        if value == 100:
            return "Lowest brightness, not dimmed" if self._hw_capable[monitor_idx] else "Not dimmed"
        if self._blacked_out(monitor_idx):
            return "Off"
        key = self._gamma_keys[monitor_idx]
        if key is None and self._screen_for_monitor(monitor_idx) is None:
            return "Not dimmed: FlexLux cannot tell which screen shows this monitor"
        darker = round(self._overlay_alpha_for_value(value) / 255 * 100)
        if value == 0 and darker < 100:
            return f"{darker}% darker, the darkest that keeps the screen readable"
        return f"{darker}% darker"

    def _describe_warmth(self, value):
        if not self.warmth_checkbox.isChecked():
            return "Off"
        return f"{warmth_kelvin(value / 100)}K"

    def _describe_night_dimming(self, value):
        darker = round(self._overlay_alpha_for_value(value) / 255 * 100)
        return f"{darker}% darker" if darker else "Not dimmed"

    def _describe_morning_brightness(self, value):
        if self._schedule_ctrl.morning_brighten:
            return f"{value}%"
        return f"{value}%, unused while Brighten back in the morning is off"

    def _apply_artificial_dimming(self, monitor_idx):
        # Runs after every change to the value or to whether it goes black,
        # including changes made with the slider's signals blocked.
        self.sliders[monitor_idx].update_value_text()
        value = self.sliders[monitor_idx].value()
        key = self._gamma_keys[monitor_idx]
        if key is not None:
            level = self._gamma_level_for_value(value, black=self._blacked_out(monitor_idx))
            if not self._gamma.set_dimming(key, level):
                self._fallback_monitor_to_overlay(monitor_idx)
            return
        ov_idx = self._overlay_for_monitor[monitor_idx]
        if ov_idx is None:
            if self._overlay_alpha_for_value(value) == 0:
                return
            ov_idx = self._ensure_overlay_for_monitor(monitor_idx)
            if ov_idx is None:
                return
        self._recalc_overlay(ov_idx)

    def _reapply_gamma(self):
        failed = self._gamma.reapply()
        for i, key in enumerate(self._gamma_keys):
            if key in failed and self.sliders[i].value() < 100:
                self._fallback_monitor_to_overlay(i)

    def _wire_warmth_controls(self):
        self.warmth_slider.setRange(0, 100)
        self.warmth_slider.setValue(self._WARMTH_DEFAULT_LEVEL)
        self._update_warmth_tooltip()
        self.warmth_checkbox.toggled.connect(self._on_warmth_toggled)
        self.warmth_slider.valueChanged[int].connect(self._on_warmth_level_changed)

    def _set_warmth_controls(self, enabled, level):
        """Set warmth widgets without their change handlers, then apply once."""
        level = max(0, min(100, level))
        self._show_warmth(enabled, level)
        self._warmth_strength = level / 100 if enabled else 0.0
        self._apply_warmth()

    def _show_warmth(self, enabled, level):
        self.warmth_checkbox.blockSignals(True)
        self.warmth_slider.blockSignals(True)
        self.warmth_checkbox.setChecked(enabled)
        self.warmth_slider.setValue(level)
        self.warmth_checkbox.blockSignals(False)
        self.warmth_slider.blockSignals(False)
        self._update_warmth_tooltip()

    def _update_warmth_tooltip(self):
        self.warmth_slider.update_value_text()

    def _on_warmth_toggled(self, checked):
        self._update_warmth_tooltip()
        self._on_manual_warmth()
        self._warmth_strength = self.warmth_slider.value() / 100 if checked else 0.0
        self._apply_warmth()
        self._save_timer.start()

    def _on_warmth_level_changed(self, _value):
        self._update_warmth_tooltip()
        # Moving the slider means the user wants warmth on.
        if not self.warmth_checkbox.isChecked():
            self.warmth_checkbox.setChecked(True)
            return
        self._on_manual_warmth()
        self._warmth_strength = self.warmth_slider.value() / 100
        self._apply_warmth()
        self._save_timer.start()

    def _apply_warmth(self):
        if not self._gamma.set_warmth(warmth_rgb(self._warmth_strength), self._warmth_targets()):
            self._offer_gamma_unlock()
            self._fallback_rejected_gamma_dimming()

    def _set_scheduled_warmth(self, strength):
        # Once scheduled warmth reaches zero, the slider shows the night level
        # so checking Warmth by hand during the day gives a useful tint.
        level = round(strength * 100) if strength > 0 else self._schedule_ctrl.night_warmth
        self._show_warmth(strength > 0, level)
        self._warmth_strength = strength
        self._apply_warmth()
        self._save_timer.start()

    def _set_scheduled_brightness(self, monitor_idx, value):
        slider = self.sliders[monitor_idx]
        slider.blockSignals(True)
        slider.setValue(value)
        slider.blockSignals(False)
        self._on_slider_changed(monitor_idx, value)
        if self._hw_capable[monitor_idx]:
            self._schedule_moved_hw_at = time.monotonic()

    @staticmethod
    def _minutes(qtime):
        return qtime.hour() * 60 + qtime.minute()

    @staticmethod
    def _time_from_minutes(minutes):
        return QTime(minutes // 60 % 24, minutes % 60)

    @staticmethod
    def _now_datetime():
        return datetime.now()

    def _schedule_phase(self):
        return self._schedule_ctrl.phase_and_progress(self._now_datetime())

    def _slider_values(self):
        return {self._monitor_key(i): s.value() for i, s in enumerate(self.sliders)}

    def _hw_by_key(self):
        return {self._monitor_key(i): hw for i, hw in enumerate(self._hw_capable)}

    def _driven_indices(self):
        """Scheduled monitors the schedule may move now: a monitor fading to
        its setup's saved value finishes the fade first."""
        return [i for i in self._scheduled_indices() if not self._fading(i)]

    def _schedule_time_edits(self):
        return (self.wind_down_start_edit, self.night_start_edit, self.wake_start_edit, self.day_start_edit)

    def _wire_schedule_controls(self):
        self.schedule_checkbox.toggled.connect(self._set_schedule_enabled)
        self.schedule_page_checkbox.toggled.connect(self._set_schedule_enabled)
        for edit in self._schedule_time_edits():
            edit.committed.connect(self._on_schedule_times_edited)
        if self.night_warmth_slider is not None:
            self.night_warmth_slider.valueChanged[int].connect(self._on_night_warmth_changed)
        self.night_brightness_slider.valueChanged[int].connect(self._on_night_brightness_changed)
        self.morning_brighten_checkbox.toggled.connect(self._on_morning_brighten_toggled)
        self.morning_brightness_slider.valueChanged[int].connect(self._on_morning_brightness_changed)

    def _sync_schedule_widgets(self):
        """Show the schedule state in the panel without triggering handlers."""
        widgets = [self.schedule_checkbox, self.schedule_page_checkbox, self.night_brightness_slider,
                   self.morning_brighten_checkbox, self.morning_brightness_slider,
                   *self._schedule_time_edits()]
        if self.night_warmth_slider is not None:
            widgets.append(self.night_warmth_slider)
        for widget in widgets:
            widget.blockSignals(True)
        ctrl = self._schedule_ctrl
        self.schedule_checkbox.setChecked(ctrl.enabled)
        self.schedule_page_checkbox.setChecked(ctrl.enabled)
        times = (ctrl.schedule.wind_down_start, ctrl.schedule.night_start,
                 ctrl.schedule.wake_start, ctrl.schedule.day_start)
        for edit, minutes in zip(self._schedule_time_edits(), times):
            edit.setTime(self._time_from_minutes(minutes))
        if self.night_warmth_slider is not None:
            self.night_warmth_slider.setValue(ctrl.night_warmth)
        self.night_brightness_slider.setValue(ctrl.night_brightness)
        self.morning_brighten_checkbox.setChecked(ctrl.morning_brighten)
        self.morning_brightness_slider.setValue(ctrl.morning_brightness)
        for widget in widgets:
            widget.blockSignals(False)
        self._show_schedule_warning(False)
        self._update_night_labels()
        self._update_schedule_status()

    def _update_night_labels(self):
        ctrl = self._schedule_ctrl
        if self.night_warmth_slider is not None:
            kelvin = warmth_kelvin(ctrl.night_warmth / 100)
            self.night_warmth_value_label.setText(f"{kelvin}K")
            self.night_warmth_slider.update_value_text()
        self.night_brightness_slider.update_value_text()
        self.night_brightness_value_label.setText(self._describe_night_dimming(ctrl.night_brightness))
        self.morning_brightness_value_label.setText(
            f"{ctrl.morning_brightness}%" if ctrl.morning_brighten else f"{ctrl.morning_brightness}% (off)")
        self.morning_brightness_slider.update_value_text()

    def _update_schedule_status(self):
        ctrl = self._schedule_ctrl
        paused = ctrl.enabled and ctrl.paused
        self.schedule_status_label.setText(ctrl.status_text(self._now_datetime()))
        self.schedule_resume_button.setVisible(paused)
        self.schedule_action.setChecked(ctrl.enabled)
        self.resume_schedule_action.setVisible(paused)
        locale = QLocale.system()
        times = [locale.toString(self._time_from_minutes(m), QLocale.ShortFormat)
                 for m in (ctrl.schedule.wind_down_start, ctrl.schedule.night_start,
                           ctrl.schedule.wake_start, ctrl.schedule.day_start)]
        self.schedule_more_button.setToolTip(
            f"Wind down {times[0]}–{times[1]}  ·  Wake up {times[2]}–{times[3]}")

    def _set_schedule_enabled(self, enabled):
        if not self._schedule_ctrl.set_enabled(enabled, self._now_datetime(), self._slider_values()):
            return
        if not enabled:
            # Turning the schedule off leaves the screen as it is, so it never
            # jumps to full brightness or neutral color at night.
            self._slew_timer.stop()
        log.info("Daily schedule %s", "enabled" if enabled else "disabled")
        self._sync_schedule_widgets()
        self._save_timer.start()
        self._schedule_step()

    def _on_schedule_times_edited(self, *_):
        schedule = DailySchedule(*(self._minutes(edit.time()) for edit in self._schedule_time_edits()))
        if not schedule.is_valid():
            self._show_schedule_warning(True)
            return
        self._show_schedule_warning(False)
        self._schedule_ctrl.set_schedule(schedule, self._now_datetime(), self._slider_values())
        self._save_timer.start()
        self._schedule_step()

    def _show_schedule_warning(self, shown):
        """Refused times keep the saved schedule; Escape or closing the panel
        puts the saved times back in the fields."""
        self.schedule_warning_label.setVisible(shown)
        message = f"{self.schedule_warning_label.text()} Press Escape to restore the saved times." if shown else ""
        for edit in self._schedule_time_edits():
            edit.set_invalid(message)

    def _on_night_warmth_changed(self, value):
        self._schedule_ctrl.set_night_warmth(value)
        self._update_night_labels()
        self._save_timer.start()
        self._schedule_step()

    def _on_night_brightness_changed(self, value):
        driven = [self._monitor_key(i) for i in self._driven_indices()]
        self._schedule_ctrl.set_night_brightness(value, self._now_datetime(), driven,
                                                 self._slider_values(), self._hw_by_key())
        self._update_night_labels()
        self._save_timer.start()
        self._schedule_step()

    def _on_morning_brighten_toggled(self, enabled):
        self._schedule_ctrl.set_morning_brighten(enabled)
        self._update_night_labels()
        self._save_timer.start()
        self._schedule_step()

    def _on_morning_brightness_changed(self, value):
        self._schedule_ctrl.set_morning_brightness(value)
        self._update_night_labels()
        self._save_timer.start()
        self._schedule_step()

    def _primary_index(self):
        """Only a uniquely identifiable monitor can be primary."""
        if self.link_checkbox is None or self._primary_id is None or self._identities.count(self._primary_id) != 1:
            return None
        return self._identities.index(self._primary_id)

    def _schedule_limited_to(self):
        """Index of the one monitor the schedule and Warmth drive, or None
        when they drive every monitor: monitors linked, or no primary."""
        if self.link_checkbox is None or self.link_checkbox.isChecked():
            return None
        return self._primary_index()

    def _scheduled_indices(self):
        primary = self._schedule_limited_to()
        if primary is None:
            return list(range(len(self.monitor_names)))
        return [primary]

    def _keys_in_schedule(self):
        return {self._monitor_key(i) for i in self._scheduled_indices()}

    def _warmth_targets(self):
        """Gamma keys that Warmth tints."""
        primary = self._schedule_limited_to()
        if primary is None:
            return self._gamma.keys()
        key = self._warmth_keys[primary]
        if key is None:
            # Without a known output for the primary, its warmth cannot be
            # kept off the other displays, so every display is tinted (the
            # primary's tooltip says so).
            return self._gamma.keys()
        if key not in self._gamma.keys():
            # The primary's output is known but its gamma is unavailable
            # (logged at detection): tint nothing rather than the others.
            return []
        return [key]

    def _on_primary_clicked(self, monitor_idx):
        name = self.monitor_names[monitor_idx]
        if self._profile_frozen:
            # The setup is not settled, so the choice could land on the wrong one.
            log.info("Primary not changed while monitors are being detected")
            self._update_primary_toggles()
            return
        if monitor_idx == self._primary_index():
            # Clicking the primary again clears the choice.
            self._primary_id = None
            self.settings.remove(self._primary_key)
            log.info("Primary monitor cleared")
        elif self._identity_is_unique(monitor_idx):
            self._primary_id = self._identities[monitor_idx]
            self.settings.setValue(self._primary_key, self._primary_id)
            log.info("Primary monitor set to %s (%s)", name, self._primary_id)
        else:
            log.info("%s cannot be primary: no unique identity", name)
            self._update_primary_toggles()
            return
        # Commit the choice before a quick quit or unplug. Automatic saves
        # during detection must never change any setup's choice.
        self.settings.sync()
        self._on_schedule_scope_changed()

    def _on_schedule_scope_changed(self):
        """Hand monitors to or from the schedule after Link Monitors or the
        primary changes, and move warmth to the displays it now targets."""
        before = self._scheduled_keys
        self._scheduled_keys = self._keys_in_schedule()
        self._update_primary_toggles()
        self._hand_over(before, {self._monitor_key(i) for i in range(len(self.monitor_names))})
        if self.warmth_slider is not None:
            self._apply_warmth()
        self._refresh_blackouts()
        self._save_timer.start()
        # After the current event, so a brightness change being handled (a
        # poll that unlinked the monitors) is recorded first.
        QTimer.singleShot(0, self._schedule_step)

    def _hand_over(self, scheduled_before, connected_before):
        """Given the monitor keys scheduled and connected before: a monitor
        that leaves the schedule stays where it is and is the user's again;
        one that joins (and was connected before, so the user may have set it
        by hand) is taken as the user left it: a brightness at or above the
        natural floor becomes its daytime brightness, and darker is held as
        during the day."""
        values = self._slider_values()
        if self._schedule_ctrl.enabled:
            for key in sorted((self._scheduled_keys - scheduled_before) & connected_before & values.keys()):
                log.info("%s joins the schedule at %d", key, values[key])
        self._schedule_ctrl.hand_over(scheduled_before, connected_before, self._scheduled_keys, values,
                                      self._now_datetime())

    def _primary_state_text(self, primary, linked):
        if primary is None:
            return "No primary is chosen for this setup. The schedule and Warmth apply to every monitor."
        if linked:
            return (f"{self.monitor_names[primary]} is primary. While monitors are linked, the schedule "
                    f"and Warmth apply to every monitor; unlinked, only to the primary.")
        return (f"{self.monitor_names[primary]} is primary: the schedule and Warmth apply only to it, "
                f"and the other monitors stay where you set them.")

    def _update_primary_toggles(self):
        if not self.primary_toggles:
            return
        primary = self._primary_index()
        linked = self.link_checkbox.isChecked()
        state = self._primary_state_text(primary, linked)
        for i, toggle in enumerate(self.primary_toggles):
            toggle.setChecked(i == primary)
            toggle.set_muted(linked or not self._identity_is_unique(i))
            if i == primary:
                action = "Click to clear it for this setup."
            elif self._identity_is_unique(i):
                action = "Click to make it primary for this setup."
            elif self._identities[i] is None:
                action = ("It cannot be primary: it reports no serial number, so FlexLux could not tell it "
                          "apart from an identical monitor.")
            else:
                action = ("It cannot be primary: FlexLux cannot tell it apart from another "
                          "connected monitor of the same model.")
            description = f"{state} {action}"
            if self._gamma is not None:
                key = self._warmth_keys[i]
                if key is None:
                    description += (" FlexLux cannot tell which display this monitor is, so as primary its "
                                    "Warmth still tints every display.")
                elif key not in self._gamma.keys():
                    description += " Its color cannot be adjusted, so as primary it gets no Warmth."
            toggle.setToolTip(f"{self.monitor_names[i]}\n\n{description}")
            # Screen readers already get the name, and whether the choice
            # has an effect only from this.
            toggle.setAccessibleDescription(description)

    def _on_manual_brightness(self, monitor_idx, pause=True):
        """During the day a brightness change sets that monitor's daytime
        brightness, or holds its darkening until the next day starts. During
        wake up it holds that monitor where it was set until the day starts
        while warmth keeps waking. During wind down and night it pauses the
        schedule. pause is False for a change that may not be the user's
        (the OS's auto-brightness), which then neither pauses nor holds
        outside the day. Monitors the schedule does not drive are left out."""
        ctrl = self._schedule_ctrl
        if not ctrl.enabled or monitor_idx not in self._scheduled_indices():
            return
        phase = self._schedule_phase()[0]
        if not ctrl.paused and phase in (WIND_DOWN, NIGHT):
            if pause:
                self._pause_schedule()
            return
        if not ctrl.paused and phase == WAKE_UP and not pause:
            return
        key = self._monitor_key(monitor_idx)
        if ctrl.on_manual_brightness(key, self.sliders[monitor_idx].value(), self._now_datetime(),
                                     self._scheduled_keys):
            self._save_timer.start()

    def _on_manual_warmth(self):
        if self._schedule_ctrl.enabled and not self._schedule_ctrl.paused:
            self._pause_schedule()

    def _pause_schedule(self):
        # A pause lasts until Resume or the next wake-up (the day's start when
        # paused during wake up), so a change made one evening never carries
        # darkening or warmth into the next day.
        until = self._schedule_ctrl.pause(self._now_datetime())
        log.info("Manual change: schedule paused until resumed or %s", until)
        self._slew_timer.stop()
        self._update_schedule_status()
        self._save_timer.start()

    def _resume_schedule(self):
        if not self._schedule_ctrl.resume(self._now_datetime()):
            return
        log.info("Schedule resumed")
        self._save_timer.start()
        self._schedule_step()

    def _schedule_step(self):
        """Move warmth and brightness toward the schedule's values for now.

        The ordinary drift of the schedule is smaller than one step and lands
        at once. Bigger gaps (startup, resume, waking from sleep, edited
        settings) are crossed one step per slew tick instead of jumping.
        """
        indices = {self._monitor_key(i): i for i in self._driven_indices()}
        warmth = self._warmth_strength if self.warmth_slider is not None else None
        result = self._schedule_ctrl.step(self._now_datetime(), list(indices), self._slider_values(),
                                          self._hw_by_key(), warmth_strength=warmth)
        for event in result.events:
            log.info(event)
        if result.state_changed:
            self._save_timer.start()
        if not result.active:
            self._slew_timer.stop()
            self._update_schedule_status()
            return
        self._driving = True
        try:
            if result.warmth_strength is not None:
                self._set_scheduled_warmth(result.warmth_strength)
            for key, value in result.brightness_updates.items():
                self._set_scheduled_brightness(indices[key], value)
        finally:
            self._driving = False
        if result.settled:
            self._slew_timer.stop()
        elif not self._slew_timer.isActive():
            self._slew_timer.start()
        self._update_schedule_status()

    def _offer_gamma_unlock(self):
        """Once per run, point the user at lifting the OS gamma limit."""
        if self._gamma_unlock_offered or not self._gamma.can_unlock_full_range():
            return
        self._gamma_unlock_offered = True
        self.gamma_unlock_action.setVisible(True)
        self.tray_icon.showMessage(
            "FlexLux: Warmth limited by Windows",
            "Windows limits how warm the screen can get. Choose \"Allow Stronger Warmth\" "
            "from the tray menu to lift the limit (needs administrator approval).",
            QSystemTrayIcon.Warning, 8000)

    def _unlock_gamma_range(self):
        if self._gamma is None or not self._gamma.unlock_full_range():
            return
        self.gamma_unlock_action.setVisible(False)
        self.tray_icon.showMessage(
            "FlexLux: Stronger warmth allowed",
            "Sign out of Windows and back in for the full warmth range to take effect.",
            QSystemTrayIcon.Information, 8000)

    def _on_slider_changed(self, monitor_idx, value):
        self._placeholders.discard(self._monitor_key(monitor_idx))
        self._save_timer.start()
        if hasattr(self, '_poll_timer'):
            self._poll_timer.start()
        monitor_name = self.monitor_names[monitor_idx]
        hw = self._hw_capable[monitor_idx]
        try:
            if value == 100:
                if hw:
                    self._set_hardware_brightness(self.min_brightness, monitor_name)
            elif value > 100:
                if hw:
                    brightness_percent = (value - 100) / 100
                    span = self.max_brightness - self.min_brightness
                    new_brightness = int(self.min_brightness + span * brightness_percent)
                    self._set_hardware_brightness(new_brightness, monitor_name)
            else:
                if hw:
                    self._set_hardware_brightness(self.min_brightness, monitor_name)
            self._apply_artificial_dimming(monitor_idx)
            # Another monitor's full black may depend on this one staying readable.
            self._refresh_blackouts()
            self._update_key_intercept_state()
        except Exception as e:
            log.warning("Could not change brightness for %s: %s", monitor_name, e)

    def _toggle_autostart(self):
        enabled = self.autostart_action.isChecked()
        try:
            autostart.set_enabled(enabled)
        except Exception as e:
            log.warning("Could not %s autostart: %s", "enable" if enabled else "disable", e)
            self.autostart_action.setChecked(not enabled)
            message = f"FlexLux could not {'turn on' if enabled else 'turn off'} launching at startup.\n\n{e}"
            self._run_dialog(lambda: QMessageBox.warning(None, "Launch at Startup", message))

    def _run_dialog(self, show_dialog):
        """Dialogs have no parent: the panel is a hidden popup or tool window
        they would otherwise sit on. On macOS FlexLux comes to the front for
        them, so they are not hidden behind other apps and take typing."""
        if self._panel_typing is not None:
            return self._panel_typing.run_in_front(show_dialog)
        return show_dialog()

    def _show_about(self):
        self._run_dialog(lambda: QMessageBox.about(
            None, "About FlexLux",
            f"<h3>FlexLux v{VERSION}</h3>"
            "<p>Adjust monitor brightness beyond hardware limits.</p>"
            '<p><a href="https://github.com/joshbla/flexlux">github.com/joshbla/flexlux</a><br>'
            '<a href="https://github.com/joshbla/flexlux/issues">Report issues here</a></p>'
        ))

    def _reset_settings(self):
        reply = self._run_dialog(lambda: QMessageBox.question(
            None, "Reset Settings",
            "This will reset all saved settings to defaults and restart FlexLux. Continue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ))
        if reply != QMessageBox.Yes:
            return
        self.settings.clear()
        self.settings.sync()
        self._stop_fade()
        self._slew_timer.stop()
        self._schedule_ctrl.reset()
        # Every monitor is reset to 100 below.
        self._day_brightness.update({self._monitor_key(i): 100 for i in range(len(self.monitor_names))})
        self._kept_brightness = {}
        self._kept_day = {}
        self._primary_id = None
        for i, slider in enumerate(self.sliders):
            slider.setValue(100)
        # Warmth goes off before the scope widens, so no display is tinted on
        # the way; the scope is then updated once.
        if self.warmth_slider is not None:
            self._set_warmth_controls(False, self._WARMTH_DEFAULT_LEVEL)
        if self.link_checkbox:
            self.link_checkbox.blockSignals(True)
            self.link_checkbox.setChecked(True)
            self.link_checkbox.blockSignals(False)
        self._on_schedule_scope_changed()
        self._sync_schedule_widgets()
        self._pages.setCurrentIndex(0)
        self.adjust_window_size()

    def toggle_window(self):
        if self.isVisible():
            self.hide()
            return
        # If the panel was hidden a moment ago by this same tray click (e.g.
        # the popup auto-closed on mouse-press and the tray Trigger arrives on
        # mouse-release), the user meant "close" — don't immediately reopen.
        if time.monotonic() - self._last_hide_time < 0.3:
            return
        self.show()
        self.activateWindow()
        self.raise_()
        self.updatePosition()
        self._set_poll_speed(fast=True)

    def on_tray_icon_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_window()
        elif reason == QSystemTrayIcon.Context and self._ui.use_manual_tray_menu:
            if self.tray_menu.isVisible():
                self.tray_menu.hide()
            else:
                self.tray_menu.popup(QCursor.pos())

    def updatePosition(self):
        cursor_pos = QCursor.pos()
        if not self._ui.panel_y_from_top:
            # Work-area coordinates also handle non-primary screens and taskbars
            # placed on any edge, without covering the taskbar itself.
            available = QApplication.desktop().availableGeometry(cursor_pos)
            x = cursor_pos.x() - self.width() // 2
            x = max(available.left() + 12, min(x, available.right() - self.width() - 11))
            y = available.bottom() - self.height() - 11
            self.move(x, max(available.top() + 12, y))
            return
        screen_geometry = QApplication.desktop().screenGeometry(cursor_pos)

        window_width = self.width()
        window_height = self.height()

        x = cursor_pos.x() - window_width // 2
        y = screen_geometry.y() + self._ui.panel_top_offset

        x = max(screen_geometry.x(), min(x, screen_geometry.x() + screen_geometry.width() - window_width))
        y = max(screen_geometry.y(), min(y, screen_geometry.y() + screen_geometry.height() - window_height))

        self.move(x, y)

    def hideEvent(self, event):
        # Runs for every hide path (tray toggle, popup auto-close on outside
        # click, focus-loss hide), keeping poll speed and the reopen guard
        # consistent no matter how the panel was dismissed.
        self._last_hide_time = time.monotonic()
        if self._panel_typing is not None:
            self._panel_typing.release()
        # Commits a time being typed, as leaving the field would.
        focused = self.focusWidget()
        if focused is not None:
            focused.clearFocus()
        self._set_poll_speed(fast=False)
        self._pages.setCurrentIndex(0)
        # Discard schedule times left out of order; the saved ones still apply.
        if not self.schedule_warning_label.isHidden():
            self._sync_schedule_widgets()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        # Reached when the focused control has no use for Escape.
        if event.key() != Qt.Key_Escape:
            super().keyPressEvent(event)
            return
        if not self.schedule_warning_label.isHidden():
            self._sync_schedule_widgets()
        else:
            self.hide()
        event.accept()

    def check_focus_and_hide(self):
        if not self.isActiveWindow() and not any(w.hasFocus() for w in self.findChildren(QWidget)):
            self.hide()
            self.hide_timer.stop()

    def eventFilter(self, obj, event):
        if not self._ui.use_event_filter:
            return super().eventFilter(obj, event)

        if event.type() == QEvent.WindowDeactivate:
            self.hide_timer.start(100)
        elif event.type() == QEvent.WindowActivate:
            self.hide_timer.stop()
        return super().eventFilter(obj, event)

    def _shutdown(self):
        # Connected to QApplication.aboutToQuit, so this runs only on real
        # exits (tray-menu Quit, logout). It must NOT live in closeEvent: the
        # macOS panel is a Qt.Popup, and Qt dismisses popups on outside clicks
        # by closing them, so closeEvent fires on every dismissal — running
        # teardown there killed the overlays, DDC writer, and key interceptor
        # mid-session.
        if self._key_interceptor is not None:
            self._key_interceptor.stop()
        # A change made just before quitting is still waiting on the save timer.
        self._save_timer.stop()
        self._save_settings()
        self._fade_timer.stop()
        if hasattr(self, '_poll_timer'):
            self._poll_timer.stop()
        if hasattr(self, '_gamma_timer'):
            self._gamma_timer.stop()
        if hasattr(self, '_schedule_timer'):
            self._schedule_timer.stop()
        self._slew_timer.stop()
        self._screen_check_timer.stop()
        self._redetect_timer.stop()
        self._refresh_timer.stop()
        if self._gamma is not None:
            self._gamma.restore()
        if hasattr(self, '_backend') and self._backend:
            self._backend.cleanup()
        for overlay in self.overlays:
            overlay.close()
