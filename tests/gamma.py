"""Isolated tests for flexlux.gamma and flexlux.overlay.

Run with:
    venv/bin/python -m tests gamma
"""

import ctypes
import os
import unittest
from unittest import mock

from PyQt5.QtCore import QCoreApplication, QRect, Qt
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication

import flexlux.gamma as gamma_mod
from flexlux.gamma import GammaController, _NEUTRAL_RGB, warmth_rgb
from flexlux.gamma.mac import MacGammaController
from flexlux.gamma.windows import (
    WindowsGammaController,
    _ADVANCED_COLOR_ENABLED,
    _DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO,
    _DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME,
    _DISPLAY_DEVICE_ATTACHED_TO_DESKTOP,
    _DISPLAY_DEVICE_MIRRORING_DRIVER,
    _DisplayConfigGetAdvancedColorInfo,
    _DisplayConfigModeInfo,
    _DisplayConfigPathInfo,
    _DisplayConfigSourceDeviceName,
    _RAMP_SIZE,
)
from flexlux.gamma.x11 import (
    X11GammaController,
    _XRRCrtcGamma,
    _XRRCrtcInfo,
    _XRRScreenResources,
    _record_x_error,
    _x_error_displays,
)
import flexlux.overlay as overlay_mod
from flexlux.overlay import (
    OverlayWindow,
    _WS_EX_LAYERED,
    _WS_EX_TOPMOST,
    _WS_EX_TRANSPARENT,
    _WindowsOverlayStacking,
)
from flexlux.platform_ui import _LINUX, _MACOS, _WINDOWS

os.environ["QT_QPA_PLATFORM"] = "offscreen"


def _make_ramp(tops=(1.0, 1.0, 1.0), size=16, power=1.0):
    return tuple(
        [((i / (size - 1)) ** power) * top for i in range(size)]
        for top in tops
    )


class _FakeGammaController(GammaController):
    """In-memory GammaController harness for deterministic unit testing."""

    _SEARCH_STEPS = 7
    _PERSISTS_AFTER_EXIT = True

    def __init__(self, state, *, search_steps=None, persists=None,
                 hdr_keys=None, reject_fn=None, ignore_fn=None,
                 mutate_on_ignore=None, restore_fallback_fn=None,
                 read_fail_keys=None):
        self.state = state  # key -> current ramp tuple on hardware
        if search_steps is not None:
            self._SEARCH_STEPS = search_steps
        if persists is not None:
            self._PERSISTS_AFTER_EXIT = persists
        self.hdr_keys = set(hdr_keys or ())
        self.reject_fn = reject_fn
        self.ignore_fn = ignore_fn
        self.mutate_on_ignore = mutate_on_ignore
        self.restore_fallback_fn = restore_fallback_fn
        self.read_fail_keys = set(read_fail_keys or ())
        self.write_calls = []
        super().__init__()

    def _list_outputs(self):
        return list(self.state.keys())

    def _read(self, key):
        if key in self.read_fail_keys or key not in self.state:
            return None
        return tuple(list(ch) for ch in self.state[key])

    def _write(self, key, ramps):
        self.write_calls.append((key, tuple(round(ch[-1], 4) for ch in ramps)))
        if self.reject_fn is not None and self.reject_fn(key, ramps):
            return False
        if self.ignore_fn is not None and self.ignore_fn(key, ramps):
            if self.mutate_on_ignore is not None:
                mutated = self.mutate_on_ignore(key, ramps)
                if mutated is not None:
                    self.state[key] = mutated
            # Silent success: OS returned True without applying requested ramp.
            return True
        self.state[key] = tuple(list(ch) for ch in ramps)
        return True

    def _is_hdr(self, key):
        return key in self.hdr_keys

    def _restore_all_fallback(self):
        if self.restore_fallback_fn is None:
            return False
        return bool(self.restore_fallback_fn())


