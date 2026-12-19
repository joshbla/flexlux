"""Isolated startup checks: single instance, login entry and bundle version.

Run with: venv/bin/python tests/startup.py
HOME (and LOCALAPPDATA) point at a temporary folder before flexlux is
imported, so logs and login entries never touch the real account.
"""
import ast
import atexit
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_HOME = tempfile.mkdtemp(prefix="flexlux-startup-")
atexit.register(shutil.rmtree, _HOME, True)
os.environ["HOME"] = _HOME
os.environ["LOCALAPPDATA"] = _HOME
sys.path.insert(0, ROOT)

from PyQt5.QtCore import QCoreApplication, QLockFile  # noqa: E402

from flexlux import autostart  # noqa: E402
from flexlux.single_instance import (SingleInstance, SHOW, ACKNOWLEDGED, UNREACHABLE)  # noqa: E402

_app = QCoreApplication.instance() or QCoreApplication([])


def _child(code):
    """Start a Python child that shares this test's isolated HOME."""
    script = f"import sys; sys.path.insert(0, {ROOT!r})\n" + textwrap.dedent(code)
    return subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=dict(os.environ))


def _wait_with_events(proc, timeout=15):
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if time.monotonic() > deadline:
            proc.kill()
            raise AssertionError("child process timed out")
        _app.processEvents()
        time.sleep(0.01)
    out, err = proc.communicate()
    return out.strip(), err


class SingleInstanceTest(unittest.TestCase):
    def setUp(self):
        self.lock_dir = tempfile.mkdtemp(dir=_HOME)
        self.key = f"flexlux-test-{os.getpid()}-{time.monotonic_ns()}"

    def _child_code(self, body):
        return textwrap.dedent(f"""
            from PyQt5.QtCore import QCoreApplication
            from flexlux.single_instance import *
            app = QCoreApplication([])
            inst = SingleInstance({self.key!r}, {self.lock_dir!r})
        """) + textwrap.dedent(body)

    def test_second_launch_shows_running_copy(self):
        first = SingleInstance(self.key, self.lock_dir)
        self.assertTrue(first.acquire())
        received = []
        first.message_received.connect(received.append)
        out, err = _wait_with_events(_child(self._child_code("""
            print(inst.acquire(), inst.send(SHOW))
        """)))
        self.assertEqual(out, f"False {ACKNOWLEDGED}", err)
        self.assertEqual(received, [SHOW])

    def test_lock_of_crashed_copy_is_taken_over(self):
        out, err = _wait_with_events(_child(self._child_code("""
            import os
            print(inst.acquire(), flush=True)
            os._exit(0)
        """)))
        self.assertEqual(out, "True", err)
        self.assertTrue(SingleInstance(self.key, self.lock_dir).acquire())

    def test_unresponsive_copy_is_reported(self):
        # Holds the lock without ever listening, like a hung copy.
        holder = _child(f"""
            import time
            from PyQt5.QtCore import QCoreApplication, QLockFile
            app = QCoreApplication([])
            lock = QLockFile({os.path.join(self.lock_dir, self.key + '.lock')!r})
            lock.setStaleLockTime(0)
            print(lock.tryLock(0), flush=True)
            time.sleep(30)
        """)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "True")
            second = SingleInstance(self.key, self.lock_dir)
            self.assertFalse(second.acquire())
            self.assertEqual(second.send(SHOW, timeout_ms=800), UNREACHABLE)
        finally:
            holder.kill()
            holder.communicate()

    def test_lock_released_after_clean_exit(self):
        first = SingleInstance(self.key, self.lock_dir)
        self.assertTrue(first.acquire())
        first._lock.unlock()
        lock = QLockFile(os.path.join(self.lock_dir, self.key + ".lock"))
        self.assertTrue(lock.tryLock(0))
        lock.unlock()


