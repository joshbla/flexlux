"""Per-display gamma control: color warmth for chosen displays, plus
per-display dimming where supported without translucent overlays.

Each platform controller reads and writes one output's gamma ramps; the
shared GammaController combines dimming and warmth into a single write so the
two never overwrite each other.
"""

import logging
import math
import os
import platform
from typing import Optional

log = logging.getLogger("FlexLux")

_NEUTRAL_KELVIN = 6500
_WARMEST_KELVIN = 1200
_NEUTRAL_RGB = (1.0, 1.0, 1.0)
_RAMP_TOLERANCE = 0.01
_MIN_CALIBRATION_MAX_TOP = 0.85
_MIN_CALIBRATION_MIN_TOP = 0.55
_MIN_USABLE_MAX_TOP = 0.1

# In-process handoff for displays whose restore() failed before a controller
# refresh (e.g. monitor hotplug/redetect). Maps (controller_cls, key) ->
# (original_ramp, base_ramp, stale_ramps, read_failed) so the next controller
# never adopts a stale FlexLux ramp as the user's calibration.
_UNRESTORED_BASES = {}


def _kelvin_to_rgb(kelvin):
    """Approximate blackbody color (Tanner Helland's fit), channels 0-255."""
    t = kelvin / 100
    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
    else:
        r = 329.698727446 * (t - 60) ** -0.1332047592
        g = 288.1221695283 * (t - 60) ** -0.0755148492
    if t >= 66:
        b = 255.0
    elif t <= 19:
        b = 0.0
    else:
        b = 138.5177312231 * math.log(t - 10) - 305.0447927307
    return tuple(max(0.0, min(255.0, c)) for c in (r, g, b))


def warmth_rgb(strength):
    """Channel multipliers for a warmth strength (0.0 = neutral, 1.0 = warmest).

    Strength is linear in mireds, which tracks perceived warmth more evenly
    than kelvin. The result is normalized so 6500K maps to exactly neutral.
    """
    strength = max(0.0, min(1.0, strength))
    if strength == 0.0:
        return _NEUTRAL_RGB
    neutral_mired = 1e6 / _NEUTRAL_KELVIN
    warmest_mired = 1e6 / _WARMEST_KELVIN
    kelvin = 1e6 / (neutral_mired + (warmest_mired - neutral_mired) * strength)
    neutral = _kelvin_to_rgb(_NEUTRAL_KELVIN)
    warm = _kelvin_to_rgb(kelvin)
    return tuple(min(1.0, w / n) for w, n in zip(warm, neutral))


def warmth_kelvin(strength):
    """Approximate color temperature for a warmth strength, for display."""
    strength = max(0.0, min(1.0, strength))
    neutral_mired = 1e6 / _NEUTRAL_KELVIN
    warmest_mired = 1e6 / _WARMEST_KELVIN
    return int(round(1e6 / (neutral_mired + (warmest_mired - neutral_mired) * strength), -2))