class GammaCoreTests(unittest.TestCase):
    def setUp(self):
        gamma_mod._UNRESTORED_BASES.clear()

    def tearDown(self):
        gamma_mod._UNRESTORED_BASES.clear()

    def test_preserves_original_tinted_calibration_on_reset_and_restore(self):
        # Typical D65/D50 ICC calibration with >0.02 channel spread and non-linear curve.
        calibrated = _make_ramp((1.0, 0.94, 0.82), size=16, power=0.92)
        state = {1: calibrated}
        ctrl = _FakeGammaController(state, search_steps=0, persists=True)

        self.assertTrue(GammaController._ramps_match(ctrl._original[1], calibrated))
        self.assertTrue(ctrl.set_warmth(warmth_rgb(0.4), [1]))
        self.assertFalse(GammaController._ramps_match(state[1], calibrated))

        # Returning to neutral restores the exact original tinted calibration.
        self.assertTrue(ctrl.set_warmth(_NEUTRAL_RGB, [1]))
        self.assertTrue(GammaController._ramps_match(state[1], calibrated, tolerance=1e-6))

        # Dimming and then restore() on quit also restores the original calibration.
        self.assertTrue(ctrl.set_dimming(1, 0.5))
        self.assertAlmostEqual(state[1][0][-1], 0.5, places=4)
        self.assertAlmostEqual(state[1][2][-1], 0.41, places=4)
        self.assertTrue(ctrl.restore())
        self.assertTrue(GammaController._ramps_match(state[1], calibrated, tolerance=1e-6))

    def test_failed_restore_keeps_tracking_and_hands_off_calibration_on_restart(self):
        calibrated = _make_ramp((1.0, 0.93, 0.80), size=16)
        state = {1: calibrated}
        fail_writes = {"block": False}
        ctrl1 = _FakeGammaController(
            state,
            search_steps=0,
            persists=True,
            reject_fn=lambda k, r: fail_writes["block"],
        )
        self.assertTrue(ctrl1.set_dimming(1, 0.3))
        self.assertAlmostEqual(state[1][0][-1], 0.3, places=4)

        # Simulate quit/refresh restore failing.
        fail_writes["block"] = True
        self.assertFalse(ctrl1.restore())
        self.assertIn(1, ctrl1._written)
        self.assertIn(1, ctrl1._pending_reset)

        # Restarting a new controller in-process (e.g. _refresh_monitors) must
        # NOT adopt the stale 0.3 ramp or lose the original tinted calibration.
        fail_writes["block"] = False
        ctrl2 = _FakeGammaController(state, search_steps=0, persists=True)
        self.assertTrue(GammaController._ramps_match(state[1], calibrated, tolerance=1e-6))
        self.assertTrue(GammaController._ramps_match(ctrl2._original[1], calibrated, tolerance=1e-6))
        self.assertEqual(ctrl2._written, {})

    def test_failed_restore_retries_successfully_when_display_recovers(self):
        calibrated = _make_ramp((0.99, 0.95, 0.86), size=16)
        state = {1: calibrated}
        blocked = {"on": False}
        ctrl = _FakeGammaController(state, search_steps=0, reject_fn=lambda k, r: blocked["on"])
        self.assertTrue(ctrl.set_dimming(1, 0.25))

        blocked["on"] = True
        self.assertFalse(ctrl.restore())
        self.assertIn(1, ctrl._pending_reset)

        # Calling restore() again once writes work must still restore display 1.
        blocked["on"] = False
        self.assertTrue(ctrl.restore())
        self.assertTrue(GammaController._ramps_match(state[1], calibrated, tolerance=1e-6))
        self.assertEqual(ctrl._written, {})

    def test_stale_black_and_dimmed_ramps_cleared_on_restart(self):
        # Crashed previous FlexLux left display 1 black (0.0) and display 2 dimmed (0.4).
        state = {
            1: _make_ramp((0.0, 0.0, 0.0), size=16),
            2: _make_ramp((0.4, 0.4, 0.4), size=16),
            3: _make_ramp((1.0, 0.60, 0.22), size=16),  # crashed 2300K warmth
        }
        ctrl = _FakeGammaController(state, search_steps=0, persists=True)
        neutral = _make_ramp((1.0, 1.0, 1.0), size=16)
        for key in (1, 2, 3):
            self.assertTrue(GammaController._ramps_match(state[key], neutral, tolerance=1e-6))
        # Subsequent dimming scales neutral, never double-dimming or stuck black.
        self.assertTrue(ctrl.set_dimming(1, 0.5))
        self.assertAlmostEqual(state[1][0][-1], 0.5, places=4)

    def test_macos_fresh_startup_preserves_warm_colorsync_but_clears_black(self):
        warm_profile = _make_ramp((1.0, 0.80, 0.45), size=16)
        black_stale = _make_ramp((0.0, 0.0, 0.0), size=16)
        state = {1: warm_profile, 2: black_stale}
        ctrl = _FakeGammaController(state, search_steps=0, persists=False)
        self.assertTrue(GammaController._ramps_match(ctrl._original[1], warm_profile, tolerance=1e-6))
        self.assertTrue(GammaController._ramps_match(state[1], warm_profile, tolerance=1e-6))
        # All-black ramp is still neutralized even on non-persistent platforms.
        neutral = _make_ramp((1.0, 1.0, 1.0), size=16)
        self.assertTrue(GammaController._ramps_match(state[2], neutral, tolerance=1e-6))

    def test_silent_ignored_write_detected_and_bounded(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base}
        ctrl = _FakeGammaController(
            state,
            search_steps=7,
            ignore_fn=lambda k, r: True,  # OS returns True but ignores all writes.
        )
        ok = ctrl.set_dimming(1, 0.5)
        self.assertFalse(ok)
        self.assertTrue(ctrl.dimming_rejected(1))
        # Bounded: 1 initial attempt + at most 7 binary search attempts (and stops
        # before delta <= 2*tolerance so it NEVER false-matches base).
        self.assertLessEqual(len(ctrl.write_calls), 8)
        self.assertNotIn(1, ctrl._written)
        # Overlay handoff succeeds cleanly because nothing dimmed was applied.
        self.assertTrue(ctrl.clear_dimming(1))
        self.assertFalse(ctrl.dimming_rejected(1))

    def test_hdr_skips_writes_without_search_and_allows_overlay_fallback(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base, 2: _make_ramp((1.0, 1.0, 1.0), size=16)}
        ctrl = _FakeGammaController(state, search_steps=7, hdr_keys={1})

        self.assertFalse(ctrl.set_dimming(1, 0.4))
        self.assertTrue(ctrl.dimming_rejected(1))
        # HDR display never gets hammered by writes or binary search.
        self.assertEqual(ctrl.write_calls, [])
        self.assertTrue(ctrl.clear_dimming(1))

        # Independent SDR display 2 still dims to full black (0.0) normally.
        self.assertTrue(ctrl.set_dimming(2, 0.0))
        self.assertAlmostEqual(state[2][0][-1], 0.0, places=6)
        self.assertAlmostEqual(state[1][0][-1], 1.0, places=6)

    def test_mid_session_hdr_triggers_reapply_fallback_without_double_dim(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base}
        ctrl = _FakeGammaController(state, search_steps=0)
        self.assertTrue(ctrl.set_dimming(1, 0.5))
        self.assertAlmostEqual(state[1][0][-1], 0.5, places=4)

        # User toggles HDR on mid-session while display 1 is gamma-dimmed.
        ctrl.hdr_keys.add(1)
        failed = ctrl.reapply()
        self.assertEqual(failed, [1])
        # Gamma was reset to original before handing off to overlay.
        self.assertTrue(GammaController._ramps_match(state[1], base, tolerance=1e-6))
        self.assertTrue(ctrl.clear_dimming(1))

    def test_prevent_double_dim_when_reset_fails_or_write_is_ignored(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base}
        ignore_writes = {"on": False}
        ctrl = _FakeGammaController(
            state,
            search_steps=0,
            ignore_fn=lambda k, r: ignore_writes["on"],
        )
        # First dim succeeds (screen is now at 0.5).
        self.assertTrue(ctrl.set_dimming(1, 0.5))
        self.assertAlmostEqual(state[1][0][-1], 0.5, places=4)

        # Now writes start being silently ignored -> further dim fails.
        ignore_writes["on"] = True
        self.assertFalse(ctrl.set_dimming(1, 0.2))
        # clear_dimming MUST return False while hardware still reads 0.5,
        # preventing an overlay from stacking on top of gamma dimming.
        self.assertFalse(ctrl.clear_dimming(1))
        self.assertIn(1, ctrl._pending_reset)

        # Once writes work again, reapply() completes the reset and reports [1].
        ignore_writes["on"] = False
        self.assertEqual(ctrl.reapply(), [1])
        self.assertTrue(GammaController._ramps_match(state[1], base, tolerance=1e-6))
        self.assertTrue(ctrl.clear_dimming(1))

    def test_prevent_double_dim_on_mutated_ignored_write(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base}
        # First write claims success but hardware ends up clamped at 0.7 instead of 0.3.
        block_reset = {"on": True}
        ctrl = _FakeGammaController(
            state,
            search_steps=0,
            ignore_fn=lambda k, r: True if r[0][-1] < 0.9 else block_reset["on"],
            mutate_on_ignore=lambda k, r: _make_ramp((0.7, 0.7, 0.7), size=16) if r[0][-1] < 0.9 else None,
        )
        self.assertFalse(ctrl.set_dimming(1, 0.3))
        self.assertAlmostEqual(state[1][0][-1], 0.7, places=4)
        # Because hardware was mutated to 0.7 and reset is blocked, clear_dimming refuses handoff.
        self.assertFalse(ctrl.clear_dimming(1))
        # Once reset is allowed, clear_dimming resets to base and succeeds.
        block_reset["on"] = False
        self.assertTrue(ctrl.clear_dimming(1))
        self.assertTrue(GammaController._ramps_match(state[1], base, tolerance=1e-6))

    def test_clear_dimming_preserves_warmth_while_removing_dimming(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base}
        # Reject ramps whose blue channel drops below 0.35 (simulating Windows range limit).
        ctrl = _FakeGammaController(
            state,
            search_steps=7,
            reject_fn=lambda k, r: r[2][-1] < 0.35,
        )
        warm = (1.0, 0.75, 0.5)
        self.assertTrue(ctrl.set_warmth(warm, [1]))
        # Dimming + warmth pushes blue to 0.25 -> rejected, binary search applies partial.
        self.assertFalse(ctrl.set_dimming(1, 0.5))
        self.assertTrue(ctrl.dimming_rejected(1))
        # clear_dimming removes dimming and restores warmth-only (1.0, 0.75, 0.5).
        self.assertTrue(ctrl.clear_dimming(1))
        self.assertAlmostEqual(state[1][0][-1], 1.0, places=3)
        self.assertAlmostEqual(state[1][1][-1], 0.75, places=3)
        self.assertAlmostEqual(state[1][2][-1], 0.5, places=3)

    def test_warmth_log_distinguishes_requests_from_external_changes(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base}
        ctrl = _FakeGammaController(state, search_steps=0)
        with self.assertLogs("FlexLux") as events:
            ctrl.set_warmth((1.0, 0.8, 0.6), [1])
            ctrl.set_warmth((1.0, 0.7, 0.5), [1])
            state[1] = base
            ctrl.reapply()
            ctrl.reapply()
            ctrl.set_warmth((1.0, 1.0, 1.0), [])
        self.assertEqual(len(events.output), 3)
        self.assertIn("Warmth requested on", events.output[0])
        self.assertIn("reapply=verified", events.output[1])
        self.assertIn("Warmth requested off", events.output[2])

    def test_reapply_bounds_repeated_warmth_failures(self):
        base = _make_ramp((1.0, 1.0, 1.0), size=16)
        state = {1: base}
        ignore = {"on": False}
        ctrl = _FakeGammaController(state, search_steps=0, ignore_fn=lambda k, r: ignore["on"])
        self.assertTrue(ctrl.set_warmth((1.0, 0.8, 0.6), [1]))

        # OS resets display back to base and ignores further writes.
        state[1] = base
        ignore["on"] = True
        ctrl.write_calls.clear()
        for _ in range(10):
            ctrl.reapply()
        self.assertEqual(len(ctrl.write_calls), GammaController._MAX_REAPPLY_FAILURES)

    def test_independent_monitor_full_black_level_zero(self):
        cal1 = _make_ramp((1.0, 0.95, 0.88), size=16)
        cal2 = _make_ramp((0.98, 1.0, 0.92), size=16)
        state = {1: cal1, 2: cal2}
        ctrl = _FakeGammaController(state, search_steps=0, persists=False)

        # Monitor 1 goes full black (level=0.0) while monitor 2 stays completely usable.
        self.assertTrue(ctrl.set_dimming(1, 0.0))
        self.assertEqual([round(ch[-1], 6) for ch in state[1]], [0.0, 0.0, 0.0])
        self.assertTrue(GammaController._ramps_match(state[2], cal2, tolerance=1e-6))

        # Restoring monitor 1 brings back its exact original calibration.
        self.assertTrue(ctrl.set_dimming(1, 1.0))
        self.assertTrue(GammaController._ramps_match(state[1], cal1, tolerance=1e-6))

    def test_first_write_readback_none_tracks_display_and_blocks_overlay_takeover(self):
        cal = _make_ramp((1.0, 0.94, 0.82), size=16)
        state = {1: cal}
        block_reset = {"on": True}
        ctrl = _FakeGammaController(
            state,
            search_steps=0,
            persists=False,
            reject_fn=lambda k, r: block_reset["on"] and r[0][-1] > 0.5,
        )

        # First write applies full black (0.0) to hardware, but readback returns None.
        ctrl.read_fail_keys.add(1)
        self.assertFalse(ctrl.set_dimming(1, 0.0))
        self.assertEqual([round(ch[-1], 6) for ch in state[1]], [0.0, 0.0, 0.0])
        self.assertTrue(ctrl.dimming_rejected(1))
        self.assertIn(1, ctrl._written)
        self.assertIn(1, ctrl._pending_reset)

        # While readback is still None and reset fails, hardware remains black;
        # clear_dimming MUST refuse overlay takeover.
        self.assertFalse(ctrl.clear_dimming(1))
        self.assertEqual([round(ch[-1], 6) for ch in state[1]], [0.0, 0.0, 0.0])
        self.assertEqual(ctrl.reapply(), [])

        # Once writes and readback recover, clear_dimming verifies restoration of
        # the original tinted calibration (never neutral or black) and approves handoff.
        block_reset["on"] = False
        ctrl.read_fail_keys.discard(1)
        self.assertTrue(ctrl.clear_dimming(1))
        self.assertTrue(GammaController._ramps_match(state[1], cal, tolerance=1e-6))
        self.assertEqual(ctrl._written, {})
        self.assertEqual(ctrl._pending_reset, set())

    def test_readback_none_after_warmth_active_blocks_double_dimming(self):
        cal = _make_ramp((1.0, 0.94, 0.82), size=16)
        state = {1: cal}
        ctrl = _FakeGammaController(state, search_steps=0, persists=False)
        warm = (1.0, 0.8, 0.6)
        self.assertTrue(ctrl.set_warmth(warm, [1]))
        warm_expected = ctrl._scaled(1, warm)

        # Warmth is already in _written[1]; now dimming writes 0.5 with readback None.
        ctrl.read_fail_keys.add(1)
        self.assertFalse(ctrl.set_dimming(1, 0.5))
        self.assertAlmostEqual(state[1][0][-1], 0.5, places=4)
        self.assertIn(1, ctrl._pending_reset)

        # clear_dimming must not treat _written[1] == warmth as still valid.
        self.assertFalse(ctrl.clear_dimming(1))

        # Once readback recovers, clear_dimming restores warmth-only on cal.
        ctrl.read_fail_keys.discard(1)
        self.assertTrue(ctrl.clear_dimming(1))
        self.assertTrue(GammaController._ramps_match(state[1], warm_expected, tolerance=1e-6))
        self.assertNotIn(1, ctrl._pending_reset)

    def test_failed_restore_after_readback_none_recovers_tinted_calibration_on_restart(self):
        cal = _make_ramp((1.0, 0.94, 0.82), size=16)
        for level in (0.5, 0.0):
            gamma_mod._UNRESTORED_BASES.clear()
            state = {1: cal}
            block_writes = {"on": False}
            ctrl1 = _FakeGammaController(
                state,
                search_steps=0,
                persists=False,
                reject_fn=lambda k, r: block_writes["on"],
            )
            ctrl1.read_fail_keys.add(1)
            self.assertFalse(ctrl1.set_dimming(1, level))
            self.assertAlmostEqual(state[1][0][-1], level, places=4)

            # Restore fails while writes are blocked and readback returns None.
            block_writes["on"] = True
            self.assertFalse(ctrl1.restore())
            self.assertAlmostEqual(state[1][0][-1], level, places=4)

            # Restarting in-process on a non-persistent platform must recover
            # the original tinted calibration instead of adopting the dimmed ramp
            # or resetting a black ramp to neutral.
            block_writes["on"] = False
            ctrl2 = _FakeGammaController(state, search_steps=0, persists=False)
            self.assertTrue(GammaController._ramps_match(state[1], cal, tolerance=1e-6))
            self.assertTrue(GammaController._ramps_match(ctrl2._original[1], cal, tolerance=1e-6))
            self.assertEqual(ctrl2._written, {})

    def test_binary_search_readback_none_keeps_display_tracked_until_verified_reset(self):
        cal = _make_ramp((1.0, 0.94, 0.82), size=16)
        state = {1: cal}
        read_fail = {"on": False}
        block_reset = {"on": True}

        class _SearchReadFailController(_FakeGammaController):
            def _read(self, key):
                if read_fail["on"]:
                    return None
                return super()._read(key)

            def _write(self, key, ramps):
                if ramps[0][-1] < 0.1:
                    return False  # reject initial 0.0 attempt
                if block_reset["on"] and ramps[0][-1] > 0.9:
                    return False  # reset blocked while display is stuck
                if ramps[0][-1] < 0.9:
                    read_fail["on"] = True  # binary search step applies, then readback fails
                return super()._write(key, ramps)

        ctrl = _SearchReadFailController(state, search_steps=7, persists=True)
        self.assertFalse(ctrl.set_dimming(1, 0.0))
        self.assertAlmostEqual(state[1][0][-1], 0.5, places=4)
        self.assertIn(1, ctrl._written)
        self.assertIn(1, ctrl._pending_reset)

        # Overlay takeover refused while hardware is still at 0.5 and readback is None.
        self.assertFalse(ctrl.clear_dimming(1))
        self.assertAlmostEqual(state[1][0][-1], 0.5, places=4)

        # Once writes and readback work again, original tinted ramp is restored cleanly.
        block_reset["on"] = False
        read_fail["on"] = False
        self.assertTrue(ctrl.clear_dimming(1))
        self.assertTrue(GammaController._ramps_match(state[1], cal, tolerance=1e-6))
        self.assertEqual(ctrl._written, {})
        self.assertEqual(ctrl._pending_reset, set())


