"""Windows/Linux backend: each listed monitor reaches its own hardware, screen
and warmth output, with platform APIs replaced by fakes."""

import threading
import time
import unittest
from unittest import mock

from flexlux.brightness import display_map, sbc_backend
from flexlux.brightness.display_map import NativeOutput


def edid(product, serial=0):
    """Minimal valid EDID base block (hex) for vendor GSM."""
    block = bytearray(128)
    block[0:8] = bytes.fromhex("00ffffffffffff00")
    block[8:10] = bytes.fromhex("1e6d")
    block[10:12] = product.to_bytes(2, "little")
    block[12:16] = serial.to_bytes(4, "little")
    return block.hex()


class FakeScreen:
    def __init__(self, name, rect):
        self._name = name
        self._rect = rect

    def name(self):
        return self._name

    def geometry(self):
        rect = self._rect
        geo = mock.Mock()
        geo.x.return_value = rect[0]
        geo.y.return_value = rect[1]
        geo.getRect.return_value = rect
        return geo


class FakeControl:
    def __init__(self, key, answers=True):
        self.key = key
        self.answers = answers
        self.writes = []

    def get_brightness(self, max_tries=50):
        if not self.answers:
            raise OSError("no reply")
        return 40

    def set_brightness(self, value):
        self.writes.append(value)


class MatchTests(unittest.TestCase):
    def test_unique_edid_matches_its_output(self):
        a, b = NativeOutput("HDMI-1", (0, 0, 1920, 1080), 11), NativeOutput("DP-1", (1920, 0, 2560, 1440), 12)
        result = display_map.match_by_edid([edid(2), edid(1)], [(a, edid(1)), (b, edid(2))])
        self.assertEqual(result, [b, a])

    def test_identical_monitors_stay_unknown(self):
        a, b = NativeOutput("HDMI-1", (0, 0, 1, 1), 11), NativeOutput("DP-1", (1, 0, 1, 1), 12)
        self.assertEqual(display_map.match_by_edid([edid(1), edid(1)], [(a, edid(1)), (b, edid(1))]),
                         [None, None])

    def test_missing_edid_stays_unknown(self):
        a = NativeOutput("HDMI-1", (0, 0, 1, 1), 11)
        self.assertEqual(display_map.match_by_edid([None], [(a, None)]), [None])

    def test_extension_blocks_do_not_matter(self):
        a = NativeOutput("HDMI-1", (0, 0, 1, 1), 11)
        self.assertEqual(display_map.match_by_edid([edid(3)], [(a, edid(3) + "02" * 128)]), [a])


class QtGeometryTests(unittest.TestCase):
    def test_name_wins_over_position(self):
        native = NativeOutput(r"\\.\DISPLAY2", (0, 0, 3840, 2160), r"\\.\DISPLAY2")
        screens = [FakeScreen(r"\\.\DISPLAY1", (0, 0, 1920, 1080)),
                   FakeScreen(r"\\.\DISPLAY2", (3840, 0, 1920, 1080))]
        self.assertEqual(display_map.qt_geometry(native, screens), (3840, 0, 1920, 1080))

    def test_unscaled_origin_identifies_screen_without_name(self):
        native = NativeOutput("X", (3840, 0, 3840, 2160), None)
        screens = [FakeScreen("A", (0, 0, 1920, 1080)), FakeScreen("B", (3840, 0, 1920, 1080))]
        self.assertEqual(display_map.qt_geometry(native, screens), (3840, 0, 1920, 1080))

    def test_ambiguous_screen_is_unknown(self):
        native = NativeOutput("X", (0, 0, 1920, 1080), None)
        screens = [FakeScreen("A", (0, 0, 1920, 1080)), FakeScreen("B", (0, 0, 1920, 1080))]
        self.assertIsNone(display_map.qt_geometry(native, screens))
        named = [FakeScreen("X", (0, 0, 1, 1)), FakeScreen("X", (5, 0, 1, 1))]
        self.assertIsNone(display_map.qt_geometry(native, named))

    def test_off_gui_thread_gives_no_screens(self):
        from PyQt5.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        if app is None:
            app = QGuiApplication([])
        self.assertIsNotNone(display_map.gui_screens())
        seen = []
        thread = threading.Thread(target=lambda: seen.append(display_map.gui_screens()))
        thread.start()
        thread.join()
        self.assertEqual(seen, [None])