class AutostartTest(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.path.expanduser("~"), _HOME)
        self.apps = tempfile.mkdtemp(dir=_HOME)
        self.exe = self._fake_app("flexlux.app")
        patches = [
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "executable", self.exe),
            mock.patch("flexlux.autostart.platform.system", return_value="Darwin"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(autostart._write_plist, None)
        self.addCleanup(autostart._write_desktop, None)

    def _fake_app(self, name):
        path = os.path.join(self.apps, name, "Contents", "MacOS", "flexlux")
        os.makedirs(os.path.dirname(path))
        open(path, "w").close()
        return path

    def test_enable_writes_login_arg_under_isolated_home(self):
        autostart.set_enabled(True)
        plist = os.path.join(_HOME, "Library", "LaunchAgents", "com.flexlux.app.plist")
        self.assertTrue(os.path.exists(plist))
        self.assertEqual(autostart._read_plist(), [self.exe, autostart.LOGIN_ARG])
        self.assertTrue(autostart.is_enabled())
        autostart.set_enabled(False)
        self.assertFalse(os.path.exists(plist))
        self.assertFalse(autostart.is_enabled())

    def test_translocated_copy_refuses_with_instructions(self):
        translocated = "/private/var/folders/xy/T/AppTranslocation/ABCD/d/flexlux.app/Contents/MacOS/flexlux"
        with mock.patch.object(sys, "executable", translocated):
            with self.assertRaises(autostart.AutostartError) as ctx:
                autostart.set_enabled(True)
            self.assertIn("Applications", str(ctx.exception))
            self.assertIsNone(autostart._read_plist())

    def test_missing_target_shows_as_off_and_is_repaired(self):
        moved_from = os.path.join(self.apps, "Downloads", "flexlux.app", "Contents", "MacOS", "flexlux")
        autostart._write_plist([moved_from, autostart.LOGIN_ARG])
        self.assertFalse(autostart.is_enabled())
        self.assertTrue(autostart.repair())
        self.assertEqual(autostart._read_plist(), [self.exe, autostart.LOGIN_ARG])
        self.assertTrue(autostart.is_enabled())

    def test_translocated_copy_does_not_repair(self):
        autostart._write_plist(["/gone/flexlux", autostart.LOGIN_ARG])
        translocated = "/private/var/folders/xy/T/AppTranslocation/ABCD/d/flexlux.app/Contents/MacOS/flexlux"
        with mock.patch.object(sys, "executable", translocated):
            self.assertFalse(autostart.repair())
        self.assertEqual(autostart._read_plist(), ["/gone/flexlux", autostart.LOGIN_ARG])

    def test_entry_for_another_existing_copy_is_left_alone(self):
        other = self._fake_app("other.app")
        autostart._write_plist([other, autostart.LOGIN_ARG])
        self.assertFalse(autostart.repair())
        self.assertEqual(autostart._read_plist(), [other, autostart.LOGIN_ARG])

    def test_old_entry_without_login_arg_is_updated(self):
        autostart._write_plist([self.exe])
        self.assertTrue(autostart.repair())
        self.assertEqual(autostart._read_plist(), [self.exe, autostart.LOGIN_ARG])

    def test_source_checkout_never_repairs(self):
        autostart._write_plist(["/gone/python", "/gone/__main__.py", autostart.LOGIN_ARG])
        with mock.patch.object(sys, "frozen", False):
            self.assertFalse(autostart.repair())

    def test_linux_entry_round_trips_awkward_paths(self):
        awkward = os.path.join(self.apps, 'a "b" $c `d` 100% e\\f', "flexlux")
        with mock.patch("flexlux.autostart.platform.system", return_value="Linux"), \
                mock.patch.object(sys, "executable", awkward):
            autostart.set_enabled(True)
            self.assertEqual(autostart._read_desktop(), [awkward, autostart.LOGIN_ARG])

    def test_windows_command_parses(self):
        args = [r"C:\Program Files\FlexLux\flexlux.exe", autostart.LOGIN_ARG]
        self.assertEqual(autostart.parse_windows_command(autostart._windows_command(args)), args)
        self.assertEqual(autostart.parse_windows_command(r'"C:\Apps\flexlux.exe"'), [r"C:\Apps\flexlux.exe"])


class BundleVersionTest(unittest.TestCase):
    def test_spec_reads_package_version_without_importing(self):
        spec_path = os.path.join(ROOT, "flexlux.spec")
        with open(spec_path, encoding="utf-8") as f:
            spec_source = f.read()
        tree = ast.parse(spec_source, spec_path)
        func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "read_version")
        namespace = {}
        exec(compile(ast.Module(body=[func], type_ignores=[]), spec_path, "exec"), namespace)

        init_path = os.path.join(ROOT, "flexlux", "__init__.py")
        with open(init_path, encoding="utf-8") as f:
            expected = re.search(r'^VERSION = "([^"]+)"', f.read(), re.M).group(1)
        self.assertEqual(namespace["read_version"](init_path), expected)
        self.assertIn("version=VERSION", spec_source)


if __name__ == "__main__":
    unittest.main()