class MacGammaControllerTests(unittest.TestCase):
    def setUp(self):
        gamma_mod._UNRESTORED_BASES.clear()

    def tearDown(self):
        gamma_mod._UNRESTORED_BASES.clear()

    def _make_fake_cg(self, displays, hdr_ids=None, fail_write_ids=None,
                      ignore_write_ids=None, fail_read_ids=None):
        hdr_ids = set(hdr_ids) if hdr_ids is not None else set()
        fail_write_ids = fail_write_ids if fail_write_ids is not None else set()
        ignore_write_ids = ignore_write_ids if ignore_write_ids is not None else set()
        fail_read_ids = fail_read_ids if fail_read_ids is not None else set()
        originals = {k: tuple(list(ch) for ch in v) for k, v in displays.items()}
        released = []
        restore_all_calls = []

        class FakeCG:
            def CGGetOnlineDisplayList(self, max_d, ids_buf, count_ptr):
                keys = list(displays.keys())[:max_d]
                for i, k in enumerate(keys):
                    ids_buf[i] = k
                count_ptr._obj.value = len(keys)
                return 0

            def CGGetDisplayTransferByTable(self, key, cap, r, g, b, count_ptr):
                if key not in displays or key in fail_read_ids:
                    return -1
                ramps = displays[key]
                n = min(cap, len(ramps[0]))
                for i in range(n):
                    r[i] = ramps[0][i]
                    g[i] = ramps[1][i]
                    b[i] = ramps[2][i]
                count_ptr._obj.value = n
                return 0

            def CGSetDisplayTransferByTable(self, key, size, r, g, b):
                if key in fail_write_ids:
                    return -1
                if key in ignore_write_ids:
                    return 0  # silent success
                displays[key] = (
                    [r[i] for i in range(size)],
                    [g[i] for i in range(size)],
                    [b[i] for i in range(size)],
                )
                return 0

            def CGDisplayCopyColorSpace(self, key):
                return 0x1000 + key

            def CGColorSpaceIsHDR(self, cs):
                return (cs - 0x1000) in hdr_ids

            def CGColorSpaceRelease(self, cs):
                released.append(cs)

            def CGDisplayRestoreColorSyncSettings(self):
                restore_all_calls.append(True)
                for k, orig in originals.items():
                    displays[k] = tuple(list(ch) for ch in orig)

        return FakeCG(), released, restore_all_calls

    def test_mac_level_zero_hdr_and_colorsync_restore_fallback(self):
        cal1 = _make_ramp((1.0, 0.94, 0.85), size=32)
        cal2 = _make_ramp((1.0, 1.0, 1.0), size=32)
        displays = {1: cal1, 2: cal2}
        fail_write = set()
        cg, released, restore_all = self._make_fake_cg(displays, hdr_ids={2}, fail_write_ids=fail_write)

        ctrl = MacGammaController(cg=cg)
        self.assertEqual(ctrl.keys(), [1, 2])

        # HDR display 2 is detected and skipped cleanly; CGColorSpaceRelease always runs.
        self.assertFalse(ctrl.set_dimming(2, 0.5))
        self.assertTrue(ctrl.dimming_rejected(2))
        self.assertIn(0x1002, released)

        # SDR display 1 supports level 0 (full black) independently.
        self.assertTrue(ctrl.set_dimming(1, 0.0))
        self.assertAlmostEqual(displays[1][0][-1], 0.0, places=6)
        self.assertAlmostEqual(displays[2][0][-1], 1.0, places=6)

        # If per-display restore fails on quit, CGDisplayRestoreColorSyncSettings recovers it.
        fail_write.add(1)
        self.assertTrue(ctrl.restore())
        self.assertEqual(len(restore_all), 1)
        self.assertTrue(GammaController._ramps_match(displays[1], cal1, tolerance=1e-4))

    def test_mac_first_write_readback_none_blocks_overlay_until_verified_reset(self):
        cal1 = _make_ramp((1.0, 0.94, 0.85), size=32)
        displays = {1: cal1}
        fail_read = set()
        cg, _, _ = self._make_fake_cg(displays, fail_read_ids=fail_read)

        ctrl = MacGammaController(cg=cg)
        self.assertEqual(ctrl._SEARCH_STEPS, 0)

        # First write sets display black, but CoreGraphics readback fails.
        fail_read.add(1)
        self.assertFalse(ctrl.set_dimming(1, 0.0))
        self.assertAlmostEqual(displays[1][0][-1], 0.0, places=6)
        self.assertTrue(ctrl.dimming_rejected(1))
        self.assertFalse(ctrl.clear_dimming(1))
        self.assertEqual(ctrl.reapply(), [])

        # Once readback succeeds again, reapply resets to the original tinted
        # ColorSync calibration and signals overlay fallback safely.
        fail_read.discard(1)
        self.assertEqual(ctrl.reapply(), [1])
        self.assertTrue(GammaController._ramps_match(displays[1], cal1, tolerance=1e-4))
        self.assertTrue(ctrl.clear_dimming(1))
        self.assertEqual(ctrl._written, {})
        self.assertEqual(ctrl._pending_reset, set())