class WindowsNameTests(unittest.TestCase):
    def test_name_from_edid_matches_sbc(self):
        block = bytearray.fromhex(edid(1))
        block[54:72] = b"\0\0\0\xfc\0" + b"LG ULTRAGEAR\n"
        # sbc's own Windows naming: manufacturer plus the model it derives.
        self.assertEqual(display_map.windows_monitor_name(block.hex(), r"\\?\DISPLAY#GSM0001#x#{g}"),
                         "LG Electronics ULTRAGEAR")

    def test_name_from_device_id_without_edid(self):
        name = display_map.windows_monitor_name(None, r"\\?\DISPLAY#GSM5B7F#5&1&0&UID4352#{g}")
        self.assertTrue(name.endswith(" 5B7F"), name)


def wait_for(condition, timeout=2):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def settle():
    """Wait until the shared worker has run everything queued so far."""
    done = threading.Event()
    sbc_backend._shared_worker().submit_job(None, done.set)
    assert done.wait(2)


def detected_backend(test):
    """The backend the app builds once the first probe of a setup finishes."""
    first = sbc_backend.SbcBrightnessBackend()
    first.list_monitors()
    test.assertTrue(first.detection_pending())
    test.assertTrue(wait_for(first.monitors_changed))
    first.cleanup()
    backend = sbc_backend.SbcBrightnessBackend()
    test.addCleanup(backend.cleanup)
    backend.list_monitors()
    test.assertFalse(backend.detection_pending())
    return backend


def windows_monitor(n, physical=1):
    return display_map.WindowsMonitor(
        NativeOutput(rf"\\.\DISPLAY{n}", ((n - 1) * 1920, 0, 1920, 1080), rf"\\.\DISPLAY{n}"),
        rf"\\?\DISPLAY#GSM5B7F#5&1&0&UID{n}#{{g}}", physical)


