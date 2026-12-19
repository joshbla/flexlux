import atexit
import logging
import platform
import threading
from collections import Counter, deque
from dataclasses import dataclass
from typing import Optional

import screen_brightness_control as sbc

from flexlux.brightness import display_map

log = logging.getLogger("FlexLux")

# Read attempts for the startup probe of a Windows DDC/CI monitor. sbc's
# default of 50 takes seconds on a blocked bus; a working monitor answers on
# the first or second try.
_PROBE_VCP_TRIES = 5


def _active_display_devices():
    """Yield one monitor device per desktop screen, preferring the active one.

    Replaces sbc.windows.enum_display_devices, which takes the first monitor
    Windows lists under each screen's display output. A closed laptop panel
    can share an output with the external monitor actually in use and be
    listed first; sbc then matched the closed panel and dropped the external
    monitor entirely. FlexLux itself now addresses Windows monitors through
    display_map; this keeps any remaining sbc enumeration consistent with it.
    """
    import win32api

    for pyhandle, _, _ in win32api.EnumDisplayMonitors():
        device = display_map.screen_device(win32api.GetMonitorInfo(pyhandle.handle)['Device'])
        if device is not None:
            yield device


if platform.system() == "Windows":
    if hasattr(sbc.windows, "enum_display_devices"):
        sbc.windows.enum_display_devices = _active_display_devices
    else:
        log.warning("screen_brightness_control no longer has enum_display_devices; "
                    "a monitor sharing an output with a closed laptop panel may be missed")


_EDID_HEADER = bytes.fromhex("00ffffffffffff00")
_EDID_SERIAL_DESCRIPTOR = 0xFF


def edid_identity(edid_hex):
    """Identity from an EDID hex string: vendor and product (bytes 8-11),
    the numeric serial (bytes 12-15) and the serial number descriptor text.
    None when the EDID is unreadable or both serials are empty."""
    if not isinstance(edid_hex, str):
        return None
    try:
        edid = bytes.fromhex(edid_hex)
    except ValueError:
        return None
    if len(edid) < 128 or edid[:8] != _EDID_HEADER:
        return None
    numeric = int.from_bytes(edid[12:16], "little")
    text = ""
    for offset in range(54, 126, 18):
        block = edid[offset:offset + 18]
        if block[:3] == b"\0\0\0" and block[3] == _EDID_SERIAL_DESCRIPTOR:
            text = block[5:18].split(b"\n")[0].decode("ascii", "replace").strip()
    if numeric == 0 and not text:
        return None
    return f"edid:{edid[8:12].hex()}:{numeric:x}:{text}"


