import ctypes
import os
import subprocess
import shutil
import threading
import logging

log = logging.getLogger("FlexLux")

# Apps launched at login inherit launchd's minimal PATH, which excludes
# Homebrew, so m1ddc is also looked up in Homebrew's install locations.
_HOMEBREW_BIN_DIRS = ('/opt/homebrew/bin', '/usr/local/bin')

# Reads per display when probing. A link that relays DDC/CI writes but
# corrupts replies (seen through an HDMI KVM switch) returns a different
# value on each read, so agreeing reads are required before trusting them.
_PROBE_READS = 3
_PROBE_READ_TIMEOUT_S = 2


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


class _CoalescingDdcWriter:
    """Runs m1ddc 'set luminance' commands on a background thread.

    Slider drags emit many brightness changes per second; each m1ddc call is a
    blocking subprocess. This writer keeps only the LATEST pending value per
    display and applies values sequentially off the UI thread, so dragging
    never spawns more than one in-flight subprocess and never blocks the UI.

    ddc_lock serializes DDC bus access between this writer and synchronous
    reads (get_brightness) so concurrent get/set cannot interleave on the wire.
    """

    def __init__(self, m1ddc_path, ddc_lock):
        self._m1ddc = m1ddc_path
        self._ddc_lock = ddc_lock
        self._pending = {}
        self._cond = threading.Condition()
        self._stop_requested = False
        self._thread = threading.Thread(
            target=self._run, name="flexlux-ddc-writer", daemon=True)
        self._thread.start()

    def submit(self, uuid, value):
        with self._cond:
            self._pending[uuid] = value
            self._cond.notify()

    def stop(self):
        """Flush remaining writes, then stop the thread."""
        with self._cond:
            self._stop_requested = True
            self._cond.notify()
        self._thread.join(timeout=5)

    def _run(self):
        while True:
            with self._cond:
                while not self._pending and not self._stop_requested:
                    self._cond.wait()
                if not self._pending and self._stop_requested:
                    return
                uuid, value = self._pending.popitem()
            try:
                with self._ddc_lock:
                    subprocess.run(
                        [self._m1ddc, 'display', uuid, 'set', 'luminance', str(int(value))],
                        capture_output=True, timeout=2)
            except Exception as e:
                log.warning("m1ddc brightness set failed: %s", e)