class WindowsBackendTests(unittest.TestCase):
    def setUp(self):
        self.signature = ("one",)
        self.blocked = set()
        sbc_backend._known_detection = None
        patches = [
            mock.patch.object(sbc_backend.platform, "system", return_value="Windows"),
            mock.patch.object(display_map, "windows_monitors",
                              return_value=[windows_monitor(1), windows_monitor(2),
                                            windows_monitor(3), windows_monitor(4, physical=2)]),
            mock.patch.object(display_map, "windows_signature", side_effect=lambda: self.signature),
            mock.patch.object(display_map, "windows_wmi_instances", return_value=["5&1&0&UID3"]),
            mock.patch.object(display_map, "windows_registry_edid",
                              side_effect=lambda device_id: edid(7, serial=int(device_id.split("UID")[1][0]))),
            mock.patch.object(display_map, "windows_monitor_name", return_value="LG"),
            mock.patch.object(display_map, "WindowsVcpControl", self._vcp_control()),
            mock.patch.object(display_map, "WindowsWmiControl", FakeControl),
            mock.patch.object(display_map, "gui_screens", return_value=[
                FakeScreen(r"\\.\DISPLAY2", (1920, 0, 1280, 720)),
                FakeScreen(r"\\.\DISPLAY1", (0, 0, 1280, 720))]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.backend = sbc_backend.SbcBrightnessBackend()
        self.addCleanup(self.backend.cleanup)

    def _vcp_control(self):
        blocked = self.blocked

        class VcpControl(FakeControl):
            def __init__(self, key):
                super().__init__(key, answers=key not in blocked)
        return VcpControl

    def test_each_monitor_keeps_its_own_output(self):
        names = self.backend.list_monitors()
        self.assertEqual(names, ["LG", "LG 2", "LG 3", "LG 4"])
        self.assertEqual(self.backend.get_display_bounds("LG 2"), (1920, 0, 1280, 720))
        self.assertEqual(self.backend.get_display_bounds("LG"), (0, 0, 1280, 720))
        self.assertIsNone(self.backend.get_display_bounds("LG 3"))
        self.assertEqual(self.backend.warmth_output_key("LG 3"), r"\\.\DISPLAY3")
        self.assertNotEqual(self.backend.monitor_identity("LG"), self.backend.monitor_identity("LG 2"))

    def test_controls_follow_device_not_position(self):
        self.backend.list_monitors()
        self.assertEqual(self.backend._monitors["LG 2"].control.key, r"\\?\DISPLAY#GSM5B7F#5&1&0&UID2#{g}")
        self.assertEqual(self.backend._monitors["LG 3"].control.key, "5&1&0&UID3")
        self.backend.set_brightness(55, "LG 2")
        deadline = time.monotonic() + 2
        while not self.backend._monitors["LG 2"].control.writes and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.backend._monitors["LG 2"].control.writes, [55])
        self.assertEqual(self.backend._monitors["LG"].control.writes, [])

    def test_mirrored_output_has_no_hardware_and_no_retry(self):
        backend = detected_backend(self)
        self.assertFalse(backend.has_hardware_control("LG 4"))
        self.assertFalse(backend.hardware_probe_failed("LG 4"))
        self.assertTrue(backend.has_hardware_control("LG"))

    def test_swapped_monitor_is_noticed(self):
        backend = detected_backend(self)
        self.assertFalse(backend.monitors_changed())
        self.signature = ("two",)
        self.assertTrue(backend.monitors_changed())

    def test_detection_does_not_wait_for_hardware(self):
        self.backend.list_monitors()
        self.assertTrue(self.backend.detection_pending())
        self.assertFalse(self.backend.has_hardware_control("LG"))
        self.assertFalse(self.backend.hardware_probe_failed("LG"))

    def test_cold_start_keeps_probe_reading(self):
        backend = detected_backend(self)
        self.assertTrue(backend.has_hardware_control("LG"))
        self.assertEqual(backend.get_brightness("LG"), 40)

    def test_blocked_monitor_does_not_rebuild_again(self):
        self.blocked.add(r"\\?\DISPLAY#GSM5B7F#5&1&0&UID1#{g}")
        backend = detected_backend(self)
        self.assertFalse(backend.has_hardware_control("LG"))
        self.assertTrue(backend.hardware_probe_failed("LG"))
        self.assertTrue(backend.has_hardware_control("LG 2"))
        backend.cleanup()
        # A retry probes the silent monitor again without going provisional.
        retry = sbc_backend.SbcBrightnessBackend()
        self.addCleanup(retry.cleanup)
        retry.list_monitors()
        self.assertFalse(retry.detection_pending())
        self.assertTrue(retry.has_hardware_control("LG 2"))
        settle()
        self.assertFalse(retry.monitors_changed())

    def test_replacing_backend_does_not_wait_for_writes(self):
        backend = detected_backend(self)
        order = []
        started, release = threading.Event(), threading.Event()

        def slow_write(value):
            started.set()
            release.wait(2)
            order.append(("old", value))
        backend._monitors["LG"].control.set_brightness = slow_write
        backend.set_brightness(10, "LG")
        backend.set_brightness(20, "LG 2")
        self.assertTrue(started.wait(2))
        begun = time.monotonic()
        backend.cleanup()
        self.assertLess(time.monotonic() - begun, 0.5)
        replacement = sbc_backend.SbcBrightnessBackend()
        self.addCleanup(replacement.cleanup)
        replacement.list_monitors()
        replacement._monitors["LG 2"].control.set_brightness = lambda value: order.append(("new", value))
        replacement.set_brightness(30, "LG 2")
        release.set()
        settle()
        self.assertEqual(order, [("old", 10), ("new", 30)])
        self.assertEqual(backend._monitors["LG 2"].control.writes, [20])


class FakeMethod:
    """sbc method whose list order can change between calls."""
    infos = []
    calls = []

    @classmethod
    def get_display_info(cls):
        return cls.infos

    @classmethod
    def get_brightness(cls, display):
        cls.calls.append(("get", display))
        return [30]

    @classmethod
    def set_brightness(cls, value, display):
        cls.calls.append(("set", value, display))


class I2C(FakeMethod):
    pass


class DDCUtil(FakeMethod):
    pass


class LinuxTests(unittest.TestCase):
    def test_control_follows_bus_after_reorder(self):
        I2C.infos = [{'index': 0, 'i2c_bus': '/dev/i2c-4'}, {'index': 1, 'i2c_bus': '/dev/i2c-7'}]
        I2C.calls = []
        control = display_map.SbcKeyedControl(I2C, 'i2c_bus', '/dev/i2c-7')
        control.set_brightness(0)
        I2C.infos = [{'index': 0, 'i2c_bus': '/dev/i2c-7'}, {'index': 1, 'i2c_bus': '/dev/i2c-9'}]
        control.set_brightness(50)
        self.assertEqual(I2C.calls, [("set", 1, 1), ("set", 50, 0)])
        I2C.infos = [{'index': 0, 'i2c_bus': '/dev/i2c-9'}]
        with self.assertRaises(LookupError):
            control.get_brightness()

    def test_same_bus_listed_once_and_matched_to_output(self):
        I2C.infos = [{'index': 0, 'i2c_bus': '/dev/i2c-4'}]
        DDCUtil.infos = [{'index': 0, 'i2c_bus': '/dev/i2c-4'}]
        info = [
            {'method': I2C, 'name': 'DELL U2720Q', 'i2c_bus': '/dev/i2c-4', 'index': 0, 'edid': edid(5, 9)},
            {'method': DDCUtil, 'name': 'DELL U2720Q', 'i2c_bus': '/dev/i2c-4', 'index': 0, 'edid': edid(5, 9)},
        ]
        output = NativeOutput("DP-1", (0, 0, 3840, 2160), 77)
        with mock.patch.object(sbc_backend.platform, "system", return_value="Linux"), \
                mock.patch.object(sbc_backend.sbc, "list_monitors_info", return_value=info), \
                mock.patch.object(display_map, "x11_outputs", return_value=[(output, edid(5, 9))]):
            sbc_backend._known_detection = None
            backend = detected_backend(self)
            self.assertEqual(backend.list_monitors(), ["DELL U2720Q"])
            self.assertTrue(backend.has_hardware_control("DELL U2720Q"))
            self.assertEqual(backend.warmth_output_key("DELL U2720Q"), 77)
            self.assertFalse(backend.monitors_changed())

    def test_no_x11_leaves_outputs_unknown(self):
        info = [{'method': I2C, 'name': 'A', 'i2c_bus': '/dev/i2c-4', 'index': 0, 'edid': edid(5)}]
        I2C.infos = info
        with mock.patch.object(sbc_backend.platform, "system", return_value="Linux"), \
                mock.patch.object(sbc_backend.sbc, "list_monitors_info", return_value=info), \
                mock.patch.object(display_map, "x11_outputs", side_effect=OSError("no display")):
            backend = sbc_backend.SbcBrightnessBackend()
            try:
                backend.list_monitors()
                self.assertIsNone(backend.warmth_output_key("A"))
                self.assertIsNone(backend.get_display_bounds("A"))
            finally:
                backend.cleanup()


if __name__ == "__main__":
    unittest.main()