class WindowsGammaControllerTests(unittest.TestCase):
    def setUp(self):
        gamma_mod._UNRESTORED_BASES.clear()

    def tearDown(self):
        gamma_mod._UNRESTORED_BASES.clear()

    def test_displayconfig_struct_sizes_match_win32_abi(self):
        self.assertEqual(ctypes.sizeof(_DisplayConfigPathInfo), 72)
        self.assertEqual(ctypes.sizeof(_DisplayConfigModeInfo), 64)
        # Header is 20 bytes + 32 WCHARs (2 bytes each on Windows -> 84 bytes).
        self.assertEqual(
            ctypes.sizeof(_DisplayConfigSourceDeviceName),
            20 + 32 * ctypes.sizeof(ctypes.c_wchar),
        )
        self.assertEqual(ctypes.sizeof(_DisplayConfigGetAdvancedColorInfo), 32)

    def test_windows_dc_arguments_mirror_skip_and_hdr_detection(self):
        cal1 = _make_ramp((1.0, 0.95, 0.86), size=_RAMP_SIZE)
        cal2 = _make_ramp((1.0, 1.0, 1.0), size=_RAMP_SIZE)
        ramps = {
            r"\\.\DISPLAY1": cal1,
            r"\\.\DISPLAY2": cal2,
        }
        devices = [
            (r"\\.\DISPLAY1", _DISPLAY_DEVICE_ATTACHED_TO_DESKTOP),
            (r"\\.\DISPLAY_MIRROR", _DISPLAY_DEVICE_ATTACHED_TO_DESKTOP | _DISPLAY_DEVICE_MIRRORING_DRIVER),
            (r"\\.\DISPLAY2", _DISPLAY_DEVICE_ATTACHED_TO_DESKTOP),
        ]
        dc_calls = []
        deleted_dcs = []
        hdr_devices = {r"\\.\DISPLAY2"}

        class FakeUser32:
            def EnumDisplayDevicesW(self, _unused, index, dev_ptr, _flags):
                if index >= len(devices):
                    return 0
                name, flags = devices[index]
                dev_ptr._obj.DeviceName = name
                dev_ptr._obj.StateFlags = flags
                return 1

            def GetDisplayConfigBufferSizes(self, _flags, npaths_ptr, nmodes_ptr):
                npaths_ptr._obj.value = 2
                nmodes_ptr._obj.value = 2
                return 0

            def QueryDisplayConfig(self, _flags, npaths_ptr, paths, nmodes_ptr, _modes, _topo):
                npaths_ptr._obj.value = 2
                for idx in range(2):
                    paths[idx].sourceInfo.adapterId.LowPart = 1
                    paths[idx].sourceInfo.id = idx + 1
                    paths[idx].targetInfo.adapterId.LowPart = 1
                    paths[idx].targetInfo.id = idx + 10
                return 0

            def DisplayConfigGetDeviceInfo(self, ptr):
                obj = ptr._obj
                if obj.header.type == _DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME:
                    obj.viewGdiDeviceName = r"\\.\DISPLAY1" if obj.header.id == 1 else r"\\.\DISPLAY2"
                    return 0
                if obj.header.type == _DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO:
                    dev = r"\\.\DISPLAY1" if obj.header.id == 10 else r"\\.\DISPLAY2"
                    obj.value = _ADVANCED_COLOR_ENABLED if dev in hdr_devices else 0
                    return 0
                return 1

        class FakeGdi32:
            def __init__(self):
                self._next_hdc = 100
                self._open = {}

            def CreateDCW(self, driver, device, port, dm):
                dc_calls.append((driver, device, port, dm))
                if driver != "DISPLAY" or device not in ramps:
                    return 0
                hdc = self._next_hdc
                self._next_hdc += 1
                self._open[hdc] = device
                return hdc

            def DeleteDC(self, hdc):
                deleted_dcs.append(hdc)
                self._open.pop(hdc, None)
                return 1

            def GetDeviceGammaRamp(self, hdc, ramp_ptr):
                dev = self._open.get(hdc)
                if dev is None:
                    return 0
                arr = ramp_ptr._obj
                for ch_idx, values in enumerate(ramps[dev]):
                    for i, v in enumerate(values):
                        arr[ch_idx][i] = int(round(v * 65535))
                return 1

            def SetDeviceGammaRamp(self, hdc, ramp_ptr):
                dev = self._open.get(hdc)
                if dev is None:
                    return 0
                arr = ramp_ptr._obj
                ramps[dev] = tuple([arr[ch_idx][i] / 65535 for i in range(_RAMP_SIZE)] for ch_idx in range(3))
                return 1

        class FakeShell32:
            def ShellExecuteW(self, *args):
                return 42

        ctrl = WindowsGammaController(user32=FakeUser32(), gdi32=FakeGdi32(), shell32=FakeShell32())
        # Mirroring driver skipped; exact per-display CreateDCW("DISPLAY", device, None, None) used.
        self.assertEqual(ctrl.keys(), [r"\\.\DISPLAY1", r"\\.\DISPLAY2"])
        self.assertTrue(dc_calls)
        for driver, device, port, dm in dc_calls:
            self.assertEqual(driver, "DISPLAY")
            self.assertIn(device, (r"\\.\DISPLAY1", r"\\.\DISPLAY2"))
            self.assertIsNone(port)
            self.assertIsNone(dm)
        self.assertEqual(len(dc_calls), len(deleted_dcs))

        # DISPLAY2 is HDR: warmth skipped on DISPLAY2 while DISPLAY1 succeeds.
        self.assertFalse(ctrl.set_warmth((1.0, 0.85, 0.7), [r"\\.\DISPLAY1", r"\\.\DISPLAY2"]))
        self.assertAlmostEqual(ramps[r"\\.\DISPLAY1"][2][-1], 0.86 * 0.7, places=2)
        self.assertAlmostEqual(ramps[r"\\.\DISPLAY2"][2][-1], 1.0, places=3)

        # Restore returns DISPLAY1 to its original tinted calibration.
        self.assertTrue(ctrl.restore())
        self.assertTrue(GammaController._ramps_match(ramps[r"\\.\DISPLAY1"], cal1, tolerance=1e-3))


