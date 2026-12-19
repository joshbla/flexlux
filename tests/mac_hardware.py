"""Isolated unit tests for macOS brightness backend and brightness-key interceptor.

Uses fakes only (no live CoreGraphics, DisplayServices, m1ddc, CGEventTap, or
QSettings access). Run with:
    venv/bin/python -m unittest tests/mac_hardware.py
"""

import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from flexlux.brightness import mac as mac_mod
from flexlux.brightness import mac_keys as mac_keys_mod


class _FakeDisplay:
    def __init__(self, cg_id, *, builtin=False, mirror_source=0,
                 vendor=0x1e6d, model=0x5b7f, serial=0x1234,
                 bounds=(0, 0, 2560, 1440), ds_brightness=0.5):
        self.cg_id = cg_id
        self.builtin = builtin
        self.mirror_source = mirror_source
        self.vendor = vendor
        self.model = model
        self.serial = serial
        self.bounds = bounds
        self.ds_brightness = ds_brightness


class _CFunc:
    """Callable wrapper accepting ctypes argtypes/restype assignments."""

    def __init__(self, fn):
        self._fn = fn
        self.argtypes = None
        self.restype = None

    def __call__(self, *args, **kwargs):
        return self._fn(*args, **kwargs)


class _FakeCG:
    def __init__(self, displays):
        self.displays = list(displays)
        self._by_id = {d.cg_id: d for d in self.displays}
        self.CGGetOnlineDisplayList = _CFunc(self._get_online_display_list)
        self.CGDisplayMirrorsDisplay = _CFunc(lambda cg_id: self._by_id[cg_id].mirror_source)
        self.CGDisplayIsBuiltin = _CFunc(lambda cg_id: 1 if self._by_id[cg_id].builtin else 0)
        self.CGDisplayBounds = _CFunc(self._display_bounds)
        self.CGDisplayVendorNumber = _CFunc(lambda cg_id: self._by_id[cg_id].vendor)
        self.CGDisplayModelNumber = _CFunc(lambda cg_id: self._by_id[cg_id].model)
        self.CGDisplaySerialNumber = _CFunc(lambda cg_id: self._by_id[cg_id].serial)

    def set_displays(self, displays):
        self.displays = list(displays)
        self._by_id = {d.cg_id: d for d in self.displays}

    def _get_online_display_list(self, max_displays, display_ids, count_ptr):
        count = min(max_displays, len(self.displays))
        for i in range(count):
            display_ids[i] = self.displays[i].cg_id
        count_ptr._obj.value = count
        return 0

    def _display_bounds(self, cg_id):
        x, y, w, h = self._by_id[cg_id].bounds
        return mac_mod._CGRect(mac_mod._CGPoint(x, y), mac_mod._CGSize(w, h))


class _FakeDS:
    def __init__(self, cg):
        self._cg = cg
        self.set_calls = []
        self.DisplayServicesSetBrightness = _CFunc(self._set_brightness)
        self.DisplayServicesGetBrightness = _CFunc(self._get_brightness)

    def _set_brightness(self, cg_id, value):
        val = value.value if hasattr(value, 'value') else float(value)
        self.set_calls.append((cg_id, val))
        self._cg._by_id[cg_id].ds_brightness = val
        return 0

    def _get_brightness(self, cg_id, out_ptr):
        out_ptr._obj.value = self._cg._by_id[cg_id].ds_brightness
        return 0


def _completed(stdout="", returncode=0):
    return subprocess.CompletedProcess(args=["m1ddc"], returncode=returncode, stdout=stdout, stderr="")


def _m1ddc_list_entry(idx, name, uuid, vendor, model, serial):
    lines = [f"[{idx}] {name} ({uuid})" if uuid else f"[{idx}] {name}"]
    if vendor is not None:
        lines.append(f"  - Vendor: {vendor} (0x{vendor:x})")
    if model is not None:
        lines.append(f"  - Model: {model} (0x{model:x})")
    if serial is not None:
        lines.append(f"  - Serial: {serial} (0x{serial:x})")
    return "\n".join(lines)