class _BrightnessWorker:
    """Runs every sbc hardware call on one background thread, shared by all
    backends.

    On Windows every VCP call re-enumerates the monitors and retries up to 50
    times, which takes seconds when DDC/CI is blocked (KVM switches, hubs).
    Calling sbc on the UI thread therefore froze the panel during slider drags,
    polls and monitor detection. Writes keep only the LATEST pending value per
    display and go first; detection probes run next, in order; reads refresh a
    cache that get_brightness() serves without blocking. One thread for every
    backend serializes all access to each display's DDC/CI bus, so a replaced
    backend's last writes land before its successor's without anyone waiting.
    Keys are (backend, monitor name).
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._owners = set()    # backends not yet forgotten
        self._writes = {}       # key -> (control, value)
        self._jobs = deque()    # (backend, callable)
        self._reads = {}        # key -> control
        self._readings = {}     # key -> last brightness read after the latest write
        self._write_gen = Counter()
        self._writing = False
        self._thread = threading.Thread(
            target=self._run, name="flexlux-sbc-worker", daemon=True)
        self._thread.start()

    def register(self, owner):
        with self._cond:
            self._owners.add(owner)

    def submit_write(self, key, display, value):
        with self._cond:
            self._writes[key] = (display, value)
            self._write_gen[key] += 1
            # Any cached reading predates this write and would make the
            # poller think the brightness was changed externally.
            self._readings.pop(key, None)
            self._cond.notify()

    def submit_job(self, owner, job):
        with self._cond:
            self._jobs.append((owner, job))
            self._cond.notify()

    def seed_reading(self, key, value):
        """Serve a reading taken during detection until the first read."""
        with self._cond:
            if key not in self._writes:
                self._readings[key] = value

    def latest_reading(self, key, display):
        """Return the most recent reading (or None) and queue a fresh read."""
        with self._cond:
            self._reads[key] = display
            self._cond.notify()
            return self._readings.get(key)

    def forget(self, owner):
        """Drop a backend's pending reads, probes and readings without
        waiting. Its queued writes still go out, ahead of any later ones."""
        with self._cond:
            self._owners.discard(owner)
            self._jobs = deque(j for j in self._jobs if j[0] is not owner)
            for store in (self._reads, self._readings, self._write_gen):
                for key in [k for k in store if k[0] is owner and k not in self._writes]:
                    del store[key]

    def drain(self, timeout):
        """Wait for queued writes to go out, so quitting does not drop them."""
        with self._cond:
            self._cond.wait_for(lambda: not self._writes and not self._writing, timeout)

    def _run(self):
        while True:
            with self._cond:
                while not self._writes and not self._jobs and not self._reads:
                    self._cond.wait()
                job = None
                if self._writes:
                    # Oldest first, so a replaced backend's writes go first.
                    key = next(iter(self._writes))
                    display, value = self._writes.pop(key)
                    self._writing = True
                elif self._jobs:
                    _, job = self._jobs.popleft()
                else:
                    key, display = self._reads.popitem()
                    gen = self._write_gen[key]
                    value = None
            if job is not None:
                try:
                    job()
                except Exception as e:
                    log.warning("sbc background job failed: %s", e)
            elif self._writing:
                try:
                    display.set_brightness(value=value)
                except Exception as e:
                    log.warning("sbc brightness set failed for %s: %s", key[1], e)
                with self._cond:
                    self._writing = False
                    self._cond.notify_all()
            else:
                try:
                    value = display.get_brightness()
                except Exception as e:
                    log.debug("sbc brightness get failed for %s: %s", key[1], e)
                    continue
                with self._cond:
                    # Discard a reading that raced a newer write to the same
                    # display, or arrived after its backend was replaced.
                    if key[0] in self._owners and self._write_gen[key] == gen and key not in self._writes:
                        self._readings[key] = value


_worker_lock = threading.Lock()
_worker = None


def _shared_worker():
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = _BrightnessWorker()
            atexit.register(_worker.drain, 5)
        return _worker


# The latest finished probe, keyed by the monitors it probed. A backend for
# that setup adopts it without probing again: in full while it is fresh (the
# rebuild monitors_changed() prompts once detection finishes, which then gets
# the probe's readings), and afterwards only which monitors answered, probing
# just the silent ones again quietly. A permanently blocked monitor therefore
# never causes a rebuild loop.
_detection_lock = threading.Lock()
_known_detection = None  # None or (setup, responsive names, readings, fresh)


@dataclass
class _Monitor:
    edid: Optional[str]
    # Object with get_brightness()/set_brightness(value) that addresses this
    # physical monitor by a stable device key, or None without a usable one.
    control: object
    # Desktop output it shows, or None when it cannot be identified.
    native: Optional[display_map.NativeOutput]


class SbcBrightnessBackend:
    """Windows/Linux brightness control via screen_brightness_control.

    The BrightnessBackend Protocol promises that list_monitors() returns a list
    of plain str monitor names, and that the same names are passed back into
    set_brightness / get_brightness / has_hardware_control / get_display_bounds.
    Every monitor gets a stable, non-empty name (identical models are told apart
    with " 2", " 3", ...), and every hardware call reaches it through a device
    key (Windows DeviceID or WMI instance, Linux I2C bus or backlight path) that
    is looked up afresh, never through a list position that shifts when a
    monitor is plugged or unplugged. display_map ties each monitor to its
    desktop output for overlays and warmth.

    list_monitors() returns without touching DDC/CI: probing each monitor for
    a reply runs on the shared worker. Until the first probe of a setup
    finishes, detection_pending() is True and no monitor has hardware control;
    then monitors_changed() becomes True, and the backend built in its place
    adopts the result (see _known_detection).
    """

    min_brightness = 0

    def __init__(self):
        # name -> _Monitor. Populated by list_monitors().
        self._monitors: dict = {}
        # Names whose control answered a brightness read when probed.
        # Only these get hardware control; the rest are dimmed by overlay.
        self._responsive: set = set()
        self._names: Optional[list] = None
        self._windows_signature = None
        self._setup = None
        # name -> reading or None, written only by probes on the worker.
        self._probed: dict = {}
        self._state_lock = threading.Lock()
        self._detection_running = False
        self._detection_ready = False
        self._worker = _shared_worker()
        self._worker.register(self)

    def list_monitors(self):
        if self._names is None:
            if platform.system() == "Windows":
                found = self._enumerate_windows()
            else:
                found = self._enumerate_linux()
            self._names, self._monitors = self._name_monitors(found)
            self._start_detection()
        return self._names

    def _start_detection(self):
        global _known_detection
        self._setup = tuple((name, m.edid, m.native, type(m.control).__name__)
                            for name, m in self._monitors.items())
        targets = [n for n in self._names if self._monitors[n].control is not None]
        with _detection_lock:
            known = _known_detection
            if known is not None and known[0] != self._setup:
                known = None
            if known is not None and known[3]:
                _known_detection = (known[0], known[1], known[2], False)
        if known is not None:
            _, responsive, readings, fresh = known
            self._responsive = set(responsive)
            if fresh:
                for name, value in readings.items():
                    self._worker.seed_reading((self, name), value)
                return
            # Monitors that answered before are not probed while in use.
            targets = [n for n in targets if n not in self._responsive]
        if not targets:
            return
        with self._state_lock:
            self._detection_running = known is None
        for name in targets:
            self._worker.submit_job(self, lambda name=name: self._probe_job(name))
        self._worker.submit_job(self, self._finish_detection)

    def _probe_job(self, name):
        self._probed[name] = self._probe(name, self._monitors[name].control)

    def _finish_detection(self):
        global _known_detection
        readings = {n: v for n, v in self._probed.items() if v is not None}
        with self._state_lock:
            first = self._detection_running
            if not first and not readings:
                log.debug("Monitor probe unchanged; keeping current monitors")
                return
            if not first:
                log.info("Hardware brightness availability changed")
            responsive = frozenset(readings) | frozenset(self._responsive)
            with _detection_lock:
                _known_detection = (self._setup, responsive, readings, True)
            self._detection_running = False
            self._detection_ready = True

    def detection_pending(self):
        """True while the monitor list is provisional: the first probe of
        this setup is running, or finished and awaiting a rebuild."""
        with self._state_lock:
            return self._detection_running or self._detection_ready

    @staticmethod
    def _derive_name(info, position) -> str:
        """Build a stable, non-empty display name from an sbc info dict.

        No or-style fallbacks: each candidate is checked explicitly. The first
        usable str identifier wins, in order of human-readability.
        """
        name = info.get('name')
        if isinstance(name, str) and name:
            return name
        serial = info.get('serial')
        if isinstance(serial, str) and serial:
            return serial
        manufacturer = info.get('manufacturer')
        model = info.get('model')
        if isinstance(manufacturer, str) and isinstance(model, str) and manufacturer and model:
            return f"{manufacturer} {model}"
        edid = info.get('edid')
        if isinstance(edid, str) and edid:
            return edid
        return f"Display {position}"

    @staticmethod
    def _name_monitors(found):
        """found: [(base name, _Monitor)] in display order."""
        names: list = []
        monitors: dict = {}
        seen_count: dict = {}
        for base, monitor in found:
            if base in seen_count:
                seen_count[base] += 1
                unique = f"{base} {seen_count[base]}"
            else:
                seen_count[base] = 1
                unique = base
            names.append(unique)
            monitors[unique] = monitor
        return names, monitors

    def _enumerate_windows(self):
        self._windows_signature = display_map.windows_signature()
        try:
            wmi_instances = display_map.windows_wmi_instances()
        except Exception as e:
            log.warning("Could not list laptop panels through WMI: %s", e)
            wmi_instances = []
        found = []
        for m in display_map.windows_monitors():
            edid = display_map.windows_registry_edid(m.device_id)
            name = display_map.windows_monitor_name(edid, m.device_id)
            instance = display_map.device_parts(m.device_id)[1]
            if wmi_instances.count(instance) == 1:
                control = display_map.WindowsWmiControl(instance)
            elif m.physical_count == 1:
                control = display_map.WindowsVcpControl(m.device_id)
            else:
                log.info("No hardware brightness for %s: %s shows %d physical monitors, "
                         "so DDC/CI cannot tell them apart", name, m.native.output, m.physical_count)
                control = None
            found.append((name, _Monitor(edid, control, m.native)))
        return found

    def _enumerate_linux(self):
        found = []
        seen_devices = set()
        for i, info in enumerate(sbc.list_monitors_info(allow_duplicates=True)):
            method = info['method']
            key_field = display_map.LINUX_DEVICE_KEYS.get(method.__name__)
            key_value = None if key_field is None else info.get(key_field)
            if key_value is None:
                log.info("No hardware brightness for %s: %s gives no device to address it by",
                         self._derive_name(info, i + 1), method.__name__)
                control = None
            elif (key_field, key_value) in seen_devices:
                # I2C and DDCUtil both list a DDC/CI monitor on the same bus.
                log.debug("%s already listed through another method", key_value)
                continue
            else:
                seen_devices.add((key_field, key_value))
                control = display_map.SbcKeyedControl(method, key_field, key_value)
            edid = info.get('edid')
            found.append((self._derive_name(info, i + 1),
                          _Monitor(edid if isinstance(edid, str) else None, control, None)))
        try:
            outputs = display_map.x11_outputs()
        except Exception as e:
            log.info("Cannot tell which X11 output each monitor is: %s", e)
            outputs = []
        natives = display_map.match_by_edid([m.edid for _, m in found], outputs)
        for (name, monitor), native in zip(found, natives):
            monitor.native = native
            if native is None:
                log.info("Cannot tell which X11 output %s is", name)
        return found

    @staticmethod
    def _probe(name, control) -> Optional[int]:
        """Read the display's brightness once, so a control that does not
        answer (blocked DDC/CI, a screen that is off) is never offered.
        Returns the reading, or None when there is none."""
        kind = type(control).__name__
        try:
            if isinstance(control, display_map.WindowsVcpControl):
                value = control.get_brightness(max_tries=_PROBE_VCP_TRIES)
            else:
                value = control.get_brightness()
        except Exception as e:
            log.info("Hardware brightness unavailable for %s via %s: %s", name, kind, e)
            return None
        if value is None:
            log.info("Hardware brightness unavailable for %s via %s: no reading", name, kind)
            return None
        log.info("Hardware brightness for %s via %s (now %s)", name, kind, value)
        return value

    def has_hardware_control(self, display_name) -> bool:
        # If list_monitors() has not run yet (or returned nothing) there is no
        # hardware control available for the caller's name; report that honestly
        # rather than triggering enumeration here, where an exception would not be
        # caught by the caller.
        return display_name in self._responsive

    def monitors_changed(self) -> bool:
        """True when Windows now shows a different monitor on an output.
        Qt's screen list misses that when the replacement has the same
        geometry, since Qt 5 on Windows reports no model or serial. Linux
        relies on Qt, which reads each output's EDID there. Also True once
        the first probe of this setup has finished."""
        with self._state_lock:
            if self._detection_ready:
                return True
        if self._windows_signature is None:
            return False
        try:
            return display_map.windows_signature() != self._windows_signature
        except Exception as e:
            log.warning("Could not check the connected monitors: %s", e)
            return False

    def hardware_probe_failed(self, display_name) -> bool:
        monitor = self._monitors.get(display_name)
        if monitor is None or monitor.control is None or self.detection_pending():
            return False
        return display_name not in self._responsive

    def get_display_bounds(self, display_name):
        """Qt logical (x, y, w, h) of the screen this monitor shows, or None
        when that screen cannot be identified. Reads Qt, so None off the GUI
        thread."""
        monitor = self._monitors.get(display_name)
        if monitor is None or monitor.native is None:
            return None
        screens = display_map.gui_screens()
        if screens is None:
            log.warning("get_display_bounds called off the GUI thread")
            return None
        return display_map.qt_geometry(monitor.native, screens)

    def gamma_dimming_key(self, display_name):
        # Artificial dimming is always done with overlays on Windows/Linux.
        return None

    def allows_black_dimming(self, display_name):
        return False

    def warmth_output_key(self, display_name):
        """Gamma key of the monitor's own output: the GDI device name on
        Windows, the CRTC on X11. None when the output is unknown."""
        monitor = self._monitors.get(display_name)
        if monitor is None or monitor.native is None:
            return None
        return monitor.native.warmth_key

    def monitor_identity(self, display_name):
        """Vendor, product and serial number from the monitor's EDID, or None
        when it has no serial number, since identical monitors would then
        share it."""
        monitor = self._monitors.get(display_name)
        if monitor is None:
            return None
        return edid_identity(monitor.edid)

    def set_brightness(self, value, display=None) -> None:
        """Queue a brightness write. Writes are async and coalesced."""
        monitor = self._monitors.get(display) if isinstance(display, str) else None
        if monitor is None or monitor.control is None:
            log.warning("set_brightness: no hardware control for %r", display)
            return
        self._worker.submit_write((self, display), monitor.control, value)

    def get_brightness(self, display=None) -> Optional[int]:
        """Return the latest background reading, or None if none is ready yet."""
        monitor = self._monitors.get(display) if isinstance(display, str) else None
        if monitor is None or monitor.control is None:
            return None
        return self._worker.latest_reading((self, display), monitor.control)

    def cleanup(self) -> None:
        """Stop probing and reading without waiting; queued writes still go
        out before any from a backend that replaces this one."""
        self._worker.forget(self)
