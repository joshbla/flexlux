"""Daily schedule math: how far into "night" the clock is, and what the
warmth and brightness sliders should read at that point.

Four times of day split the day into phases: wind-down (day ramping to
night), night (held), wake-up (night ramping back to day), and day. Times are
minutes after local midnight.
"""

from dataclasses import dataclass
from datetime import timedelta

MINUTES_PER_DAY = 24 * 60

DAY = "day"
WIND_DOWN = "wind_down"
NIGHT = "night"
WAKE_UP = "wake_up"


@dataclass(frozen=True)
class DailySchedule:
    wind_down_start: int
    night_start: int
    wake_start: int
    day_start: int

    def _offsets(self):
        """Each boundary's distance after wind-down starts, in minutes."""
        origin = self.wind_down_start
        return tuple((t - origin) % MINUTES_PER_DAY
                     for t in (self.night_start, self.wake_start, self.day_start))

    def is_valid(self):
        """True when the four times run in order around the clock.

        Wind-down and wake-up may each take zero minutes, but night and day
        must both exist: wake-up has to start after night is reached, and day
        has to start after wake-up starts.
        """
        night, wake, day = self._offsets()
        return night <= wake and wake <= day and day > 0

    def has_zero_wake(self):
        """True when wake-up has zero duration (wake_start == day_start)."""
        return self.wake_start == self.day_start

    def phase_and_progress(self, minute):
        """The phase at a minute of the day, and how far into night it is.

        Progress is 0.0 during the day and 1.0 at night, rising linearly
        through wind-down and falling linearly through wake-up.
        """
        night, wake, day = self._offsets()
        t = (minute - self.wind_down_start) % MINUTES_PER_DAY
        if t < night:
            return WIND_DOWN, t / night
        if t < wake:
            return NIGHT, 1.0
        if t < day:
            return WAKE_UP, 1.0 - (t - wake) / (day - wake)
        return DAY, 0.0

    def crossed_wake_while_awake(self, last_at, now, max_awake_gap_s=60.0):
        """True when a zero-minute wake occurred in (last_at, now] without sleep."""
        if last_at is None or not self.has_zero_wake():
            return False
        delta = (now - last_at).total_seconds()
        if delta <= 0 or delta > max_awake_gap_s:
            return False
        return next_time_of_day(last_at, self.wake_start) <= now


def minute_of_day(dt):
    """Local time of day in minutes (fractional)."""
    return dt.hour * 60 + dt.minute + dt.second / 60 + dt.microsecond / 60_000_000


def next_time_of_day(after, minute):
    """The first local datetime strictly after `after` at a minute of the day."""
    candidate = after.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
    if candidate <= after:
        candidate += timedelta(days=1)
    return candidate


def pause_until_for_phase(now, schedule, phase):
    """When a manual pause started during `phase` should automatically end.

    During wake-up, pausing until the next wake_start would wrap ~24 hours
    and leave evening warmth stuck through the entire day, so a wake-up pause
    ends at day_start instead. Outside wake-up, a pause lasts until the next
    wake_start.
    """
    boundary = schedule.day_start if phase == WAKE_UP else schedule.wake_start
    return next_time_of_day(now, boundary)


def dimming_progress(phase, progress):
    """How far into night dimming is, given the phase and night progress.

    Wind-down dims quickly at first and levels off toward night, which tracks
    a room light dimming in a straight line more closely than a straight line
    on the screen does. Wake-up stays linear.
    """
    if phase == WIND_DOWN:
        return 1.0 - (1.0 - progress) ** 2
    return progress


def scheduled_warmth(progress, night_level):
    """Warmth slider level (0-100, unrounded) at a night progress."""
    return night_level * progress


def scheduled_brightness(progress, day_value, night_value):
    """Brightness slider value (0-200, unrounded) at a night progress.

    Moves from the monitor's daytime value toward the night value. The
    daytime value never uses the darkening overlay (below 100), so the day
    always ends it; with a night value of 100 the schedule leaves brightness
    alone.
    """
    day_value = max(100, day_value)
    if night_value >= 100 or day_value <= night_value:
        return float(day_value)
    return day_value + (night_value - day_value) * progress


def step_toward(current, target, max_step):
    """Move current toward target by at most max_step."""
    if abs(target - current) <= max_step:
        return target
    return current + max_step if target > current else current - max_step