def _wait_until(predicate, timeout=2.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class _MacBackendTestBase(unittest.TestCase):
    def setUp(self):
        self._backends = []
        self._patchers = []
        mac_mod._ddc_locks.clear()
        mac_mod._evict_cached_detection()

    def tearDown(self):
        # Join all backend threads BEFORE stopping patches so no background
        # thread can ever invoke real m1ddc or system libraries.
        for b in self._backends:
            b.cleanup(wait=True)
        for p in reversed(self._patchers):
            p.stop()
        mac_mod._ddc_locks.clear()
        mac_mod._evict_cached_detection()

    def _install_fakes(self, displays, *, m1ddc_path="/opt/homebrew/bin/m1ddc", run_fn=None):
        cg = _FakeCG(displays)
        ds = _FakeDS(cg)

        def fake_load(path):
            if "CoreGraphics" in path:
                return cg
            if "DisplayServices" in path:
                return ds
            raise OSError(f"unexpected library: {path}")

        if run_fn is None:
            def run_fn(cmd, **kwargs):
                return _completed("")

        for p in (
            patch.object(mac_mod.ctypes.cdll, "LoadLibrary", side_effect=fake_load),
            patch.object(mac_mod.shutil, "which", return_value=m1ddc_path),
            patch.object(mac_mod.subprocess, "run", side_effect=run_fn),
        ):
            p.start()
            self._patchers.append(p)
        return cg, ds

    def _spawn_backend(self, *, cancel_event=None, apply_when_ready=False):
        backend = mac_mod.MacBrightnessBackend(cancel_event=cancel_event)
        self._backends.append(backend)
        if apply_when_ready:
            self._finish_discovery(backend)
            backend.apply_completed_detection()
        return backend

    def _finish_discovery(self, backend):
        if backend._discovery_thread is not None:
            backend._discovery_thread.join(timeout=2)
            self.assertFalse(backend._discovery_thread.is_alive())

    def _make_backend(self, displays, *, m1ddc_path="/opt/homebrew/bin/m1ddc",
                      run_fn=None, cancel_event=None, apply_when_ready=True):
        cg, ds = self._install_fakes(displays, m1ddc_path=m1ddc_path, run_fn=run_fn)
        backend = self._spawn_backend(cancel_event=cancel_event, apply_when_ready=apply_when_ready)
        return backend, cg, ds


class TestMacAsyncDiscovery(_MacBackendTestBase):
    def test_discovery_error_releases_provisional_setup_and_allows_retry(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x5656)
        self._install_fakes([ext])
        with patch.object(mac_mod.MacBrightnessBackend, '_parse_m1ddc_display_list',
                          side_effect=RuntimeError('failed discovery')):
            backend = self._spawn_backend()
            self._finish_discovery(backend)
        self.assertTrue(backend.monitors_changed())
        backend.cleanup()
        final = self._spawn_backend()
        self.assertFalse(final.detection_pending())
        self.assertTrue(final.hardware_probe_failed('External Display 1'))
        self.assertFalse(final.monitors_changed())

    def test_construction_and_list_monitors_return_promptly_with_provisional_cg_displays(self):
        builtin = _FakeDisplay(1, builtin=True, vendor=0x0610, model=0xa032, serial=0x1,
                               bounds=(0, 0, 1512, 982), ds_brightness=0.7)
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x1234,
                           bounds=(1512, 0, 2560, 1440))
        list_out = _m1ddc_list_entry(1, "LG ULTRAGEAR", "UUID-LG-PROV", 0x1e6d, 0x5b7f, 0x1234)

        list_started = threading.Event()
        release_list = threading.Event()

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                list_started.set()
                release_list.wait(timeout=2)
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("62\n")
            return _completed("")

        self._install_fakes([builtin, ext], run_fn=fake_run)

        t0 = time.monotonic()
        backend = self._spawn_backend(apply_when_ready=False)
        monitors = backend.list_monitors()
        elapsed = time.monotonic() - t0

        # Construction + list_monitors return promptly while m1ddc is blocked
        self.assertLess(elapsed, 0.2)
        self.assertEqual(monitors, ["Built-in Display", "External Display 1"])
        self.assertTrue(backend.detection_pending())
        self.assertFalse(backend.monitors_changed())
        self.assertTrue(backend.has_hardware_control("Built-in Display"))
        self.assertFalse(backend.has_hardware_control("External Display 1"))
        # Provisional external is pending, not failed
        self.assertFalse(backend.hardware_probe_failed("External Display 1"))
        self.assertEqual(backend.get_brightness("Built-in Display"), 70)
        self.assertEqual(backend.gamma_dimming_key("External Display 1"), 2)
        self.assertEqual(backend.monitor_identity("External Display 1"), "cg:1e6d:5b7f:1234")
        self.assertEqual(backend.get_display_bounds("External Display 1"), (1512, 0, 2560, 1440))

        self.assertTrue(list_started.wait(timeout=1.0))
        release_list.set()

        # Once background discovery completes, monitors_changed -> True, and the
        # list stays provisional until the result is consumed
        self._finish_discovery(backend)
        self.assertTrue(backend.monitors_changed())
        self.assertTrue(backend.detection_pending())
        # Live display list does not mutate under callers until consumed
        self.assertEqual(backend.list_monitors(), ["Built-in Display", "External Display 1"])

    def test_rebuild_consumes_physical_set_cache_without_looping_and_allows_later_retry(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x2345)
        list_out = _m1ddc_list_entry(1, "LG 27GN950", "UUID-CACHE", 0x1e6d, 0x5b7f, 0x2345)
        list_calls = {"count": 0}

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                list_calls["count"] += 1
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("58\n")
            return _completed("")

        self._install_fakes([ext], run_fn=fake_run)

        # 1. Initial backend starts async discovery
        b1 = self._spawn_backend(apply_when_ready=False)
        self.assertTrue(_wait_until(lambda: b1.monitors_changed()))
        self.assertTrue(b1.detection_pending())
        self.assertEqual(list_calls["count"], 1)

        # 2. app.py sees monitors_changed(), cleans up b1, constructs b2
        b1.cleanup()
        t0 = time.monotonic()
        b2 = self._spawn_backend(apply_when_ready=False)
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(b2.list_monitors(), ["LG 27GN950"])
        self.assertFalse(b2.detection_pending())
        self.assertFalse(b2.monitors_changed())
        self.assertTrue(b2.has_hardware_control("LG 27GN950"))
        self.assertEqual(b2.get_brightness("LG 27GN950"), 58)
        # Served from cache: no duplicate m1ddc list call
        self.assertEqual(list_calls["count"], 1)

        # 3. A later retry (wake/failed-write) starts from the known result,
        # not provisional, and re-probes quietly without reporting a change
        b2.cleanup()
        b3 = self._spawn_backend(apply_when_ready=False)
        self.assertFalse(b3.detection_pending())
        self.assertTrue(b3.has_hardware_control("LG 27GN950"))
        self._finish_discovery(b3)
        self.assertEqual(list_calls["count"], 2)
        self.assertFalse(b3.monitors_changed())
        self.assertFalse(b3.detection_pending())

    def test_apply_completed_detection_consumes_in_place_and_clears_cache(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x3456)
        list_out = _m1ddc_list_entry(1, "LG 27GN950", "UUID-INPLACE", 0x1e6d, 0x5b7f, 0x3456)
        list_calls = {"count": 0}

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                list_calls["count"] += 1
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("77\n")
            return _completed("")

        self._install_fakes([ext], run_fn=fake_run)

        b1 = self._spawn_backend(apply_when_ready=False)
        self.assertTrue(_wait_until(lambda: b1.monitors_changed()))
        self.assertTrue(b1.apply_completed_detection())
        self.assertFalse(b1.apply_completed_detection())
        self.assertFalse(b1.monitors_changed())
        self.assertFalse(b1.detection_pending())
        self.assertEqual(b1.list_monitors(), ["LG 27GN950"])
        self.assertTrue(b1.has_hardware_control("LG 27GN950"))
        self.assertEqual(b1.get_brightness("LG 27GN950"), 77)
        self.assertEqual(list_calls["count"], 1)

        # Consumed in place, so a subsequent backend starts from it and re-probes quietly
        b1.cleanup()
        b2 = self._spawn_backend(apply_when_ready=False)
        self.assertFalse(b2.detection_pending())
        self.assertEqual(b2.list_monitors(), ["LG 27GN950"])
        self._finish_discovery(b2)
        self.assertEqual(list_calls["count"], 2)
        self.assertFalse(b2.monitors_changed())

    def test_physical_change_ignores_stale_cache_and_blocks_stale_in_place_apply(self):
        ext1 = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x1111)
        ext2 = _FakeDisplay(3, vendor=0x10ac, model=0xa15b, serial=0x2222)
        list_out = "\n".join([
            _m1ddc_list_entry(1, "LG", "UUID-1", 0x1e6d, 0x5b7f, 0x1111),
            _m1ddc_list_entry(2, "DELL", "UUID-2", 0x10ac, 0xa15b, 0x2222),
        ])

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("50\n")
            return _completed("")

        cg, _ = self._install_fakes([ext1], run_fn=fake_run)
        b1 = self._spawn_backend(apply_when_ready=False)
        self.assertTrue(_wait_until(lambda: b1.monitors_changed()))

        # Physical display set changes before b1 is applied
        cg.set_displays([ext1, ext2])
        self.assertFalse(b1.apply_completed_detection())
        self.assertTrue(b1.monitors_changed())

        # New backend for [ext1, ext2] misses the [ext1] cache and discovers both
        b1.cleanup()
        b2 = self._spawn_backend(apply_when_ready=True)
        self.assertEqual(b2.list_monitors(), ["LG", "DELL"])
        self.assertTrue(b2.has_hardware_control("LG"))
        self.assertTrue(b2.has_hardware_control("DELL"))

    def test_cleanup_cancels_in_flight_discovery_without_polluting_cache(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x5555)
        list_out = _m1ddc_list_entry(1, "LG ULTRAGEAR", "UUID-CANCEL", 0x1e6d, 0x5b7f, 0x5555)

        probe_started = threading.Event()
        release_probe = threading.Event()
        probe_calls = []

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                probe_calls.append(cmd)
                probe_started.set()
                release_probe.wait(timeout=2)
                return _completed("50\n")
            return _completed("")

        self._install_fakes([ext], run_fn=fake_run)
        b1 = self._spawn_backend(apply_when_ready=False)
        self.assertTrue(probe_started.wait(timeout=1.0))

        # Non-blocking cleanup cancels discovery promptly
        t0 = time.monotonic()
        b1.cleanup()
        self.assertLess(time.monotonic() - t0, 0.2)

        release_probe.set()
        b1._discovery_thread.join(timeout=2)
        self.assertEqual(len(probe_calls), 1)
        self.assertFalse(b1.monitors_changed())
        self.assertIsNone(mac_mod._known_detection)

    def test_result_finishing_before_first_pending_check_still_reads_provisional(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x5656)
        list_out = _m1ddc_list_entry(1, "LG 27GN950", "UUID-RACE", 0x1e6d, 0x5b7f, 0x5656)

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("40\n")
            return _completed("")

        self._install_fakes([ext], run_fn=fake_run)
        b1 = self._spawn_backend(apply_when_ready=False)
        # Discovery finishes before the caller ever asks
        self._finish_discovery(b1)
        self.assertEqual(b1.list_monitors(), ["External Display 1"])
        self.assertTrue(b1.detection_pending())
        self.assertTrue(b1.monitors_changed())

        b1.cleanup()
        b2 = self._spawn_backend(apply_when_ready=False)
        self.assertFalse(b2.detection_pending())
        self.assertEqual(b2.list_monitors(), ["LG 27GN950"])

    def test_blocked_link_retries_do_not_go_provisional_or_report_changes(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x7878)
        list_out = _m1ddc_list_entry(1, "LG 27GN950", "UUID-BLOCKED", 0x1e6d, 0x5b7f, 0x7878)
        link = {"blocked": True}

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                if link["blocked"]:
                    return _completed("", returncode=1)
                return _completed("45\n")
            return _completed("")

        self._install_fakes([ext], run_fn=fake_run)
        b = self._spawn_backend(apply_when_ready=False)
        self._finish_discovery(b)
        self.assertTrue(b.monitors_changed())

        # The rebuild adopts the blocked result; retries then reuse it
        for _ in range(3):
            b.cleanup()
            b = self._spawn_backend(apply_when_ready=False)
            self.assertFalse(b.detection_pending())
            self.assertTrue(b.hardware_probe_failed("LG 27GN950"))
            self._finish_discovery(b)
            self.assertFalse(b.monitors_changed())
            self.assertFalse(b.detection_pending())

        # The link recovers: the quiet re-probe reports it, and the rebuild adopts it
        link["blocked"] = False
        b.cleanup()
        b = self._spawn_backend(apply_when_ready=False)
        self.assertFalse(b.has_hardware_control("LG 27GN950"))
        self._finish_discovery(b)
        self.assertTrue(b.monitors_changed())
        b.cleanup()
        b = self._spawn_backend(apply_when_ready=False)
        self.assertFalse(b.detection_pending())
        self.assertTrue(b.has_hardware_control("LG 27GN950"))
        self.assertFalse(b.hardware_probe_failed("LG 27GN950"))
        self.assertEqual(b.get_brightness("LG 27GN950"), 45)