class MacBrightnessBackend:
    """macOS brightness control via DisplayServices (built-in) and m1ddc (external)."""

    min_brightness = 1

    def __init__(self):
        self._cg = ctypes.cdll.LoadLibrary(
            '/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
        self._cg.CGGetOnlineDisplayList.argtypes = [
            ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32)]
        self._cg.CGDisplayMirrorsDisplay.argtypes = [ctypes.c_uint32]
        self._cg.CGDisplayMirrorsDisplay.restype = ctypes.c_uint32
        self._cg.CGDisplayIsBuiltin.argtypes = [ctypes.c_uint32]
        self._cg.CGDisplayIsBuiltin.restype = ctypes.c_int
        self._cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        self._cg.CGDisplayBounds.restype = _CGRect
        self._cg.CGDisplayVendorNumber.argtypes = [ctypes.c_uint32]
        self._cg.CGDisplayVendorNumber.restype = ctypes.c_uint32
        self._cg.CGDisplayModelNumber.argtypes = [ctypes.c_uint32]
        self._cg.CGDisplayModelNumber.restype = ctypes.c_uint32
        self._cg.CGDisplaySerialNumber.argtypes = [ctypes.c_uint32]
        self._cg.CGDisplaySerialNumber.restype = ctypes.c_uint32

        # Configure DisplayServices on a local first and publish to self._ds
        # only once every symbol is typed, so a partially-configured library
        # can never be called through untyped function pointers.
        self._ds = None
        try:
            ds = ctypes.cdll.LoadLibrary(
                '/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices')
            ds.DisplayServicesSetBrightness.argtypes = [ctypes.c_uint32, ctypes.c_float]
            ds.DisplayServicesSetBrightness.restype = ctypes.c_int
            ds.DisplayServicesGetBrightness.argtypes = [
                ctypes.c_uint32, ctypes.POINTER(ctypes.c_float)]
            ds.DisplayServicesGetBrightness.restype = ctypes.c_int
            self._ds = ds
        except (OSError, AttributeError) as e:
            log.warning("DisplayServices not available: %s", e)

        search_path = os.pathsep.join((os.environ['PATH'],) + _HOMEBREW_BIN_DIRS)
        self._m1ddc = shutil.which('m1ddc', path=search_path)
        if self._m1ddc is None:
            log.info("m1ddc not found; external displays have no hardware brightness")
        else:
            log.info("Using m1ddc at %s", self._m1ddc)
        self._m1ddc_info = {}
        if self._m1ddc is not None:
            self._parse_m1ddc_display_list()
        self._ddc_lock = threading.Lock()
        self._ddc_writer = None
        if self._m1ddc is not None:
            self._ddc_writer = _CoalescingDdcWriter(self._m1ddc, self._ddc_lock)
        self._displays = []
        self._detect_displays()
        self._dedupe_display_names()

    def _parse_m1ddc_display_list(self):
        """Parse 'm1ddc display list detailed' to get names, UUIDs, and EDID identifiers."""
        try:
            result = subprocess.run(
                [self._m1ddc, 'display', 'list', 'detailed'],
                capture_output=True, timeout=3, text=True)
            if result.returncode != 0:
                return
            current_idx = None
            current = {}
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith('['):
                    if current_idx is not None:
                        self._m1ddc_info[current_idx] = current
                    bracket_end = line.index(']')
                    current_idx = int(line[1:bracket_end])
                    rest = line[bracket_end + 2:]
                    uuid_start = rest.rfind('(')
                    if uuid_start != -1:
                        product_name = rest[:uuid_start].strip()
                        uuid = rest[uuid_start + 1:rest.rfind(')')]
                    else:
                        product_name = rest.strip()
                        uuid = None
                    if product_name == '' or product_name == '(null)':
                        product_name = None
                    current = {'name': product_name, 'uuid': uuid}
                elif line.startswith('- Vendor:') and current_idx is not None:
                    parts = line.split('(')
                    if len(parts) >= 2:
                        current['vendor'] = int(parts[1].rstrip(')'), 16)
                elif line.startswith('- Model:') and current_idx is not None:
                    parts = line.split('(')
                    if len(parts) >= 2:
                        current['model'] = int(parts[1].rstrip(')'), 16)
                elif line.startswith('- Serial:') and current_idx is not None:
                    parts = line.split('(')
                    if len(parts) >= 2:
                        current['serial'] = int(parts[1].rstrip(')'), 16)
            if current_idx is not None:
                self._m1ddc_info[current_idx] = current
        except Exception as e:
            log.debug("Could not parse m1ddc display list: %s", e)

    def _find_m1ddc_match(self, cg_display_id):
        """Match a CG display to an m1ddc display by EDID vendor/model/serial."""
        cg_vendor = self._cg.CGDisplayVendorNumber(cg_display_id)
        cg_model = self._cg.CGDisplayModelNumber(cg_display_id)
        cg_serial = self._cg.CGDisplaySerialNumber(cg_display_id)
        for idx, info in self._m1ddc_info.items():
            if (info.get('vendor') == cg_vendor and
                    info.get('model') == cg_model and
                    info.get('serial') == cg_serial):
                return idx, info
        return None, {}

    def _read_luminance(self, uuid, timeout):
        """Run one m1ddc luminance read. Returns the reported integer, which
        may be out of range on a corrupting link, or None if m1ddc failed."""
        result = subprocess.run(
            [self._m1ddc, 'display', uuid, 'get', 'luminance'],
            capture_output=True, timeout=timeout, text=True)
        if result.returncode != 0:
            return None
        try:
            return int(result.stdout.strip())
        except ValueError:
            return None

    def _probe_ddc(self, display):
        """Probe one display for DDC/CI luminance support (blocking).

        Any successful reply means DDC/CI reaches the monitor, so writes are
        offered. Readings are trusted only when every probe read agrees on an
        in-range value; otherwise polling skips the display rather than move
        its slider to garbage.
        """
        readings = []
        try:
            for _ in range(_PROBE_READS):
                value = self._read_luminance(display['uuid'], _PROBE_READ_TIMEOUT_S)
                if value is not None:
                    readings.append(value)
        except subprocess.TimeoutExpired:
            log.info("DDC/CI probe timed out for %s", display['name'])
        except Exception as e:
            log.info("DDC/CI probe failed for %s: %s", display['name'], e)
        if not readings:
            log.info("DDC/CI unavailable for %s (m1ddc #%d)", display['name'], display['m1ddc_idx'])
            return
        display['readable'] = (len(readings) == _PROBE_READS and len(set(readings)) == 1
                               and 0 <= readings[0] <= 100)
        display['method'] = 'm1ddc'
        if display['readable']:
            log.info("DDC/CI available for %s (m1ddc #%d)", display['name'], display['m1ddc_idx'])
        else:
            log.info("DDC/CI available for %s (m1ddc #%d) but readings are unreliable %s; "
                     "brightness is set but not read back", display['name'], display['m1ddc_idx'], readings)

    def _online_displays(self):
        """Include mirrored outputs and swaps that leave Qt's screens unchanged."""
        max_displays = 16
        display_ids = (ctypes.c_uint32 * max_displays)()
        display_count = ctypes.c_uint32()

        result = self._cg.CGGetOnlineDisplayList(
            max_displays, display_ids, ctypes.byref(display_count))
        if result != 0:
            return None
        return [(d, self._cg.CGDisplayMirrorsDisplay(d), self._cg.CGDisplayVendorNumber(d),
                 self._cg.CGDisplayModelNumber(d), self._cg.CGDisplaySerialNumber(d))
                for d in display_ids[:display_count.value]]

    def monitors_changed(self):
        current = self._online_displays()
        return current is not None and set(current) != self._detected

    def _detect_displays(self):
        outputs = self._online_displays()
        if outputs is None:
            self._detected = set()
            return
        self._detected = set(outputs)

        # Displays in a mirror set show the same framebuffer, so one overlay
        # window darkens all of them. Each display still has its own gamma
        # table, which the app uses to dim them independently.
        mirrored_ids = set()
        for display_id, source, *_ in outputs:
            if source != 0:
                mirrored_ids.add(display_id)
                mirrored_ids.add(source)

        external_idx = 1
        probe_targets = []
        for display_id, source, vendor, model, serial in outputs:
            is_builtin = bool(self._cg.CGDisplayIsBuiltin(display_id))
            is_mirror = source != 0
            if is_builtin:
                name = "Built-in Display"
                method = 'displayservices' if self._ds is not None else None
                uuid = None
                m1ddc_idx = None
            else:
                m1ddc_idx, info = self._find_m1ddc_match(display_id)
                product_name = info.get('name')
                if product_name is None:
                    name = f"External Display {external_idx}"
                else:
                    name = product_name
                uuid = info.get('uuid')
                method = None
                if self._m1ddc is not None and m1ddc_idx is None:
                    log.info("No m1ddc match found for CG display %d", display_id)
                external_idx += 1
            if is_mirror:
                name += " (mirrored)"
            display = {
                'id': display_id,
                'identity': f'cg:{vendor:x}:{model:x}:{serial:x}' if serial else None,
                'name': name,
                'builtin': is_builtin,
                'method': method,
                'uuid': uuid,
                'm1ddc_idx': m1ddc_idx,
                'mirrored': display_id in mirrored_ids,
                'readable': is_builtin,
            }
            self._displays.append(display)
            if not is_builtin and self._m1ddc is not None and uuid is not None:
                probe_targets.append(display)

        # Probe DDC/CI support for all externals concurrently: each probe runs
        # blocking subprocesses, so probing serially would stall app launch
        # by the probe time of every display.
        if probe_targets:
            threads = [threading.Thread(target=self._probe_ddc, args=(d,))
                       for d in probe_targets]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=_PROBE_READS * _PROBE_READ_TIMEOUT_S + 1)

    def _dedupe_display_names(self):
        """Ensure display names are unique so name-based lookups are unambiguous.

        Two identical monitors report the same product name; without this,
        every lookup would resolve to the first one and the second would be
        uncontrollable. The first occurrence keeps the bare name; subsequent
        ones get ' 2', ' 3', etc.
        """
        seen = {}
        for d in self._displays:
            base = d['name']
            if base in seen:
                seen[base] += 1
                d['name'] = f"{base} {seen[base]}"
            else:
                seen[base] = 1

    def _find_display(self, display_name):
        """Return the display dict for a name, or None (never falls back)."""
        for d in self._displays:
            if d['name'] == display_name:
                return d
        return None

    def _resolve_target(self, display):
        """Resolve a display argument to a display dict.

        None means "the default (first) display" by contract. A name that does
        not match any known display is an error: we log and return None rather
        than silently controlling a different monitor.
        """
        if display is None:
            if self._displays:
                return self._displays[0]
            return None
        target = self._find_display(display)
        if target is None:
            log.warning("Unknown display name: %r", display)
        return target

    def list_monitors(self):
        return [d['name'] for d in self._displays]

    def gamma_dimming_key(self, display_name):
        """Gamma controller key for dimming this display via its color table.

        Every macOS display returns its CGDirectDisplayID so FlexLux can dim it
        without keeping a full-screen translucent overlay onscreen.
        """
        d = self._find_display(display_name)
        if d is None:
            return None
        return d['id']

    def allows_black_dimming(self, display_name):
        """True when gamma dimming may reach full black at slider 0.

        Only displays in a mirror set allow full black, since another display
        in the set keeps the desktop and FlexLux panel visible.
        """
        d = self._find_display(display_name)
        if d is None:
            return False
        return bool(d['mirrored'])

    def warmth_output_key(self, display_name):
        """CGDirectDisplayID of the display, the key MacGammaController uses."""
        d = self._find_display(display_name)
        if d is None:
            return None
        return d['id']

    def monitor_identity(self, display_name):
        """EDID vendor, model and serial from CoreGraphics. Unlike the name,
        it does not depend on enumeration order or mirroring. None without a
        serial number (CoreGraphics reports 0), since identical monitors would
        then share it."""
        d = self._find_display(display_name)
        if d is None:
            return None
        return d['identity']

    def has_hardware_control(self, display_name):
        d = self._find_display(display_name)
        if d is None:
            return False
        return d['method'] is not None

    def hardware_probe_failed(self, display_name):
        # Detection already waits for the DDC/CI probe; retrying would not
        # make m1ddc appear.
        return False

    def get_display_bounds(self, display_name):
        """Return (x, y, w, h) in points for the named display, or None."""
        d = self._find_display(display_name)
        if d is None:
            return None
        r = self._cg.CGDisplayBounds(d['id'])
        return (int(r.origin.x), int(r.origin.y),
                int(r.size.width), int(r.size.height))

    def set_brightness(self, value, display=None):
        """Set brightness. value: 0-100. m1ddc writes are async and coalesced."""
        target = self._resolve_target(display)
        if target is None:
            return

        if target['method'] == 'displayservices':
            brightness = max(0.0, min(1.0, value / 100.0))
            kr = self._ds.DisplayServicesSetBrightness(
                target['id'], ctypes.c_float(brightness))
            if kr != 0:
                log.warning("DisplayServicesSetBrightness returned %d", kr)
        elif target['method'] == 'm1ddc':
            if self._ddc_writer is not None:
                self._ddc_writer.submit(target['uuid'], value)

    def get_brightness(self, display=None):
        """Get current brightness (0-100), or None on failure."""
        target = self._resolve_target(display)
        if target is None:
            return None

        if target['method'] == 'displayservices':
            brightness = ctypes.c_float()
            kr = self._ds.DisplayServicesGetBrightness(
                target['id'], ctypes.byref(brightness))
            if kr == 0:
                return int(round(brightness.value * 100))
            return None
        elif target['method'] == 'm1ddc' and target['readable']:
            # Non-blocking lock attempt: if the writer is mid-set, skip this
            # poll rather than stalling the UI thread waiting on the DDC bus.
            if not self._ddc_lock.acquire(blocking=False):
                return None
            try:
                value = self._read_luminance(target['uuid'], 3)
                if value is not None and 0 <= value <= 100:
                    return value
            except Exception as e:
                log.warning("m1ddc brightness get failed: %s", e)
            finally:
                self._ddc_lock.release()
        return None

    def cleanup(self):
        if self._ddc_writer is not None:
            self._ddc_writer.stop()
