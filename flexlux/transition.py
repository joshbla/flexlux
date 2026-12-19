"""Gradual moves of brightness sliders, such as fading to a display setup's
saved values after the setup changes."""


def _ease(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


class Fade:
    """changes: monitor index -> (start value, target value)."""

    def __init__(self, changes, duration_s, now):
        self._changes = dict(changes)
        self._start = now
        self._duration = duration_s

    def __contains__(self, monitor_idx):
        return monitor_idx in self._changes

    def monitors(self):
        return list(self._changes)

    def target(self, monitor_idx):
        return self._changes[monitor_idx][1]

    def value(self, monitor_idx, now):
        start, target = self._changes[monitor_idx]
        return round(start + (target - start) * _ease((now - self._start) / self._duration))

    def cancel(self, monitor_idx):
        """Leave a monitor where it is, as when the user moves it."""
        self._changes.pop(monitor_idx, None)

    def is_empty(self):
        return not self._changes

    def finished(self, now):
        return now - self._start >= self._duration