class TestMacBrightnessNonBlocking(_MacBackendTestBase):
    def test_builtin_only_skips_m1ddc_list_and_worker(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _completed("")

        builtin = _FakeDisplay(1, builtin=True, vendor=0x0610, model=0xa032, serial=0x42, ds_brightness=0.65)
        backend, _, ds = self._make_backend([builtin], run_fn=fake_run, apply_when_ready=False)

        self.assertEqual(calls, [])
        self.assertFalse(backend.detection_pending())
        self.assertFalse(backend.monitors_changed())
        self.assertIsNone(backend._ddc_worker)
        self.assertEqual(backend.list_monitors(), ["Built-in Display"])
        self.assertTrue(backend.has_hardware_control("Built-in Display"))
        self.assertFalse(backend.hardware_probe_failed("Built-in Display"))
        self.assertEqual(backend.get_brightness("Built-in Display"), 65)
        backend.set_brightness(40, "Built-in Display")
        self.assertEqual(len(ds.set_calls), 1)
        self.assertAlmostEqual(ds.set_calls[0][1], 0.4, places=3)

    def test_periodic_get_brightness_is_non_blocking_and_updates_from_worker(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x1111)
        list_out = _m1ddc_list_entry(1, "LG ULTRAGEAR", "UUID-LG-1", 0x1e6d, 0x5b7f, 0x1111)

        read_gate = threading.Event()
        read_started = threading.Event()
        probing = {"done": False}

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                if not probing["done"]:
                    return _completed("55\n")
                read_started.set()
                read_gate.wait(timeout=2)
                return _completed("72\n")
            return _completed("")

        backend, _, _ = self._make_backend([ext], run_fn=fake_run)
        probing["done"] = True

        t0 = time.monotonic()
        val1 = backend.get_brightness("LG ULTRAGEAR")
        self.assertEqual(val1, 55)
        self.assertLess(time.monotonic() - t0, 0.2)

        self.assertTrue(read_started.wait(timeout=1.0))

        t1 = time.monotonic()
        val2 = backend.get_brightness("LG ULTRAGEAR")
        self.assertLess(time.monotonic() - t1, 0.2)
        self.assertEqual(val2, 55)

        read_gate.set()
        self.assertTrue(_wait_until(lambda: backend.get_brightness("LG ULTRAGEAR") == 72))

    def test_writes_coalesce_invalidate_cache_and_discard_raced_reads(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x2222)
        list_out = _m1ddc_list_entry(1, "LG ULTRAGEAR", "UUID-LG-2", 0x1e6d, 0x5b7f, 0x2222)

        first_read_started = threading.Event()
        release_first_read = threading.Event()
        set_values = []
        probing = {"done": False}
        read_phase = {"n": 0}

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                if not probing["done"]:
                    return _completed("50\n")
                read_phase["n"] += 1
                if read_phase["n"] == 1:
                    first_read_started.set()
                    release_first_read.wait(timeout=2)
                    return _completed("50\n")
                return _completed("90\n")
            if cmd[3:5] == ["set", "luminance"]:
                set_values.append(int(cmd[5]))
                return _completed("")
            return _completed("")

        backend, _, _ = self._make_backend([ext], run_fn=fake_run)
        probing["done"] = True

        self.assertEqual(backend.get_brightness("LG ULTRAGEAR"), 50)
        self.assertTrue(first_read_started.wait(timeout=1.0))

        backend.set_brightness(60, "LG ULTRAGEAR")
        backend.set_brightness(75, "LG ULTRAGEAR")
        backend.set_brightness(90, "LG ULTRAGEAR")

        self.assertIsNone(backend.get_brightness("LG ULTRAGEAR"))

        release_first_read.set()
        self.assertTrue(_wait_until(lambda: set_values == [90]))
        self.assertTrue(_wait_until(lambda: backend.get_brightness("LG ULTRAGEAR") == 90))
        self.assertEqual(set_values, [90])

    def test_cleanup_does_not_block_ui_and_drops_unstarted_writes(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x3333)
        list_out = _m1ddc_list_entry(1, "LG ULTRAGEAR", "UUID-LG-3", 0x1e6d, 0x5b7f, 0x3333)

        write_started = threading.Event()
        release_write = threading.Event()
        set_values = []

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("40\n")
            if cmd[3:5] == ["set", "luminance"]:
                val = int(cmd[5])
                set_values.append(val)
                if val == 30:
                    write_started.set()
                    release_write.wait(timeout=2)
                return _completed("")
            return _completed("")

        backend, _, _ = self._make_backend([ext], run_fn=fake_run)

        backend.set_brightness(30, "LG ULTRAGEAR")
        self.assertTrue(write_started.wait(timeout=1.0))
        backend.set_brightness(80, "LG ULTRAGEAR")

        t0 = time.monotonic()
        backend.cleanup()
        self.assertLess(time.monotonic() - t0, 0.2)

        release_write.set()
        backend._ddc_worker._thread.join(timeout=2)
        self.assertFalse(backend._ddc_worker._thread.is_alive())
        self.assertEqual(set_values, [30])

    def test_per_uuid_lock_serializes_old_worker_against_new_backend_probe(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x4444)
        list_out = _m1ddc_list_entry(1, "LG ULTRAGEAR", "UUID-SHARED", 0x1e6d, 0x5b7f, 0x4444)

        in_flight_write = threading.Event()
        release_write = threading.Event()
        overlap_detected = threading.Event()
        active_on_uuid = {"count": 0}
        active_guard = threading.Lock()

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if len(cmd) >= 5 and cmd[2] == "UUID-SHARED":
                with active_guard:
                    active_on_uuid["count"] += 1
                    if active_on_uuid["count"] > 1:
                        overlap_detected.set()
                try:
                    if cmd[3:5] == ["set", "luminance"]:
                        in_flight_write.set()
                        release_write.wait(timeout=2)
                        return _completed("")
                    return _completed("60\n")
                finally:
                    with active_guard:
                        active_on_uuid["count"] -= 1
            return _completed("")

        backend1, _, _ = self._make_backend([ext], run_fn=fake_run)

        backend1.set_brightness(65, "LG ULTRAGEAR")
        self.assertTrue(in_flight_write.wait(timeout=1.0))
        backend1.cleanup()

        # Construct second backend immediately while backend1's write still holds UUID lock
        backend2 = self._spawn_backend(apply_when_ready=False)
        time.sleep(0.05)
        self.assertFalse(overlap_detected.is_set())
        release_write.set()
        self._finish_discovery(backend2)

        self.assertFalse(overlap_detected.is_set())
        self.assertTrue(backend2.has_hardware_control("LG ULTRAGEAR"))

    def test_failed_background_read_clears_stale_cache(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x6666)
        list_out = _m1ddc_list_entry(1, "LG ULTRAGEAR", "UUID-CLEAR", 0x1e6d, 0x5b7f, 0x6666)
        probing = {"done": False}
        read_done = threading.Event()

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                if not probing["done"]:
                    return _completed("50\n")
                read_done.set()
                return _completed("", returncode=1)
            return _completed("")

        backend, _, _ = self._make_backend([ext], run_fn=fake_run)
        probing["done"] = True

        self.assertEqual(backend.get_brightness("LG ULTRAGEAR"), 50)
        self.assertTrue(read_done.wait(timeout=1.0))
        self.assertTrue(_wait_until(lambda: backend.get_brightness("LG ULTRAGEAR") is None))


class TestMacBrightnessAmbiguity(_MacBackendTestBase):
    def test_two_identical_serial_zero_monitors_never_target_ddc(self):
        d1 = _FakeDisplay(2, vendor=0x10ac, model=0xa15b, serial=0)
        d2 = _FakeDisplay(3, vendor=0x10ac, model=0xa15b, serial=0)
        list_out = "\n".join([
            _m1ddc_list_entry(1, "DELL U2720Q", "UUID-DELL-1", 0x10ac, 0xa15b, 0),
            _m1ddc_list_entry(2, "DELL U2720Q", "UUID-DELL-2", 0x10ac, 0xa15b, 0),
        ])
        ddc_cmds = []

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            ddc_cmds.append(cmd)
            return _completed("50\n")

        backend, _, _ = self._make_backend([d1, d2], run_fn=fake_run)
        self.assertEqual(backend.list_monitors(), ["DELL U2720Q", "DELL U2720Q 2"])
        self.assertFalse(backend.has_hardware_control("DELL U2720Q"))
        self.assertFalse(backend.has_hardware_control("DELL U2720Q 2"))
        self.assertFalse(backend.hardware_probe_failed("DELL U2720Q"))
        self.assertFalse(backend.hardware_probe_failed("DELL U2720Q 2"))
        self.assertIsNone(backend.monitor_identity("DELL U2720Q"))
        self.assertIsNone(backend.monitor_identity("DELL U2720Q 2"))
        self.assertEqual(ddc_cmds, [])

    def test_two_identical_nonzero_edids_never_target_ddc_and_preserve_identity(self):
        d1 = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x9999)
        d2 = _FakeDisplay(3, vendor=0x1e6d, model=0x5b7f, serial=0x9999)
        list_out = "\n".join([
            _m1ddc_list_entry(1, "LG 27GN950", "UUID-LG-A", 0x1e6d, 0x5b7f, 0x9999),
            _m1ddc_list_entry(2, "LG 27GN950", "UUID-LG-B", 0x1e6d, 0x5b7f, 0x9999),
        ])
        ddc_cmds = []

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            ddc_cmds.append(cmd)
            return _completed("50\n")

        backend, _, _ = self._make_backend([d1, d2], run_fn=fake_run)
        self.assertEqual(backend.list_monitors(), ["LG 27GN950", "LG 27GN950 2"])
        self.assertFalse(backend.has_hardware_control("LG 27GN950"))
        self.assertFalse(backend.has_hardware_control("LG 27GN950 2"))
        self.assertFalse(backend.hardware_probe_failed("LG 27GN950"))
        self.assertFalse(backend.hardware_probe_failed("LG 27GN950 2"))
        self.assertEqual(backend.monitor_identity("LG 27GN950"), "cg:1e6d:5b7f:9999")
        self.assertEqual(backend.monitor_identity("LG 27GN950 2"), "cg:1e6d:5b7f:9999")
        self.assertEqual(ddc_cmds, [])

    def test_same_model_mixed_serial_zero_and_nonzero_only_controls_nonzero(self):
        d_zero = _FakeDisplay(2, vendor=0x10ac, model=0xa15b, serial=0)
        d_real = _FakeDisplay(3, vendor=0x10ac, model=0xa15b, serial=0x7777)
        list_out = "\n".join([
            _m1ddc_list_entry(1, "DELL U2720Q", "UUID-ZERO", 0x10ac, 0xa15b, 0),
            _m1ddc_list_entry(2, "DELL U2720Q", "UUID-REAL", 0x10ac, 0xa15b, 0x7777),
        ])
        probed_uuids = []

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                probed_uuids.append(cmd[2])
                return _completed("50\n")
            return _completed("")

        backend, _, _ = self._make_backend([d_zero, d_real], run_fn=fake_run)
        self.assertEqual(backend.list_monitors(), ["DELL U2720Q", "DELL U2720Q 2"])
        self.assertFalse(backend.has_hardware_control("DELL U2720Q"))
        self.assertTrue(backend.has_hardware_control("DELL U2720Q 2"))
        self.assertEqual(set(probed_uuids), {"UUID-REAL"})

    def test_single_serial_zero_monitor_matches_cleanly_while_identity_stays_none(self):
        ext = _FakeDisplay(2, vendor=0x30ae, model=0x61ea, serial=0)
        list_out = _m1ddc_list_entry(1, "P27q-20", "UUID-LENOVO", 0x30ae, 0x61ea, 0)

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("64\n")
            return _completed("")

        backend, _, _ = self._make_backend([ext], run_fn=fake_run)
        self.assertEqual(backend.list_monitors(), ["P27q-20"])
        self.assertTrue(backend.has_hardware_control("P27q-20"))
        self.assertFalse(backend.hardware_probe_failed("P27q-20"))
        self.assertIsNone(backend.monitor_identity("P27q-20"))

    def test_duplicate_m1ddc_uuid_and_multiple_m1ddc_matches_refused(self):
        d1 = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x1001)
        d2 = _FakeDisplay(3, vendor=0x10ac, model=0xa15b, serial=0x1002)
        list_out = "\n".join([
            _m1ddc_list_entry(1, "LG", "SAME-UUID", 0x1e6d, 0x5b7f, 0x1001),
            _m1ddc_list_entry(2, "DELL", "SAME-UUID", 0x10ac, 0xa15b, 0x1002),
        ])
        ddc_cmds = []

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            ddc_cmds.append(cmd)
            return _completed("50\n")

        backend, _, _ = self._make_backend([d1, d2], run_fn=fake_run)
        self.assertFalse(backend.has_hardware_control("LG"))
        self.assertFalse(backend.has_hardware_control("DELL"))
        self.assertFalse(backend.hardware_probe_failed("LG"))
        self.assertFalse(backend.hardware_probe_failed("DELL"))
        self.assertEqual(ddc_cmds, [])

    def test_one_cg_display_with_two_m1ddc_entries_refused(self):
        d1 = _FakeDisplay(2, vendor=0x10ac, model=0xa15b, serial=0)
        list_out = "\n".join([
            _m1ddc_list_entry(1, "DELL U2720Q", "UUID-1", 0x10ac, 0xa15b, 0),
            _m1ddc_list_entry(2, "DELL U2720Q", "UUID-2", 0x10ac, 0xa15b, 0),
        ])

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            self.fail(f"Unexpected DDC command: {cmd}")

        backend, _, _ = self._make_backend([d1], run_fn=fake_run)
        self.assertFalse(backend.has_hardware_control("DELL U2720Q"))
        self.assertFalse(backend.hardware_probe_failed("DELL U2720Q"))

    def test_unreadable_zero_edid_refused(self):
        d1 = _FakeDisplay(2, vendor=0, model=0, serial=0)
        list_out = _m1ddc_list_entry(1, "Mystery", "UUID-ZEROEDID", 0, 0, 0)

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            self.fail(f"Unexpected DDC command: {cmd}")

        backend, _, _ = self._make_backend([d1], run_fn=fake_run)
        self.assertFalse(backend.has_hardware_control("External Display 1"))
        self.assertFalse(backend.hardware_probe_failed("External Display 1"))