class X11GammaControllerTests(unittest.TestCase):
    def setUp(self):
        gamma_mod._UNRESTORED_BASES.clear()
        _x_error_displays.clear()

    def tearDown(self):
        gamma_mod._UNRESTORED_BASES.clear()
        _x_error_displays.clear()

    def test_x11_protocol_error_causes_write_failure_not_silent_success(self):
        cal = _make_ramp((1.0, 0.94, 0.84), size=16)
        ramps = {42: cal}
        trigger_error = {"on": False}
        display_handle = 0xDEADBEEF
        closed = []

        crtc_arr = (ctypes.c_ulong * 1)(42)
        resources = _XRRScreenResources(0, 0, 1, crtc_arr)
        crtc_info = _XRRCrtcInfo(0, 0, 0, 1920, 1080, 1)

        class FakeX11:
            def XOpenDisplay(self, _name):
                return display_handle

            def XCloseDisplay(self, disp):
                closed.append(disp)
                return 0

            def XDefaultRootWindow(self, _disp):
                return 1

            def XSetErrorHandler(self, _handler):
                return None

            def XSync(self, disp, _discard):
                if trigger_error["on"]:
                    _record_x_error(disp, None)

        class FakeXRR:
            def __init__(self):
                self._keepalive = []

            def XRRGetScreenResourcesCurrent(self, _disp, _root):
                return ctypes.pointer(resources)

            def XRRFreeScreenResources(self, _res):
                pass

            def XRRGetCrtcInfo(self, _disp, _res, _crtc):
                return ctypes.pointer(crtc_info)

            def XRRFreeCrtcInfo(self, _info):
                pass

            def XRRGetCrtcGammaSize(self, _disp, _crtc):
                return 16

            def XRRAllocGamma(self, size):
                r = (ctypes.c_ushort * size)()
                g = (ctypes.c_ushort * size)()
                b = (ctypes.c_ushort * size)()
                gamma = _XRRCrtcGamma(size, r, g, b)
                self._keepalive.append((gamma, r, g, b))
                return ctypes.pointer(gamma)

            def XRRGetCrtcGamma(self, _disp, crtc):
                ptr = self.XRRAllocGamma(16)
                g = ptr.contents
                for i in range(16):
                    g.red[i] = int(round(ramps[crtc][0][i] * 65535))
                    g.green[i] = int(round(ramps[crtc][1][i] * 65535))
                    g.blue[i] = int(round(ramps[crtc][2][i] * 65535))
                return ptr

            def XRRSetCrtcGamma(self, _disp, crtc, ptr):
                if trigger_error["on"]:
                    return
                g = ptr.contents
                ramps[crtc] = (
                    [g.red[i] / 65535 for i in range(g.size)],
                    [g.green[i] / 65535 for i in range(g.size)],
                    [g.blue[i] / 65535 for i in range(g.size)],
                )

            def XRRFreeGamma(self, _ptr):
                pass

        ctrl = X11GammaController(x11=FakeX11(), xrr=FakeXRR())
        self.assertEqual(ctrl.keys(), [42])
        self.assertTrue(ctrl.set_warmth((1.0, 0.85, 0.7), [42]))

        # Protocol error during write must return False instead of silent True.
        trigger_error["on"] = True
        self.assertFalse(ctrl._write(42, _make_ramp((0.5, 0.5, 0.5), size=16)))

        # Restore works cleanly once errors clear.
        trigger_error["on"] = False
        self.assertTrue(ctrl.restore())
        self.assertTrue(GammaController._ramps_match(ramps[42], cal, tolerance=1e-3))
        del ctrl
        self.assertIn(display_handle, closed)


class OverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _drain_events(self):
        QCoreApplication.processEvents()

    def test_macos_overlay_stays_hidden_at_neutral_and_recovers_click_through_on_show(self):
        config_calls = []

        def fake_macos_config(widget, geom):
            config_calls.append((widget.isVisible(), widget.alpha, geom))
            return True

        with mock.patch.object(overlay_mod.platform, "system", return_value="Darwin"), \
                mock.patch.object(overlay_mod, "get_ui_config", return_value=_MACOS), \
                mock.patch.object(overlay_mod, "_apply_macos_overlay_config", side_effect=fake_macos_config):
            ov = OverlayWindow(QRect(0, 0, 200, 100))
            try:
                # Zero neutral macOS overlays: stays hidden on init and at alpha=0.
                self.assertFalse(ov.isVisible())
                self.assertTrue(bool(ov.windowFlags() & Qt.WindowTransparentForInput))
                self.assertTrue(bool(ov.windowFlags() & Qt.WindowDoesNotAcceptFocus))
                self.assertTrue(ov.testAttribute(Qt.WA_TransparentForMouseEvents))
                self.assertTrue(ov.testAttribute(Qt.WA_ShowWithoutActivating))
                ov.setTransparency(0)
                self._drain_events()
                self.assertFalse(ov.isVisible())
                self.assertEqual(config_calls, [])

                # Fallback dimming (including alpha=255 full black) shows and applies Cocoa config.
                ov.setTransparency(255)
                self.assertTrue(ov.isVisible())
                self.assertEqual(ov.alpha, 255)
                ov._apply_macos_config_if_visible()
                self.assertEqual(len(config_calls), 1)
                self.assertEqual(config_calls[-1][:2], (True, 255))

                # Returning to neutral hides overlay and cancels any pending config.
                ov.setTransparency(0)
                self.assertFalse(ov.isVisible())
                self.assertFalse(ov._macos_config_timer.isActive())
                ov._apply_macos_config_if_visible()
                self.assertEqual(len(config_calls), 1)

                # Showing again after hide re-applies click-through / Cocoa config.
                ov.setTransparency(180)
                self.assertTrue(ov.isVisible())
                ov._apply_macos_config_if_visible()
                self.assertEqual(len(config_calls), 2)
                self.assertEqual(config_calls[-1][:2], (True, 180))
            finally:
                ov.close()

    def test_macos_overlay_bounded_retry_and_cancel_when_hidden(self):
        attempts = []

        def flaky_config(widget, geom):
            attempts.append(widget.alpha)
            return len(attempts) >= 2

        with mock.patch.object(overlay_mod.platform, "system", return_value="Darwin"), \
                mock.patch.object(overlay_mod, "get_ui_config", return_value=_MACOS), \
                mock.patch.object(overlay_mod, "_apply_macos_overlay_config", side_effect=flaky_config):
            ov = OverlayWindow(QRect(0, 0, 200, 100))
            try:
                ov.setTransparency(255)
                # First attempt fails -> retry timer armed.
                ov._apply_macos_config_if_visible()
                self.assertEqual(len(attempts), 1)
                self.assertTrue(ov._macos_config_timer.isActive())

                # Hiding before retry fires cancels retry cleanly.
                ov.setTransparency(0)
                self.assertFalse(ov._macos_config_timer.isActive())

                # Re-showing resets retry counter and succeeds on the next attempt.
                ov.setTransparency(255)
                ov._apply_macos_config_if_visible()
                self.assertEqual(len(attempts), 2)
                self.assertTrue(ov._macos_config_applied)
                self.assertFalse(ov._macos_config_timer.isActive())
            finally:
                ov.close()

    def test_linux_overlay_supports_alpha_255_clean_clear_and_recovery_from_hidden(self):
        with mock.patch.object(overlay_mod.platform, "system", return_value="Linux"), \
                mock.patch.object(overlay_mod, "get_ui_config", return_value=_LINUX):
            ov = OverlayWindow(QRect(0, 0, 40, 40))
            try:
                self.assertTrue(ov.isVisible())
                self.assertTrue(bool(ov.windowFlags() & Qt.WindowTransparentForInput))

                # Alpha clamping and full-black alpha=255 rendering.
                with self.assertLogs("FlexLux") as events:
                    ov.setTransparency(100)
                    ov.setTransparency(300)
                self.assertEqual(len(events.output), 1)
                self.assertIn("Dimming overlay on", events.output[0])
                self.assertEqual(ov.alpha, 255)
                img = QImage(40, 40, QImage.Format_ARGB32)
                img.fill(Qt.transparent)
                ov.render(img)
                self.assertEqual(img.pixelColor(20, 20).alpha(), 255)
                self.assertEqual(img.pixelColor(20, 20).red(), 0)

                # Painting alpha=0 over the alpha=255 buffer must fully clear via Source mode.
                with self.assertLogs("FlexLux") as events:
                    ov.setTransparency(-5)
                self.assertIn("Dimming overlay off", events.output[0])
                self.assertEqual(ov.alpha, 0)
                ov.render(img)
                self.assertEqual(img.pixelColor(20, 20).alpha(), 0)

                # If hidden externally, setting alpha > 0 recovers visibility.
                ov.hide()
                self.assertFalse(ov.isVisible())
                ov.setTransparency(255)
                self.assertTrue(ov.isVisible())
                self.assertEqual(ov.alpha, 255)
            finally:
                ov.close()

    def test_windows_stacking_enforces_click_through_for_alpha_255(self):
        styles = {
            10: _WS_EX_TOPMOST,  # Overlay missing WS_EX_LAYERED | WS_EX_TRANSPARENT!
            20: _WS_EX_TOPMOST | _WS_EX_LAYERED | _WS_EX_TRANSPARENT,  # Sibling overlay
            30: _WS_EX_TOPMOST,  # Own UI panel
        }
        raised = []

        class FakeUser32:
            def GetWindowLongPtrW(self, hwnd, idx):
                self.last_idx = idx
                return styles.get(hwnd, 0)

            def SetWindowLongPtrW(self, hwnd, idx, val):
                prev = styles.get(hwnd, 0)
                styles[hwnd] = val
                return prev

            def GetWindowRect(self, hwnd, rect_ptr):
                r = rect_ptr._obj
                r.left, r.top, r.right, r.bottom = 0, 0, 100, 100
                return 1

            def GetWindowThreadProcessId(self, hwnd, pid_ptr):
                pid_ptr._obj.value = 999 if hwnd in (10, 20, 30) else 123
                return 1

            def IsWindowVisible(self, hwnd):
                return 1

            def IsIconic(self, hwnd):
                return 0

            def GetClassNameW(self, hwnd, buf, length):
                buf.value = "AppWindow"
                return len(buf.value)

            def EnumWindows(self, cb, lparam):
                # Foreign app (40) above overlay (10), sibling overlay (20), panel (30) below.
                for hwnd in (40, 10, 20, 30):
                    cb(hwnd, lparam)
                return 1

            def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
                raised.append(hwnd)
                return 1

        class FakeDwm:
            def DwmGetWindowAttribute(self, hwnd, attr, val_ptr, size):
                val_ptr._obj.value = 0
                return 0

        stacking = _WindowsOverlayStacking(user32=FakeUser32(), dwm=FakeDwm())
        stacking.ensure_above_apps(10)

        # Overlay 10 now has WS_EX_LAYERED | WS_EX_TRANSPARENT enforced.
        self.assertEqual(styles[10] & (_WS_EX_LAYERED | _WS_EX_TRANSPARENT),
                         _WS_EX_LAYERED | _WS_EX_TRANSPARENT)
        # Overlay 10 raised above app 40; own UI panel 30 kept above overlay; sibling overlay 20 not treated as UI.
        self.assertEqual(raised, [10, 30])

    def test_windows_overlay_alpha_255_and_hidden_recovery(self):
        click_through_calls = []
        stacking_calls = []

        class FakeStacking:
            def ensure_click_through(self, hwnd):
                click_through_calls.append(hwnd)
                return True

            def ensure_above_apps(self, hwnd):
                stacking_calls.append(hwnd)

        with mock.patch.object(overlay_mod.platform, "system", return_value="Windows"), \
                mock.patch.object(overlay_mod, "get_ui_config", return_value=_WINDOWS), \
                mock.patch.object(overlay_mod, "_WindowsOverlayStacking", return_value=FakeStacking()):
            ov = OverlayWindow(QRect(0, 0, 50, 50))
            try:
                self.assertTrue(ov.isVisible())
                self.assertTrue(bool(ov.windowFlags() & Qt.WindowTransparentForInput))
                self.assertTrue(bool(ov.windowFlags() & Qt.WindowDoesNotAcceptFocus))
                ov.setTransparency(255)
                self.assertEqual(ov.alpha, 255)
                self.assertTrue(stacking_calls)

                # Hide externally and recover cleanly at alpha=255.
                ov.hide()
                self.assertFalse(ov.isVisible())
                self.assertFalse(ov._stack_timer.isActive())
                before = len(stacking_calls)
                ov.setTransparency(255)
                self.assertTrue(ov.isVisible())
                self.assertGreater(len(stacking_calls), before)
                self.assertTrue(click_through_calls)
            finally:
                ov.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
