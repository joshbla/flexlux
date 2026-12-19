"""Stateful daily-schedule controller extracted from app.py.

Keeps schedule state transitions, hold lifetimes, wake-up slews, and
night-dimming adjustments pure Python and independent of Qt widgets so they
can be tested in isolation and wired thinly into FlexLuxApp.
"""

from dataclasses import dataclass
from datetime import datetime

from flexlux.schedule import (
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

DEFAULT_SCHEDULE = DailySchedule(20 * 60, 0, 10 * 60, 11 * 60)
DEFAULT_NIGHT_WARMTH = 36  # 2500K
DEFAULT_NIGHT_BRIGHTNESS = 50  # 45% darker
DEFAULT_MORNING_BRIGHTNESS = 50  # hardware percent
DEFAULT_WARMTH_STEP = 0.008
DEFAULT_BRIGHTNESS_STEP = 2
DEFAULT_MAX_AWAKE_GAP_S = 60.0

PHASE_NAMES = {
    DAY: "Day",
    WIND_DOWN: "Winding down",
    NIGHT: "Night",
    WAKE_UP: "Waking up",
}


def _parse_datetime(raw):
    if raw is None or isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _safe_int(raw, default):
    if raw is None or isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class ScheduleStepResult:
    active: bool
    phase: str
    progress: float
    warmth_strength: object  # float (0.0-1.0) if changed, else None
    brightness_updates: dict  # monitor_id -> int slider value (changed only)
    settled: bool
    state_changed: bool
    events: tuple = ()


class ScheduleController:
    """Manages daily schedule state for an arbitrary set of monitor IDs.

    Monitor IDs may be stable monitor keys or display names; this controller
    treats them as opaque dictionary keys and never relies on list order.
    """

    def __init__(
        self,
        schedule=DEFAULT_SCHEDULE,
        night_warmth=DEFAULT_NIGHT_WARMTH,
        night_brightness=DEFAULT_NIGHT_BRIGHTNESS,
        morning_brighten=False,
        morning_brightness=DEFAULT_MORNING_BRIGHTNESS,
        warmth_step=DEFAULT_WARMTH_STEP,
        brightness_step=DEFAULT_BRIGHTNESS_STEP,
        max_awake_gap_s=DEFAULT_MAX_AWAKE_GAP_S,
    ):
        self.schedule = schedule
        self.enabled = False
        self.paused = False
        self.paused_until = None
        self.night_warmth = max(0, min(100, night_warmth))
        self.night_brightness = max(0, min(100, night_brightness))
        self.morning_brighten = bool(morning_brighten)
        self.morning_brightness = max(0, min(100, morning_brightness))
        self.warmth_step = warmth_step
        self.brightness_step = brightness_step
        self.max_awake_gap_s = max_awake_gap_s

        self.day_brightness = {}
        self.held_darkening = {}
        self.held_until = None

        # Monitors manually adjusted during WAKE_UP keep their brightness
        # until day_start while warmth continues easing back to neutral.
        self._wake_manual_override = set()
        self._wake_override_until = None
        # Monitors completing a wake-up brightening slew (late wake crossing
        # day_start, or a zero-minute wake crossed while awake).
        self._wake_brightening = {}
        # Per-monitor ceiling while adjusting night dimming: None lets the
        # monitor follow the new scheduled target freely (still bounded by
        # held_darkening), while an int caps recovery at pre-adjustment level.
        self._night_adjust_caps = {}

        self._last_tick_at = None
        self._last_tick_enabled = False

    def phase_and_progress(self, now):
        return self.schedule.phase_and_progress(minute_of_day(now))

    def status_text(self, now):
        if not self.enabled:
            return "Off"
        if self.paused:
            return "Paused"
        return PHASE_NAMES[self.phase_and_progress(now)[0]]

    def _morning_target(self, hw_capable):
        return min(100 + self.morning_brightness, 200 if hw_capable else 100)

    def _clear_holds(self):
        self.held_darkening.clear()
        self.held_until = None

    def _drop_hold(self, monitor_id):
        self.held_darkening.pop(monitor_id, None)
        if not self.held_darkening:
            self.held_until = None

    def _clear_wake_overrides(self):
        self._wake_manual_override.clear()
        self._wake_override_until = None

    def _drop_wake_override(self, monitor_id):
        self._wake_manual_override.discard(monitor_id)
        if not self._wake_manual_override:
            self._wake_override_until = None

    def _clear_transient(self):
        self._clear_holds()
        self._clear_wake_overrides()
        self._wake_brightening.clear()
        self._night_adjust_caps.clear()

    def _raw_brightness_target(self, monitor_id, phase, progress, dim_prog, hw_capable, night_level):
        day = self.day_brightness[monitor_id]
        if self.morning_brighten and phase == WAKE_UP:
            day = self._morning_target(hw_capable)
        held = self.held_darkening.get(monitor_id)
        if held is None:
            return scheduled_brightness(dim_prog, day, night_level)
        if phase == WAKE_UP:
            return scheduled_brightness(progress, day, min(held, night_level))
        return min(held, scheduled_brightness(dim_prog, day, night_level))

    def set_enabled(self, enabled, now, current_values=None):
        enabled = bool(enabled)
        if enabled == self.enabled:
            return False
        self.enabled = enabled
        self.paused = False
        self.paused_until = None
        self._clear_transient()
        if enabled and current_values is not None:
            phase, _ = self.phase_and_progress(now)
            for mid, value in current_values.items():
                if phase == DAY or mid not in self.day_brightness:
                    self.day_brightness[mid] = max(100, value)
        self._last_tick_at = now
        self._last_tick_enabled = False
        return True

    def set_schedule(self, new_schedule, now, current_values=None):
        if not new_schedule.is_valid():
            return False
        old_phase, _ = self.phase_and_progress(now)
        self.schedule = new_schedule
        new_phase, _ = self.phase_and_progress(now)

        if self.held_darkening:
            if current_values is not None:
                for mid in list(self.held_darkening):
                    if mid in current_values and current_values[mid] >= 100:
                        self.held_darkening.pop(mid, None)
            if old_phase != DAY and new_phase == DAY:
                self._clear_holds()
            elif self.held_darkening:
                self.held_until = next_time_of_day(now, new_schedule.day_start)
            else:
                self.held_until = None

        if self.paused:
            if (old_phase != WAKE_UP and new_phase == WAKE_UP) or (old_phase != DAY and new_phase == DAY):
                self.paused = False
                self.paused_until = None
            else:
                self.paused_until = pause_until_for_phase(now, new_schedule, new_phase)

        if self._wake_manual_override:
            if new_phase != WAKE_UP:
                self._clear_wake_overrides()
            else:
                self._wake_override_until = next_time_of_day(now, new_schedule.day_start)

        if new_phase not in (WAKE_UP, DAY):
            self._wake_brightening.clear()
        if new_phase == DAY:
            self._night_adjust_caps.clear()

        self._last_tick_at = now
        return True

    def set_night_warmth(self, value):
        clamped = max(0, min(100, value))
        if clamped == self.night_warmth:
            return False
        self.night_warmth = clamped
        return True

    def set_night_brightness(self, value, now, scheduled_ids, current_values, hw_capable):
        clamped = max(0, min(100, value))
        if clamped == self.night_brightness:
            return False
        if self.enabled and not self.paused:
            self._expire_at(now)
            phase, progress = self.phase_and_progress(now)
            if phase != DAY:
                dim_prog = dimming_progress(phase, progress)
                for mid in scheduled_ids:
                    if mid in self._wake_manual_override or mid in self._night_adjust_caps:
                        continue
                    cur = current_values[mid]
                    if mid not in self.day_brightness:
                        self.day_brightness[mid] = max(100, cur)
                    old_target = round(
                        self._raw_brightness_target(
                            mid, phase, progress, dim_prog, hw_capable[mid], self.night_brightness
                        )
                    )
                    if cur >= old_target:
                        self._night_adjust_caps[mid] = None
                    else:
                        self._night_adjust_caps[mid] = cur
        self.night_brightness = clamped
        return True

    def set_morning_brighten(self, enabled):
        enabled = bool(enabled)
        if enabled == self.morning_brighten:
            return False
        self.morning_brighten = enabled
        self._clear_wake_overrides()
        if not enabled:
            self._wake_brightening.clear()
        return True

    def set_morning_brightness(self, value):
        clamped = max(0, min(100, value))
        if clamped == self.morning_brightness:
            return False
        self.morning_brightness = clamped
        self._clear_wake_overrides()
        return True

    def on_manual_brightness(self, monitor_id, value, now, scheduled_ids):
        if not self.enabled or monitor_id not in scheduled_ids:
            return False
        phase, _ = self.phase_and_progress(now)
        if self.paused:
            if phase == DAY and value >= 100:
                self.day_brightness[monitor_id] = value
                self._drop_hold(monitor_id)
                return True
            return False

        self._wake_brightening.pop(monitor_id, None)
        self._night_adjust_caps.pop(monitor_id, None)

        if phase == DAY:
            if value >= 100:
                self.day_brightness[monitor_id] = value
                self._drop_hold(monitor_id)
            else:
                self.held_darkening[monitor_id] = value
                self.held_until = next_time_of_day(now, self.schedule.day_start)
            return True

        if phase == WAKE_UP:
            # Keep warmth following wake-up instead of pausing the whole
            # schedule, while holding this monitor where the user set it until
            # day_start.
            self._drop_hold(monitor_id)
            if value >= 100:
                self.day_brightness[monitor_id] = value
            self._wake_manual_override.add(monitor_id)
            self._wake_override_until = next_time_of_day(now, self.schedule.day_start)
            return True

        self.pause(now)
        return True

    def on_manual_warmth(self, now):
        if not self.enabled or self.paused:
            return False
        self.pause(now)
        return True

    def pause(self, now):
        phase, _ = self.phase_and_progress(now)
        self.paused = True
        self.paused_until = pause_until_for_phase(now, self.schedule, phase)
        self._clear_transient()
        return self.paused_until

    def resume(self, now):
        if not self.paused:
            return False
        self.paused = False
        self.paused_until = None
        self._clear_wake_overrides()
        self._wake_brightening.clear()
        self._night_adjust_caps.clear()
        self._last_tick_at = now
        return True

    def hand_over(self, scheduled_before, connected_before, scheduled_now, current_values, now):
        for mid, value in current_values.items():
            if mid in scheduled_before and mid not in scheduled_now:
                self._drop_hold(mid)
                self._drop_wake_override(mid)
                self._wake_brightening.pop(mid, None)
                self._night_adjust_caps.pop(mid, None)
            elif (
                self.enabled
                and mid in scheduled_now
                and mid not in scheduled_before
                and mid in connected_before
            ):
                self.adopt_monitor(mid, value, now)

    def adopt_monitor(self, monitor_id, value, now):
        self._drop_hold(monitor_id)
        self._drop_wake_override(monitor_id)
        self._wake_brightening.pop(monitor_id, None)
        self._night_adjust_caps.pop(monitor_id, None)
        if value >= 100:
            self.day_brightness[monitor_id] = value
        elif not self.paused and self.phase_and_progress(now)[0] == DAY:
            self.held_darkening[monitor_id] = value
            self.held_until = next_time_of_day(now, self.schedule.day_start)

    def reset(self):
        self.schedule = DEFAULT_SCHEDULE
        self.enabled = False
        self.paused = False
        self.paused_until = None
        self.night_warmth = DEFAULT_NIGHT_WARMTH
        self.night_brightness = DEFAULT_NIGHT_BRIGHTNESS
        self.morning_brighten = False
        self.morning_brightness = DEFAULT_MORNING_BRIGHTNESS
        self.day_brightness.clear()
        self._clear_transient()
        self._last_tick_at = None
        self._last_tick_enabled = False

    def _expire_at(self, now):
        changed = False
        events = []
        if self.held_darkening and (self.held_until is None or now >= self.held_until):
            self._clear_holds()
            changed = True
            events.append("Day reached: held darkening ended")
        phase, _ = self.phase_and_progress(now)
        if self._wake_manual_override and (
            phase != WAKE_UP or self._wake_override_until is None or now >= self._wake_override_until
        ):
            self._clear_wake_overrides()
        return changed, events

    def step(self, now, scheduled_ids, current_values, hw_capable, warmth_strength=None):
        prev_tick_at = self._last_tick_at
        prev_enabled = self._last_tick_enabled
        self._last_tick_at = now
        self._last_tick_enabled = self.enabled

        phase, progress = self.phase_and_progress(now)
        state_changed = False
        events = []

        if not self.enabled:
            return ScheduleStepResult(
                active=False,
                phase=phase,
                progress=progress,
                warmth_strength=None,
                brightness_updates={},
                settled=True,
                state_changed=False,
            )

        if self.paused and self.paused_until is not None and now >= self.paused_until:
            self.paused = False
            self.paused_until = None
            state_changed = True
            if phase == DAY and not self.schedule.has_zero_wake():
                events.append("Day reached: schedule resumed")
            else:
                events.append("Wake-up reached: schedule resumed")

        if self.paused:
            return ScheduleStepResult(
                active=False,
                phase=phase,
                progress=progress,
                warmth_strength=None,
                brightness_updates={},
                settled=True,
                state_changed=state_changed,
                events=tuple(events),
            )

        expired_changed, expired_events = self._expire_at(now)
        if expired_changed:
            state_changed = True
            events.extend(expired_events)

        if phase not in (WAKE_UP, DAY):
            self._wake_brightening.clear()
        elif phase == DAY and self._wake_brightening:
            if prev_tick_at is None:
                self._wake_brightening.clear()
            else:
                delta = (now - prev_tick_at).total_seconds()
                if delta < 0 or delta > self.max_awake_gap_s:
                    self._wake_brightening.clear()

        if phase == DAY:
            self._night_adjust_caps.clear()

        if (
            self.morning_brighten
            and prev_enabled
            and self.schedule.crossed_wake_while_awake(prev_tick_at, now, self.max_awake_gap_s)
        ):
            for mid in scheduled_ids:
                morning_target = self._morning_target(hw_capable[mid])
                if self.day_brightness.get(mid) != morning_target:
                    self.day_brightness[mid] = morning_target
                    state_changed = True
                self._wake_brightening[mid] = morning_target
                self._night_adjust_caps.pop(mid, None)

        settled = True
        new_warmth = None
        if warmth_strength is not None:
            w_target = scheduled_warmth(progress, self.night_warmth) / 100
            w_next = step_toward(warmth_strength, w_target, self.warmth_step)
            if w_next != warmth_strength:
                new_warmth = w_next
            settled = settled and (w_next == w_target)

        dim_prog = dimming_progress(phase, progress)
        brightness_updates = {}
        for mid in scheduled_ids:
            cur = current_values[mid]
            if mid not in self.day_brightness:
                self.day_brightness[mid] = max(100, cur)
                state_changed = True
            if mid in self._wake_manual_override:
                continue
            if self.morning_brighten and phase == WAKE_UP:
                morning_target = self._morning_target(hw_capable[mid])
                if self.day_brightness.get(mid) != morning_target:
                    self.day_brightness[mid] = morning_target
                    state_changed = True
                self._wake_brightening[mid] = morning_target

            raw_target = self._raw_brightness_target(
                mid, phase, progress, dim_prog, hw_capable[mid], self.night_brightness
            )
            target = round(raw_target)

            if self.morning_brighten and (phase == WAKE_UP or mid in self._wake_brightening):
                pass
            elif mid in self._night_adjust_caps:
                cap = self._night_adjust_caps[mid]
                if cap is not None:
                    target = min(target, cap)
            else:
                target = min(target, cur)

            new_val = step_toward(cur, target, self.brightness_step)
            if new_val != cur:
                brightness_updates[mid] = new_val
            settled = settled and (new_val == target)

            if phase != WAKE_UP and mid in self._wake_brightening and new_val == target:
                self._wake_brightening.pop(mid, None)
            if (
                mid in self._night_adjust_caps
                and self._night_adjust_caps[mid] is None
                and new_val == target
            ):
                self._night_adjust_caps.pop(mid, None)

        return ScheduleStepResult(
            active=True,
            phase=phase,
            progress=progress,
            warmth_strength=new_warmth,
            brightness_updates=brightness_updates,
            settled=settled,
            state_changed=state_changed,
            events=tuple(events),
        )

    def load_state(self, data, now, monitor_ids, current_values, hw_capable):
        """Restore persisted schedule state, discarding corrupt or stale holds."""
        self.reset()
        self.enabled = bool(data.get("enabled", False))
        schedule = DailySchedule(
            _safe_int(data.get("wind_down_start"), DEFAULT_SCHEDULE.wind_down_start),
            _safe_int(data.get("night_start"), DEFAULT_SCHEDULE.night_start),
            _safe_int(data.get("wake_start"), DEFAULT_SCHEDULE.wake_start),
            _safe_int(data.get("day_start"), DEFAULT_SCHEDULE.day_start),
        )
        self.schedule = schedule if schedule.is_valid() else DEFAULT_SCHEDULE

        self.night_warmth = max(0, min(100, _safe_int(data.get("night_warmth"), DEFAULT_NIGHT_WARMTH)))
        self.night_brightness = max(0, min(100, _safe_int(data.get("night_dimming"), DEFAULT_NIGHT_BRIGHTNESS)))
        self.morning_brighten = bool(data.get("morning_brighten", False))
        self.morning_brightness = max(
            0, min(100, _safe_int(data.get("morning_brightness"), DEFAULT_MORNING_BRIGHTNESS))
        )

        phase, _ = self.phase_and_progress(now)
        if self.enabled and bool(data.get("paused", False)):
            paused_until = _parse_datetime(data.get("paused_until"))
            if paused_until is None:
                paused_until = pause_until_for_phase(now, self.schedule, phase)
            if now < paused_until:
                self.paused = True
                self.paused_until = paused_until

        saved_day = data.get("day_brightness")
        if not isinstance(saved_day, dict):
            saved_day = {}
        for mid in monitor_ids:
            upper = 200 if hw_capable[mid] else 100
            parsed = _safe_int(saved_day.get(mid), None)
            if parsed is not None:
                self.day_brightness[mid] = max(100, min(upper, parsed))
            else:
                self.day_brightness[mid] = max(100, current_values[mid])

        if self.enabled and not self.paused:
            held_until = _parse_datetime(data.get("held_until"))
            saved_held = data.get("held_darkening")
            if not isinstance(saved_held, dict):
                saved_held = {}
            if held_until is not None and now < held_until:
                for mid in monitor_ids:
                    if mid not in saved_held:
                        continue
                    held_val = _safe_int(saved_held.get(mid), None)
                    if held_val is None:
                        continue
                    held_val = max(0, min(100, held_val))
                    if held_val < 100 and current_values[mid] < 100:
                        self.held_darkening[mid] = held_val
                if self.held_darkening:
                    self.held_until = held_until

            override_until = _parse_datetime(data.get("wake_override_until"))
            saved_override = data.get("wake_override", ())
            if phase == WAKE_UP and override_until is not None and now < override_until:
                for mid in monitor_ids:
                    if mid in saved_override:
                        self._wake_manual_override.add(mid)
                if self._wake_manual_override:
                    self._wake_override_until = override_until

    def export_state(self):
        """Return a plain dict of persistent schedule state for QSettings."""
        return {
            "enabled": self.enabled,
            "paused": self.paused,
            "paused_until": self.paused_until.isoformat() if self.paused and self.paused_until else None,
            "wind_down_start": self.schedule.wind_down_start,
            "night_start": self.schedule.night_start,
            "wake_start": self.schedule.wake_start,
            "day_start": self.schedule.day_start,
            "night_warmth": self.night_warmth,
            "night_dimming": self.night_brightness,
            "morning_brighten": self.morning_brighten,
            "morning_brightness": self.morning_brightness,
            "held_until": self.held_until.isoformat() if self.held_darkening and self.held_until else None,
            "held_darkening": dict(self.held_darkening),
            "wake_override_until": (
                self._wake_override_until.isoformat()
                if self._wake_manual_override and self._wake_override_until
                else None
            ),
            "wake_override": sorted(self._wake_manual_override),
            "day_brightness": dict(self.day_brightness),
        }