class TestMacBrightnessWakeAndUnreliable(_MacBackendTestBase):
    def test_unreliable_write_only_ddc_preserved(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0x8888)
        list_out = _m1ddc_list_entry(1, "LG 27GN950", "UUID-KVM", 0x1e6d, 0x5b7f, 0x8888)
        probe_replies = iter(["142\n", "19\n", "88\n"])
        set_calls = []
        extra_gets = []
        probing = {"done": False}

        def fake_run(cmd, **kwargs):
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                if probing["done"]:
                    extra_gets.append(cmd)
                return _completed(next(probe_replies, "50\n"))
            if cmd[3:5] == ["set", "luminance"]:
                set_calls.append(int(cmd[5]))
                return _completed("")
            return _completed("")

        backend, _, _ = self._make_backend([ext], run_fn=fake_run)
        probing["done"] = True

        self.assertTrue(backend.has_hardware_control("LG 27GN950"))
        self.assertFalse(backend.hardware_probe_failed("LG 27GN950"))

        self.assertIsNone(backend.get_brightness("LG 27GN950"))
        backend.set_brightness(73, "LG 27GN950")
        self.assertTrue(_wait_until(lambda: set_calls == [73]))
        self.assertEqual(extra_gets, [])

    def test_retry_on_wake_probe_timeout_missing_entry_and_recovery(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0xaaaa)
        list_out = _m1ddc_list_entry(1, "LG 27GN950", "UUID-WAKE", 0x1e6d, 0x5b7f, 0xaaaa)
        mode = {"stage": "timeout"}

        def fake_run(cmd, **kwargs):
            if mode["stage"] == "timeout":
                if cmd[1:4] == ["display", "list", "detailed"]:
                    return _completed(list_out)
                raise subprocess.TimeoutExpired(cmd, timeout=2)
            if mode["stage"] == "empty_list":
                return _completed("")
            if cmd[1:4] == ["display", "list", "detailed"]:
                return _completed(list_out)
            if cmd[3:5] == ["get", "luminance"]:
                return _completed("50\n")
            return _completed("")

        self._install_fakes([ext], run_fn=fake_run)

        # Stage 1: probe times out during wake -> hardware_probe_failed True
        b_timeout = self._spawn_backend(apply_when_ready=True)
        self.assertFalse(b_timeout.has_hardware_control("LG 27GN950"))
        self.assertTrue(b_timeout.hardware_probe_failed("LG 27GN950"))

        # Stage 2: m1ddc display list doesn't see waking display yet -> hardware_probe_failed True
        mode["stage"] = "empty_list"
        b_unmatched = self._spawn_backend(apply_when_ready=True)
        self.assertEqual(b_unmatched.list_monitors(), ["External Display 1"])
        self.assertFalse(b_unmatched.has_hardware_control("External Display 1"))
        self.assertTrue(b_unmatched.hardware_probe_failed("External Display 1"))

        # Stage 3: monitor wakes up on subsequent retry -> hardware control active, no retry
        mode["stage"] = "awake"
        b_awake = self._spawn_backend(apply_when_ready=True)
        self.assertTrue(b_awake.has_hardware_control("LG 27GN950"))
        self.assertFalse(b_awake.hardware_probe_failed("LG 27GN950"))

    def test_no_wake_retry_when_m1ddc_missing(self):
        ext = _FakeDisplay(2, vendor=0x1e6d, model=0x5b7f, serial=0xbbbb)
        b_no_m1ddc, _, _ = self._make_backend([ext], m1ddc_path=None, apply_when_ready=False)
        self.assertFalse(b_no_m1ddc.detection_pending())
        self.assertFalse(b_no_m1ddc.has_hardware_control("External Display 1"))
        self.assertFalse(b_no_m1ddc.hardware_probe_failed("External Display 1"))

    def test_mirrored_bounds_keys_and_monitors_changed(self):
        builtin = _FakeDisplay(1, builtin=True, vendor=0x0610, model=0xa032, serial=0x1,
                               bounds=(0, 0, 1512, 982))
        ext = _FakeDisplay(2, mirror_source=1, vendor=0x1e6d, model=0x5b7f, serial=0x2,
                           bounds=(0, 0, 1920, 1080))
        backend, cg, _ = self._make_backend([builtin, ext], m1ddc_path=None, apply_when_ready=False)

        self.assertEqual(backend.list_monitors(), ["Built-in Display", "External Display 1 (mirrored)"])
        self.assertTrue(backend.allows_black_dimming("Built-in Display"))
        self.assertTrue(backend.allows_black_dimming("External Display 1 (mirrored)"))
        self.assertEqual(backend.gamma_dimming_key("External Display 1 (mirrored)"), 2)
        self.assertEqual(backend.warmth_output_key("External Display 1 (mirrored)"), 2)
        self.assertEqual(backend.get_display_bounds("External Display 1 (mirrored)"), (0, 0, 1920, 1080))
        self.assertFalse(backend.monitors_changed())

        cg.set_displays([builtin])
        self.assertTrue(backend.monitors_changed())