class GammaController:
    """Shared ramp math. Subclasses implement _list_outputs, _read and _write.

    Ramps are three lists (r, g, b) of floats in 0.0-1.0. Each output's
    original ramp is captured once; every write is that ramp scaled by the
    output's dimming level and warmth multipliers.
    """

    _SEARCH_STEPS = 7
    _PERSISTS_AFTER_EXIT = True
    _RESTORE_ATTEMPTS = 2
    _MAX_REAPPLY_FAILURES = 3

    def __init__(self):
        self._original = {}
        self._base = {}
        self._dim = {}
        self._warmth = {}
        self._written = {}
        self._pending_reset = set()
        self._potentially_applied = {}
        self._hdr_blocked = set()
        self._ignored_write_logged = set()
        self._hdr_logged = set()
        self._reapply_failures = {}
        for key in self._list_outputs():
            ramps = self._read(key)
            if not self._is_valid_ramp(ramps):
                log.warning("Could not read gamma for display %s; it will not be adjusted", key)
                continue
            original, base, needs_reset = self._resolve_startup_ramps(key, ramps)
            self._original[key] = original
            self._base[key] = base
            self._dim[key] = 1.0
            self._warmth[key] = _NEUTRAL_RGB
            if needs_reset:
                self._written[key] = _NEUTRAL_RGB
                self._pending_reset.add(key)
                self._record_potentially_applied(key, ramps)
                self._reset(key)

    def _list_outputs(self):
        raise NotImplementedError

    def _read(self, key):
        raise NotImplementedError

    def _write(self, key, ramps):
        raise NotImplementedError

    def _is_hdr(self, key):
        """True when the display is currently in an HDR/advanced-color mode
        where legacy gamma LUT writes are ignored or undefined."""
        return False

    def _restore_all_fallback(self):
        """Optional OS-wide restore fallback when per-display restore fails."""
        return False

    @staticmethod
    def _is_valid_ramp(ramps):
        if ramps is None or len(ramps) != 3:
            return False
        size = len(ramps[0])
        if size < 2:
            return False
        for channel in ramps:
            if len(channel) != size:
                return False
            for v in channel:
                if not isinstance(v, (int, float)) or not math.isfinite(v):
                    return False
        return True

    @staticmethod
    def _neutral_ramp(size):
        neutral = [i / (size - 1) for i in range(size)]
        return neutral, list(neutral), list(neutral)

    @staticmethod
    def _clone_ramps(ramps):
        return tuple(list(channel) for channel in ramps)

    @staticmethod
    def _ramps_match(actual, expected, tolerance=_RAMP_TOLERANCE):
        """Compare two RGB ramps across multiple sample points, not only tops."""
        if not GammaController._is_valid_ramp(actual) or not GammaController._is_valid_ramp(expected):
            return False
        sample_fractions = (0.0, 0.25, 0.5, 0.75, 1.0)
        for a_ch, e_ch in zip(actual, expected):
            a_last = len(a_ch) - 1
            e_last = len(e_ch) - 1
            for frac in sample_fractions:
                if abs(a_ch[round(frac * a_last)] - e_ch[round(frac * e_last)]) > tolerance:
                    return False
        return True

    def _resolve_startup_ramps(self, key, ramps):
        """Return (original, base, needs_reset) for a display at startup.

        Preserves legitimate tinted calibrations (ICC / ColorSync white-point
        profiles) while preventing a stale ramp from a failed in-process
        restore or crashed previous run from becoming the baseline or sticking
        across restarts.
        """
        ramps = self._clone_ramps(ramps)
        handoff = _UNRESTORED_BASES.pop((type(self), key), None)
        if handoff is not None:
            saved_original, saved_base, stale_ramps, read_failed = handoff
            if self._ramps_match(ramps, saved_original):
                return self._clone_ramps(saved_original), self._clone_ramps(saved_base), False
            if any(self._ramps_match(ramps, stale) for stale in stale_ramps):
                log.warning("Recovered unrestored calibration for display %s after failed restore", key)
                return self._clone_ramps(saved_original), self._clone_ramps(saved_base), True
            if read_failed and self._looks_stale(ramps):
                log.warning("Recovered unrestored calibration for display %s from stale ramp", key)
                return self._clone_ramps(saved_original), self._clone_ramps(saved_base), True

        if self._looks_stale(ramps):
            tops = [channel[-1] for channel in ramps]
            log.warning("Gamma for display %s appears stale (tops %s); resetting to a neutral ramp",
                        key, [round(t, 3) for t in tops])
            neutral = self._neutral_ramp(len(ramps[0]))
            return neutral, self._clone_ramps(neutral), True

        return ramps, self._clone_ramps(ramps), False

    def _looks_stale(self, ramps):
        """True when a startup ramp looks like an unusable/black ramp or a
        stale FlexLux ramp left behind after a crash on persistent platforms."""
        tops = [channel[-1] for channel in ramps]
        bottoms = [channel[0] for channel in ramps]
        # Flat or nearly black ramps (e.g. leftover level-0 blackout) are never
        # valid calibrations on any platform.
        if max(tops) < _MIN_USABLE_MAX_TOP or max(t - b for t, b in zip(tops, bottoms)) < _MIN_USABLE_MAX_TOP:
            return True
        if not self._PERSISTS_AFTER_EXIT:
            # macOS discards a process's transfer tables on exit, so a fresh
            # process's non-black tinted table is the live ColorSync profile.
            return False
        # On Windows and X11, ramps persist across crashes. Legitimate ICC
        # calibrations (D65..D50) keep the brightest channel high and all
        # channels well above heavy night-warmth levels.
        return max(tops) < _MIN_CALIBRATION_MAX_TOP or min(tops) < _MIN_CALIBRATION_MIN_TOP

    def keys(self):
        return list(self._base)

    def set_warmth(self, rgb, keys):
        """Apply warmth multipliers to the displays in keys and return every
        other display to neutral, so a display dropped from keys never stays
        tinted.

        Returns False when the OS refused or ignored the full adjustment on
        any display.
        """
        keys = set(keys)
        for key in keys - set(self._base):
            log.warning("Warmth unavailable for display %s", key)
        for key in self._base:
            new_warmth = tuple(rgb) if key in keys else _NEUTRAL_RGB
            if (self._warmth[key] == _NEUTRAL_RGB) != (new_warmth == _NEUTRAL_RGB):
                log.info("Warmth requested %s for display %s",
                         "off" if new_warmth == _NEUTRAL_RGB else "on", key)
            if self._warmth[key] != new_warmth:
                self._reapply_failures.pop(key, None)
            self._warmth[key] = new_warmth
        results = [self._apply(key) for key in self._base]
        return all(results)

    def set_dimming(self, key, level):
        """Scale one display's output by level (0.0 = black, 1.0 = unchanged).

        Returns False if gamma is unavailable for key or the OS rejected or
        ignored the requested adjustment.
        """
        if key not in self._base:
            log.warning("Gamma dimming unavailable for display %s", key)
            return False
        level = max(0.0, min(1.0, float(level)))
        if self._dim[key] == level == 1.0 and key not in self._pending_reset:
            return True
        if self._dim[key] != level:
            self._reapply_failures.pop(key, None)
        self._dim[key] = level
        return self._apply(key)

    def clear_dimming(self, key):
        """Return whether an overlay can safely take over from gamma dimming.

        Never returns True while a dimmed gamma ramp remains active on key, so
        an overlay fallback cannot double-dim the display.
        """
        if key not in self._base:
            return True
        # Keep the requested dimming until the handoff succeeds. A warmth
        # change during a failed reset must still include the slider level.
        warmth = self._warmth[key]
        if key in self._written or key in self._pending_reset:
            if self._written.get(key) != warmth or key in self._pending_reset:
                if warmth != _NEUTRAL_RGB and not self._is_hdr(key):
                    warmth_ramps = self._scaled(key, warmth)
                    ok, actual, wrote = self._check_write(key, warmth_ramps)
                    if ok:
                        self._written[key] = warmth
                        self._pending_reset.discard(key)
                        self._reapply_failures.pop(key, None)
                        self._potentially_applied[key] = [self._clone_ramps(warmth_ramps)]
                        self._dim[key] = 1.0
                        return True
                    self._track_unverified_write(key, warmth, warmth_ramps, actual, wrote)
                    # Full warmth failed (e.g. OS range limit): reset first to
                    # guarantee dimming is gone, then reapply warmth-only.
                    if not self._reset(key):
                        return False
                    self._dim[key] = 1.0
                    self._apply(key)
                    return True
                if not self._reset(key):
                    return False
        self._dim[key] = 1.0
        self._pending_reset.discard(key)
        return True

    def _record_potentially_applied(self, key, ramps):
        """Remember a non-original ramp that may now be active on key."""
        if not self._is_valid_ramp(ramps) or self._ramps_match(ramps, self._original[key]):
            return
        candidates = self._potentially_applied.setdefault(key, [])
        if not any(self._ramps_match(existing, ramps) for existing in candidates):
            candidates.append(self._clone_ramps(ramps))

    def _track_unverified_write(self, key, scale, ramps, actual, wrote):
        """Track any accepted write that may have mutated hardware without verification."""
        if not wrote:
            return
        if actual is None:
            # _write() succeeded but readback returned None: hardware may now
            # hold `ramps`, so keep key tracked until a verified reset or write.
            self._pending_reset.add(key)
            self._written[key] = scale
            self._record_potentially_applied(key, ramps)
            return
        if self._ramps_match(actual, self._original[key]):
            return
        if (key in self._written and key not in self._pending_reset
                and self._ramps_match(actual, self._scaled(key, self._written[key]))):
            return
        self._pending_reset.add(key)
        self._written[key] = scale
        self._record_potentially_applied(key, actual)

    def _check_write(self, key, ramps):
        """Write ramps and verify readback to catch silently ignored writes.

        Returns (verified, actual, wrote).
        """
        if not self._write(key, ramps):
            return False, None, False
        actual = self._read(key)
        if actual is None or not self._ramps_match(actual, ramps):
            if key not in self._ignored_write_logged:
                if actual is None:
                    log.warning("Gamma write for display %s succeeded but readback failed", key)
                else:
                    log.warning("Gamma write for display %s succeeded but did not take effect", key)
                self._ignored_write_logged.add(key)
            return False, actual, True
        self._ignored_write_logged.discard(key)
        return True, actual, True

    def _reset(self, key):
        """Restore key's original ramp. Return True only when verified restored."""
        original = self._original[key]
        ok, actual, _ = self._check_write(key, original)
        if not ok:
            current = actual if actual is not None else self._read(key)
            if current is None or not self._ramps_match(current, original):
                self._pending_reset.add(key)
                self._written.setdefault(key, tuple(self._dim[key] * w for w in self._warmth[key]))
                if current is not None:
                    self._record_potentially_applied(key, current)
                return False
        self._pending_reset.discard(key)
        self._written.pop(key, None)
        self._reapply_failures.pop(key, None)
        self._potentially_applied.pop(key, None)
        _UNRESTORED_BASES.pop((type(self), key), None)
        return True

    def dimming_rejected(self, key):
        """True when dimming is active on key but the written ramp did not reach it."""
        if key not in self._base or self._dim[key] >= 1.0:
            return False
        if key in self._pending_reset:
            return True
        expected = tuple(self._dim[key] * w for w in self._warmth[key])
        return self._written.get(key) != expected

    def _scaled(self, key, scale):
        return [[max(0.0, min(1.0, v * s)) for v in channel]
                for channel, s in zip(self._base[key], scale)]

    def _apply(self, key):
        scale = tuple(self._dim[key] * w for w in self._warmth[key])
        if scale == _NEUTRAL_RGB:
            if key not in self._written and key not in self._pending_reset:
                return True
            return self._reset(key)
        if self._is_hdr(key):
            self._hdr_blocked.add(key)
            if key not in self._hdr_logged:
                log.warning("Display %s is in HDR mode; skipping gamma adjustment", key)
                self._hdr_logged.add(key)
            if key in self._written or key in self._pending_reset:
                self._reset(key)
            return False
        self._hdr_blocked.discard(key)
        self._hdr_logged.discard(key)
        if self._written.get(key) == scale and key not in self._pending_reset:
            return True
        target = self._scaled(key, scale)
        ok, actual, wrote = self._check_write(key, target)
        if ok:
            self._pending_reset.discard(key)
            self._reapply_failures.pop(key, None)
            self._written[key] = scale
            self._potentially_applied[key] = [self._clone_ramps(target)]
            return True
        # Keep any accepted write whose readback failed or mutated hardware
        # tracked so reset/clear_dimming/restore cleans it up and never
        # approves an overlay over a dimmed/black ramp.
        self._track_unverified_write(key, scale, target, actual, wrote)
        if (wrote and actual is None) or self._SEARCH_STEPS <= 0:
            return False
        # The OS rejected the ramp as too far from neutral: search a bounded
        # number of steps for the strongest partial adjustment that actually
        # takes effect on readback.
        accepted = 0.0
        accepted_scale = _NEUTRAL_RGB
        accepted_ramps = None
        low, high = 0.0, 1.0
        last_succeeded = False
        for _ in range(self._SEARCH_STEPS):
            mid = (low + high) / 2
            partial = tuple(1.0 - mid * (1.0 - s) for s in scale)
            max_delta = max(abs(channel[-1] * (1.0 - s))
                            for channel, s in zip(self._base[key], partial))
            if max_delta <= _RAMP_TOLERANCE * 2:
                # Too close to neutral to distinguish from an ignored write.
                break
            partial_ramps = self._scaled(key, partial)
            step_ok, step_actual, step_wrote = self._check_write(key, partial_ramps)
            if step_ok:
                low, accepted, accepted_scale = mid, mid, partial
                accepted_ramps = partial_ramps
                self._record_potentially_applied(key, partial_ramps)
                last_succeeded = True
            else:
                self._track_unverified_write(key, partial, partial_ramps, step_actual, step_wrote)
                if step_wrote and step_actual is None:
                    last_succeeded = False
                    break
                high = mid
                last_succeeded = False
        if accepted == 0.0:
            if key in self._written or key in self._pending_reset:
                self._reset(key)
        else:
            if not last_succeeded:
                # Re-ensure the last accepted partial ramp is active.
                re_ok, re_actual, re_wrote = self._check_write(key, accepted_ramps)
                if not re_ok:
                    self._track_unverified_write(key, accepted_scale, accepted_ramps, re_actual, re_wrote)
                    self._reset(key)
                    return False
            self._pending_reset.discard(key)
            self._reapply_failures.pop(key, None)
            self._written[key] = accepted_scale
            self._potentially_applied[key] = [self._clone_ramps(accepted_ramps)]
        log.warning("Gamma for display %s limited by the OS to %d%% of the requested adjustment",
                    key, int(accepted * 100))
        return False

    def reapply(self):
        """Rewrite ramps that the OS or another app has reset.

        Return displays that need overlay dimming after a failure or delayed reset.
        """
        failed = []
        for key, scale in list(self._written.items()):
            if key in self._pending_reset:
                if self._reset(key):
                    failed.append(key)
                continue
            if self._is_hdr(key):
                self._hdr_blocked.add(key)
                if key not in self._hdr_logged:
                    log.warning("Display %s entered HDR mode; clearing gamma ramp", key)
                    self._hdr_logged.add(key)
                if self._dim[key] < 1.0:
                    self._reset(key)
                    failed.append(key)
                else:
                    self._reset(key)
                continue
            current = self._read(key)
            if current is None:
                continue
            expected = self._scaled(key, scale)
            if not self._ramps_match(current, expected):
                if self._reapply_failures.get(key, 0) >= self._MAX_REAPPLY_FAILURES:
                    continue
                ok, actual, wrote = self._check_write(key, expected)
                log.info("Gamma for display %s changed: observed=%s expected=%s "
                         "warmth=%s dim=%.3f reapply=%s", key,
                         tuple(round(c[-1], 3) for c in current),
                         tuple(round(c[-1], 3) for c in expected),
                         "off" if self._warmth[key] == _NEUTRAL_RGB else "on",
                         self._dim[key], "verified" if ok else "unverified")
                if not ok:
                    self._track_unverified_write(key, scale, expected, actual, wrote)
                    self._reapply_failures[key] = self._reapply_failures.get(key, 0) + 1
                    failed.append(key)
                else:
                    self._potentially_applied[key] = [self._clone_ramps(expected)]
                    self._reapply_failures.pop(key, None)
        return failed

    def restore(self):
        """Write back every original ramp this controller changed.

        Returns True when every modified display is verified restored.
        Failed displays remain tracked for retry and are recorded so an
        in-process restart never adopts a stale ramp as baseline.
        """
        keys_to_restore = list(dict.fromkeys(list(self._written) + list(self._pending_reset)))
        if not keys_to_restore:
            return True
        still_dirty = []
        for key in keys_to_restore:
            restored = False
            for _ in range(self._RESTORE_ATTEMPTS):
                if self._reset(key):
                    restored = True
                    break
            if not restored:
                still_dirty.append(key)
        if still_dirty and self._restore_all_fallback():
            remaining = []
            for key in still_dirty:
                current = self._read(key)
                if current is not None and self._ramps_match(current, self._original[key]):
                    self._pending_reset.discard(key)
                    self._written.pop(key, None)
                    self._reapply_failures.pop(key, None)
                    self._potentially_applied.pop(key, None)
                    _UNRESTORED_BASES.pop((type(self), key), None)
                else:
                    remaining.append(key)
            still_dirty = remaining
        for key in still_dirty:
            log.warning("Could not restore gamma for display %s", key)
            stale = self._read(key)
            if self._is_valid_ramp(stale):
                stale_ramps = (self._clone_ramps(stale),)
                read_failed = False
            else:
                candidates = list(self._potentially_applied.get(key, ()))
                if key in self._written:
                    fallback_ramp = self._scaled(key, self._written[key])
                    if (not self._ramps_match(fallback_ramp, self._original[key])
                            and not any(self._ramps_match(existing, fallback_ramp) for existing in candidates)):
                        candidates.append(self._clone_ramps(fallback_ramp))
                stale_ramps = tuple(self._clone_ramps(r) for r in candidates)
                read_failed = True
            _UNRESTORED_BASES[(type(self), key)] = (
                self._clone_ramps(self._original[key]),
                self._clone_ramps(self._base[key]),
                stale_ramps,
                read_failed,
            )
        return not still_dirty

    def can_unlock_full_range(self):
        """True when the OS limits gamma strength and FlexLux can lift the limit."""
        return False

    def unlock_full_range(self):
        raise NotImplementedError


def get_gamma_controller() -> Optional[GammaController]:
    """Return this platform's gamma controller, or None where gamma is unsupported."""
    system = platform.system()
    try:
        if system == "Darwin":
            from flexlux.gamma.mac import MacGammaController
            return MacGammaController()
        if system == "Windows":
            from flexlux.gamma.windows import WindowsGammaController
            return WindowsGammaController()
        if os.environ.get("XDG_SESSION_TYPE") == "wayland" or "WAYLAND_DISPLAY" in os.environ:
            # XWayland accepts X11 gamma calls but they never reach the screen.
            log.info("Gamma control is unavailable under Wayland")
            return None
        from flexlux.gamma.x11 import X11GammaController
        return X11GammaController()
    except Exception as e:
        log.warning("Gamma control unavailable: %s", e)
        return None