class _FakeEventTapCG:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.enable_calls = []

    def CGEventTapEnable(self, tap, enable):
        self.enable_calls.append((tap, bool(enable)))
        self.enabled = bool(enable)

    def CGEventTapIsEnabled(self, tap):
        return self.enabled


class TestMacKeyInterceptor(unittest.TestCase):
    def _make_interceptor(self):
        interceptor = mac_keys_mod.MacBrightnessKeyInterceptor()
        fake_cg = _FakeEventTapCG(enabled=True)
        interceptor._cg = fake_cg
        interceptor._tap = 0x1234
        return interceptor, fake_cg

    def test_logger_uses_flexlux_logger(self):
        self.assertEqual(mac_keys_mod.log.name, "FlexLux")
        interceptor, fake_cg = self._make_interceptor()

        with self.assertLogs("FlexLux", level="WARNING") as cm:
            interceptor._event_tap_callback(
                None, mac_keys_mod._kCGEventTapDisabledByTimeout, 0xCAFE, None)
        self.assertTrue(any("disabled by timeout" in m for m in cm.output))
        self.assertEqual(fake_cg.enable_calls, [(0x1234, True)])

    def test_immediate_reenable_on_timeout_and_user_input_with_cooldown(self):
        interceptor, fake_cg = self._make_interceptor()
        clock = {"t": 100.0}

        with patch.object(mac_keys_mod.time, "monotonic", side_effect=lambda: clock["t"]):
            ret = interceptor._event_tap_callback(
                None, mac_keys_mod._kCGEventTapDisabledByTimeout, 0x111, None)
            self.assertEqual(ret, 0x111)
            self.assertEqual(fake_cg.enable_calls, [(0x1234, True)])

            clock["t"] = 100.2
            with self.assertLogs("FlexLux", level="WARNING") as cm:
                interceptor._event_tap_callback(
                    None, mac_keys_mod._kCGEventTapDisabledByUserInput, 0x222, None)
            self.assertEqual(len(fake_cg.enable_calls), 1)
            self.assertTrue(any("deferring re-enable" in m for m in cm.output))

            fake_cg.enabled = False
            interceptor._check_health()
            self.assertEqual(fake_cg.enable_calls, [(0x1234, True), (0x1234, True)])
            self.assertTrue(fake_cg.enabled)

            clock["t"] = 102.0
            interceptor._event_tap_callback(
                None, mac_keys_mod._kCGEventTapDisabledByUserInput, 0x333, None)
            self.assertEqual(len(fake_cg.enable_calls), 3)

    def test_no_reenable_after_stop(self):
        interceptor, fake_cg = self._make_interceptor()
        interceptor.stop()
        self.assertEqual(fake_cg.enable_calls, [(0x1234, False)])

        interceptor._tap = 0x1234
        interceptor._event_tap_callback(
            None, mac_keys_mod._kCGEventTapDisabledByUserInput, 0x444, None)
        interceptor._check_health()
        self.assertEqual(fake_cg.enable_calls, [(0x1234, False)])

    def test_brightness_key_intercept_and_passthrough(self):
        interceptor, _ = self._make_interceptor()
        emitted = []
        interceptor.brightness_key_pressed.connect(lambda d, i: emitted.append((d, i)))

        def make_data1(key_code, key_down=True):
            return (key_code << 16) | ((0x0A if key_down else 0x0B) << 8)

        interceptor._NSEvent = 1
        interceptor._sel_eventWithCGEvent = 2
        interceptor._sel_subtype = 3
        interceptor._sel_data1 = 4
        interceptor._send_ptr_ptr = lambda cls, sel, ev: ev

        interceptor.set_state(intercept_down=True, intercept_up=False)
        data = {"val": make_data1(mac_keys_mod.NX_KEYTYPE_BRIGHTNESS_DOWN, True)}
        interceptor._send_long = lambda obj, sel: (
            mac_keys_mod.NX_SUBTYPE_AUX_CONTROL_BUTTONS if sel == 3 else data["val"]
        )
        res = interceptor._event_tap_callback(None, mac_keys_mod.NX_SYSDEFINED, 0xABC, None)
        self.assertIsNone(res)
        self.assertEqual(emitted[-1], ("down", True))

        data["val"] = make_data1(mac_keys_mod.NX_KEYTYPE_BRIGHTNESS_UP, True)
        res = interceptor._event_tap_callback(None, mac_keys_mod.NX_SYSDEFINED, 0xDEF, None)
        self.assertEqual(res, 0xDEF)
        self.assertEqual(emitted[-1], ("up", False))

        data["val"] = make_data1(mac_keys_mod.NX_KEYTYPE_BRIGHTNESS_DOWN, False)
        count_before = len(emitted)
        res = interceptor._event_tap_callback(None, mac_keys_mod.NX_SYSDEFINED, 0x999, None)
        self.assertEqual(res, 0x999)
        self.assertEqual(len(emitted), count_before)

    def test_diagnose_permission_failure_logs_to_flexlux(self):
        interceptor = mac_keys_mod.MacBrightnessKeyInterceptor()
        with patch.object(mac_keys_mod, "AXIsProcessTrusted", return_value=False), \
                self.assertLogs("FlexLux", level="WARNING") as cm:
            interceptor._diagnose_tap_failure()
        self.assertEqual(interceptor.failure_reason, "permission")
        self.assertTrue(any("Accessibility permission not granted" in m for m in cm.output))


if __name__ == "__main__":
    unittest.main()
