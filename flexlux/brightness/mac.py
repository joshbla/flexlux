import ctypes
import os
import subprocess
import shutil
import threading
import time
import logging
from collections import Counter

log = logging.getLogger("FlexLux")

# Apps launched at login inherit launchd's minimal PATH, which excludes
# Homebrew, so m1ddc is also looked up in Homebrew's install locations.
_HOMEBREW_BIN_DIRS = ('/opt/homebrew/bin', '/usr/local/bin')

# Reads per display when probing. A link that relays DDC/CI writes but
# corrupts replies (seen through an HDMI KVM switch) returns a different
# value on each read, so agreeing reads are required before trusting them.
_PROBE_READS = 3
_PROBE_READ_TIMEOUT_S = 2
_LIST_TIMEOUT_S = 3
_READ_TIMEOUT_S = 3
_WRITE_TIMEOUT_S = 2

# Per-display-UUID locks shared across backend instances so a stopping
# backend's in-flight m1ddc call never interleaves on the wire with a
# replacement backend's probe or worker, while different displays still probe
# in parallel.
_ddc_locks_guard = threading.Lock()
_ddc_locks = {}

# The most recent completed m1ddc discovery, keyed by the physical
# CoreGraphics display set. While fresh (not yet served), the rebuild that
# monitors_changed() prompts adopts it without probing again. Once served it
# stays as the last known result: a later backend for the same displays (a
# wake retry or failed-write redetect) starts from it rather than from a
# provisional list, and probes again quietly, reporting monitors_changed()
# only when hardware control actually differs. A permanently blocked DDC/CI
# link therefore never causes a rebuild loop.
_cache_lock = threading.Lock()
_known_detection = None  # None or (physical_key, displays, initial_readings, fresh)


def _store_detection(physical_key, displays, initial_readings, fresh):
    global _known_detection
    copied_displays = [dict(d) for d in displays]
    copied_readings = dict(initial_readings)
    with _cache_lock:
        _known_detection = (physical_key, copied_displays, copied_readings, fresh)


def _take_detection(physical_key):
    """Return (displays, initial_readings, fresh) for this display set, marking
    it served, or None when the last discovery was for a different set."""
    global _known_detection
    with _cache_lock:
        if _known_detection is None or _known_detection[0] != physical_key:
            return None
        key, displays, initial_readings, fresh = _known_detection
        _known_detection = (key, displays, initial_readings, False)
    return [dict(d) for d in displays], dict(initial_readings), fresh


def _evict_cached_detection(physical_key=None):
    """Forget the known discovery (only if it is for physical_key, when given)."""
    global _known_detection
    with _cache_lock:
        if _known_detection is None:
            return
        if physical_key is None or _known_detection[0] == physical_key:
            _known_detection = None


def _hardware_signature(displays):
    """What a rebuild must pick up: which displays have hardware control,
    whether it reads back, and the m1ddc target. Names are left out so a
    flaky m1ddc listing cannot cause a rebuild on its own."""
    return [(d['id'], d['method'], d['readable'], d['uuid']) for d in displays]


def _dedupe_display_names_list(displays):
    """Ensure display names are unique so name-based lookups are unambiguous.

    Two identical monitors report the same product name; without this,
    every lookup would resolve to the first one and the second would be
    uncontrollable. The first occurrence keeps the bare name; subsequent
    ones get ' 2', ' 3', etc.
    """
    seen = {}
    for d in displays:
        base = d['name']
        if base in seen:
            seen[base] += 1
            d['name'] = f"{base} {seen[base]}"
        else:
            seen[base] = 1


def _ddc_lock_for(uuid):
    with _ddc_locks_guard:
        lock = _ddc_locks.get(uuid)
        if lock is None:
            lock = threading.Lock()
            _ddc_locks[uuid] = lock
        return lock


def _read_luminance(m1ddc_path, uuid, timeout):
    """Run one m1ddc luminance read. Returns the reported integer, which
    may be out of range on a corrupting link, or None if m1ddc failed."""
    result = subprocess.run(
        [m1ddc_path, 'display', uuid, 'get', 'luminance'],
        capture_output=True, timeout=timeout, text=True)
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def _parse_edid_int(line):
    """Parse an integer from an m1ddc detailed field such as
    '- Vendor: 7789 (0x1e6d)' or '- Vendor: 0x1e6d'."""
    value = line.split(':', 1)[1].strip()
    open_paren = value.rfind('(')
    close_paren = value.rfind(')')
    if open_paren != -1 and close_paren > open_paren:
        return int(value[open_paren + 1:close_paren].strip(), 16)
    return int(value, 0)


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


class _DdcWorker:
    """Runs m1ddc brightness reads and writes on a background thread.

    Each m1ddc call is a blocking subprocess. Writes keep only the LATEST
    pending value per display UUID and take priority over reads; reads refresh
    a cache that get_brightness() serves without blocking the UI thread.
    """

    def __init__(self, m1ddc_path, initial_readings=None):
        self._m1ddc = m1ddc_path
        self._cond = threading.Condition()
        self._writes = {}
        self._reads = set()
        self._readings = dict(initial_readings) if initial_readings else {}
        self._write_gen = Counter()
        self._stop_requested = False
        self._flush_on_stop = False
        self._thread = threading.Thread(
            target=self._run, name="flexlux-ddc-worker", daemon=True)
        self._thread.start()

    def submit_write(self, uuid, value):
        with self._cond:
            if self._stop_requested:
                return
            self._writes[uuid] = value
            self._write_gen[uuid] += 1
            # Any cached reading predates this write and would make polling
            # think brightness was changed externally.
            self._readings.pop(uuid, None)
            self._cond.notify()

    def latest_reading(self, uuid):
        """Return the most recent cached reading (or None) and queue a fresh read."""
        with self._cond:
            if not self._stop_requested:
                self._reads.add(uuid)
                self._cond.notify()
            return self._readings.get(uuid)

    def stop(self, wait=False):
        """Stop the worker thread.

        With wait=False (default, safe on the UI thread during refresh), drops
        queued reads and unstarted writes and returns immediately. Any single
        in-flight subprocess finishes on the daemon thread while holding its
        per-UUID DDC lock. With wait=True, drops queued reads, flushes queued
        writes, and joins the thread.
        """
        with self._cond:
            self._stop_requested = True
            self._flush_on_stop = wait
            self._reads.clear()
            if not wait:
                self._writes.clear()
            self._cond.notify()
        if wait:
            self._thread.join(timeout=5)

    def _run(self):
        while True:
            with self._cond:
                while not self._writes and not self._reads and not self._stop_requested:
                    self._cond.wait()
                if self._stop_requested and not (self._flush_on_stop and self._writes):
                    return
                if self._writes:
                    uuid, value = self._writes.popitem()
                    is_write = True
                else:
                    uuid = self._reads.pop()
                    gen = self._write_gen[uuid]
                    is_write = False
            if is_write:
                try:
                    with _ddc_lock_for(uuid):
                        subprocess.run(
                            [self._m1ddc, 'display', uuid, 'set', 'luminance', str(int(value))],
                            capture_output=True, timeout=_WRITE_TIMEOUT_S)
                except Exception as e:
                    log.warning("m1ddc brightness set failed: %s", e)
                continue
            try:
                with _ddc_lock_for(uuid):
                    value = _read_luminance(self._m1ddc, uuid, _READ_TIMEOUT_S)
            except Exception as e:
                log.warning("m1ddc brightness get failed: %s", e)
                value = None
            with self._cond:
                # Discard a reading that raced a newer write to the same display.
                if self._write_gen[uuid] == gen and uuid not in self._writes:
                    if value is not None and 0 <= value <= 100:
                        self._readings[uuid] = value
                    else:
                        self._readings.pop(uuid, None)


class MacBrightnessBackend:
    """macOS brightness control via DisplayServices (built-in) and m1ddc (external).

    Construction and list_monitors() return promptly using CoreGraphics displays
    without blocking on m1ddc. When external displays exist and m1ddc is present,
    m1ddc list + DDC/CI probing runs on a background thread:
    - detection_pending() is True while the current display list is
      provisional: from the start of first discovery for this display set
      until its result is consumed, so a result that finishes early is never
      mistaken for the provisional list being final.
    - Once ready, monitors_changed() becomes True. Callers can either call
      apply_completed_detection() in place or construct a fresh backend, which
      adopts the finished result without probing again.
    - A backend for a display set discovered before starts from that result
      (not provisional) and probes again in the background, reporting
      monitors_changed() only if hardware control differs.
    - All runtime reads, writes, and cleanup() are non-blocking on the UI thread.
    """

    min_brightness = 1

    def __init__(self, cancel_event=None):
        self._cancel_event = cancel_event
        self._discovery_cancelled = threading.Event()
        self._state_lock = threading.Lock()
        self._discovery_thread = None
        self._detection_pending = False
        self._detection_ready = False
        self._completed_result = None
        self._physical_key = None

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

        path_parts = []
        env_path = os.environ.get('PATH')
        if env_path:
            path_parts.append(env_path)
        path_parts.extend(_HOMEBREW_BIN_DIRS)
        search_path = os.pathsep.join(path_parts)
        self._m1ddc = shutil.which('m1ddc', path=search_path)
        if self._m1ddc is None:
            log.info("m1ddc not found; external displays have no hardware brightness")
        else:
            log.info("Using m1ddc at %s", self._m1ddc)
        self._ddc_worker = None
        self._displays = []
        self._detected = set()
        self._init_displays()

    def _is_cancelled(self):
        return (self._discovery_cancelled.is_set()
                or (self._cancel_event is not None and self._cancel_event.is_set()))

    def detection_pending(self):
        """True while the display list is provisional: discovery is running,
        or it finished with a result that has not been consumed yet."""
        with self._state_lock:
            return self._detection_pending or self._detection_ready

    def apply_completed_detection(self):
        """Consume completed background discovery in place on the calling thread.

        Returns True if provisional displays were replaced with the completed
        detection (clearing monitors_changed()), or False if nothing was ready
        or the physical display set changed since detection started.
        """
        current = self._online_displays()
        if current is not None and set(current) != self._detected:
            _evict_cached_detection(self._physical_key)
            return False
        with self._state_lock:
            if not self._detection_ready or self._completed_result is None:
                return False
            completed_displays, initial_readings = self._completed_result
            self._completed_result = None
            self._detection_ready = False
        # Consumed here, so a later backend starts from it and probes quietly.
        _take_detection(self._physical_key)
        self._displays = [dict(d) for d in completed_displays]
        self._ensure_ddc_worker(initial_readings)
        return True

    def _ensure_ddc_worker(self, initial_readings):
        if (self._ddc_worker is None and not self._is_cancelled()
                and self._m1ddc is not None
                and any(d['method'] == 'm1ddc' for d in self._displays)):
            self._ddc_worker = _DdcWorker(self._m1ddc, initial_readings=initial_readings)

    def _parse_m1ddc_display_list(self):
        """Parse 'm1ddc display list detailed' to get names, UUIDs, and EDID identifiers."""
        m1ddc_info = {}
        try:
            result = subprocess.run(
                [self._m1ddc, 'display', 'list', 'detailed'],
                capture_output=True, timeout=_LIST_TIMEOUT_S, text=True)
            if result.returncode != 0:
                log.debug("m1ddc display list failed with code %d", result.returncode)
                return m1ddc_info
            current_idx = None
            current = {}
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith('['):
                    if current_idx is not None:
                        m1ddc_info[current_idx] = current
                    bracket_end = line.find(']')
                    if bracket_end == -1:
                        current_idx = None
                        continue
                    try:
                        current_idx = int(line[1:bracket_end])
                    except ValueError:
                        current_idx = None
                        continue
                    rest = line[bracket_end + 1:].strip()
                    uuid_start = rest.rfind('(')
                    uuid_end = rest.rfind(')')
                    if uuid_start != -1 and uuid_end > uuid_start:
                        product_name = rest[:uuid_start].strip()
                        uuid_candidate = rest[uuid_start + 1:uuid_end].strip()
                        uuid = None if (not uuid_candidate or uuid_candidate.lower() == 'null') else uuid_candidate
                    else:
                        product_name = rest.strip()
                        uuid = None
                    if product_name == '' or product_name == '(null)':
                        product_name = None
                    current = {'name': product_name, 'uuid': uuid}
                elif current_idx is not None:
                    for prefix, field in (('- Vendor:', 'vendor'),
                                          ('- Model:', 'model'),
                                          ('- Serial:', 'serial')):
                        if line.startswith(prefix):
                            try:
                                current[field] = _parse_edid_int(line)
                            except ValueError:
                                log.debug("Could not parse m1ddc %s line: %r", field, line)
                            break
            if current_idx is not None:
                m1ddc_info[current_idx] = current
        except Exception as e:
            log.debug("Could not parse m1ddc display list: %s", e)
        return m1ddc_info

    @staticmethod
    def _shared_product_name(matches):
        names = {info.get('name') for _, info in matches}
        if len(names) == 1:
            only_name = next(iter(names))
            if only_name:
                return {'name': only_name}
        return {}

    @staticmethod
    def _build_m1ddc_match_index(external_edids, m1ddc_info):
        """Precompute uniqueness tables for safe CoreGraphics -> m1ddc matching."""
        cg_key_counts = Counter(external_edids)
        cg_vm_counts = Counter((v, m) for v, m, _ in external_edids)

        m1ddc_by_key = {}
        m1ddc_vm_counts = Counter()
        m1ddc_uuid_counts = Counter()
        for idx, info in m1ddc_info.items():
            uuid = info.get('uuid')
            if uuid:
                m1ddc_uuid_counts[uuid] += 1
            vendor = info.get('vendor')
            model = info.get('model')
            serial = info.get('serial')
            if vendor is None or model is None:
                continue
            m1ddc_vm_counts[(vendor, model)] += 1
            if serial is None:
                continue
            m1ddc_by_key.setdefault((vendor, model, serial), []).append((idx, info))
        return cg_key_counts, cg_vm_counts, m1ddc_by_key, m1ddc_vm_counts, m1ddc_uuid_counts

    def _match_m1ddc_display(self, display_id, vendor, model, serial, index):
        """Return (m1ddc_idx, info, ambiguous) for one external CG display.

        Refuses to bind a display whenever identical EDIDs, serial zero shared
        across same-model displays, duplicate m1ddc entries, or duplicate UUIDs
        could target the wrong physical monitor.
        """
        cg_key_counts, cg_vm_counts, m1ddc_by_key, m1ddc_vm_counts, m1ddc_uuid_counts = index
        if vendor == 0 and model == 0:
            log.warning("Skipping DDC/CI for CG display %d: unreadable EDID (vendor=0, model=0)",
                        display_id)
            return None, {}, True

        key = (vendor, model, serial)
        vm_key = (vendor, model)
        matches = m1ddc_by_key.get(key, [])

        cg_ambiguous = cg_key_counts[key] > 1 or (serial == 0 and cg_vm_counts[vm_key] > 1)
        m1ddc_ambiguous = len(matches) > 1 or (serial == 0 and m1ddc_vm_counts[vm_key] > 1)
        if cg_ambiguous or m1ddc_ambiguous:
            log.warning(
                "Skipping DDC/CI for CG display %d (vendor=0x%x, model=0x%x, serial=0x%x): "
                "ambiguous EDID match (cg=%d, m1ddc=%d, model_cg=%d, model_m1ddc=%d)",
                display_id, vendor, model, serial, cg_key_counts[key], len(matches),
                cg_vm_counts[vm_key], m1ddc_vm_counts[vm_key])
            return None, self._shared_product_name(matches), True

        if not matches:
            return None, {}, False

        idx, info = matches[0]
        uuid = info.get('uuid')
        if not uuid or m1ddc_uuid_counts[uuid] > 1:
            log.warning("Skipping DDC/CI for CG display %d: missing or duplicate m1ddc UUID %r",
                        display_id, uuid)
            return None, ({'name': info.get('name')} if info.get('name') else {}), True

        return idx, info, False

    def _read_luminance(self, uuid, timeout):
        return _read_luminance(self._m1ddc, uuid, timeout)

    def _probe_ddc(self, display, result):
        """Probe one display for DDC/CI luminance support (blocking).

        Any successful reply means DDC/CI reaches the monitor, so writes are
        offered. Readings are trusted only when every probe read agrees on an
        in-range value; otherwise polling skips the display rather than move
        its slider to garbage.
        """
        readings = []
        uuid = display['uuid']
        try:
            for _ in range(_PROBE_READS):
                if self._is_cancelled():
                    return
                with _ddc_lock_for(uuid):
                    value = self._read_luminance(uuid, _PROBE_READ_TIMEOUT_S)
                if value is not None:
                    readings.append(value)
        except subprocess.TimeoutExpired:
            log.info("DDC/CI probe timed out for %s", display['name'])
        except Exception as e:
            log.info("DDC/CI probe failed for %s: %s", display['name'], e)
        if self._is_cancelled():
            return
        if not readings:
            log.info("DDC/CI unavailable for %s (m1ddc #%d)", display['name'], display['m1ddc_idx'])
            return
        readable = (len(readings) == _PROBE_READS and len(set(readings)) == 1
                    and 0 <= readings[0] <= 100)
        result['method'] = 'm1ddc'
        result['readable'] = readable
        if readable:
            result['initial_reading'] = readings[0]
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
        with self._state_lock:
            if self._detection_ready:
                return True
        current = self._online_displays()
        return current is not None and set(current) != self._detected

    def _build_displays(self, annotated, mirrored_ids, *, provisional=False, m1ddc_info=None):
        """Build a display list from a CoreGraphics snapshot.

        When provisional=True, external displays are populated immediately from
        CoreGraphics without touching m1ddc. When provisional=False, external
        displays are matched against m1ddc_info and probed concurrently.
        """
        external_edids = [
            (vendor, model, serial)
            for _, _, vendor, model, serial, is_builtin in annotated
            if not is_builtin
        ]
        match_index = None
        if not provisional and self._m1ddc is not None:
            match_index = self._build_m1ddc_match_index(external_edids, m1ddc_info or {})

        displays = []
        probe_targets = []
        external_idx = 1
        for display_id, source, vendor, model, serial, is_builtin in annotated:
            is_mirror = source != 0
            if is_builtin:
                name = "Built-in Display"
                method = 'displayservices' if self._ds is not None else None
                uuid = None
                m1ddc_idx = None
                probe_failed = False
            else:
                if provisional or self._m1ddc is None:
                    m1ddc_idx, info, ambiguous = None, {}, False
                else:
                    m1ddc_idx, info, ambiguous = self._match_m1ddc_display(
                        display_id, vendor, model, serial, match_index)
                product_name = info.get('name')
                if product_name is None:
                    name = f"External Display {external_idx}"
                else:
                    name = product_name
                uuid = info.get('uuid') if m1ddc_idx is not None else None
                method = None
                if not provisional and self._m1ddc is not None and m1ddc_idx is None and not ambiguous:
                    log.info("No m1ddc match found for CG display %d", display_id)
                # External displays that are not ambiguous start as probe_failed
                # once non-provisional detection runs with m1ddc installed, and
                # clear it once probing succeeds, so wake-time retries pick up
                # monitors whose DDC bus wakes late.
                probe_failed = (not provisional and self._m1ddc is not None and not ambiguous)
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
                'probe_failed': probe_failed,
            }
            displays.append(display)
            if not provisional and not is_builtin and self._m1ddc is not None and uuid is not None:
                probe_targets.append(display)

        _dedupe_display_names_list(displays)

        initial_readings = {}
        if probe_targets and not self._is_cancelled():
            probe_jobs = []
            for d in probe_targets:
                result = {}
                t = threading.Thread(target=self._probe_ddc, args=(d, result), daemon=True)
                probe_jobs.append((d, t, result))
                t.start()
            deadline = time.monotonic() + _PROBE_READS * _PROBE_READ_TIMEOUT_S + 1
            for d, t, result in probe_jobs:
                if self._is_cancelled():
                    break
                t.join(timeout=max(0.0, deadline - time.monotonic()))
                if t.is_alive():
                    log.warning("DDC/CI probe did not finish in time for %s", d['name'])
                    continue
                if 'method' in result:
                    d['method'] = result['method']
                    d['readable'] = result['readable']
                    d['probe_failed'] = False
                    if 'initial_reading' in result:
                        initial_readings[d['uuid']] = result['initial_reading']
        return displays, initial_readings

    def _init_displays(self):
        outputs = self._online_displays()
        if outputs is None:
            self._detected = set()
            self._physical_key = frozenset()
            return
        self._detected = set(outputs)
        self._physical_key = frozenset(outputs)

        # Displays in a mirror set show the same framebuffer, so one overlay
        # window darkens all of them. Each display still has its own gamma
        # table, which the app uses to dim them independently.
        mirrored_ids = set()
        for display_id, source, *_ in outputs:
            if source != 0:
                mirrored_ids.add(display_id)
                mirrored_ids.add(source)

        annotated = [
            (display_id, source, vendor, model, serial, bool(self._cg.CGDisplayIsBuiltin(display_id)))
            for display_id, source, vendor, model, serial in outputs
        ]
        has_external = any(not is_builtin for *_, is_builtin in annotated)

        if not has_external or self._m1ddc is None:
            self._displays, _ = self._build_displays(annotated, mirrored_ids, provisional=True)
            return

        known = _take_detection(self._physical_key)
        if known is not None:
            self._displays, initial_readings, fresh = known
            if fresh:
                self._ensure_ddc_worker(initial_readings)
                return
            # Its readings are old; the worker reads afresh on first poll.
            self._ensure_ddc_worker({})
            known_displays = [dict(d) for d in self._displays]
        else:
            # Serve provisional CoreGraphics displays immediately and run m1ddc
            # discovery + DDC/CI probing off the UI thread.
            _evict_cached_detection()
            self._displays, _ = self._build_displays(annotated, mirrored_ids, provisional=True)
            known_displays = None
        if self._is_cancelled():
            return
        with self._state_lock:
            self._detection_pending = known_displays is None
            self._discovery_thread = threading.Thread(
                target=self._discover_in_background,
                args=(annotated, mirrored_ids, known_displays),
                name="flexlux-mac-discovery",
                daemon=True)
            self._discovery_thread.start()

    def _discover_in_background(self, annotated, mirrored_ids, known_displays):
        try:
            if self._is_cancelled():
                return
            m1ddc_info = self._parse_m1ddc_display_list()
            if self._is_cancelled():
                return
            displays, initial_readings = self._build_displays(
                annotated, mirrored_ids, provisional=False, m1ddc_info=m1ddc_info)
            with self._state_lock:
                if self._is_cancelled():
                    return
                changed = (known_displays is None
                           or _hardware_signature(displays) != _hardware_signature(known_displays))
                _store_detection(self._physical_key, displays, initial_readings, fresh=changed)
                if not changed:
                    log.debug("Display discovery unchanged; keeping current monitors")
                    return
                if known_displays is not None:
                    log.info("Hardware brightness availability changed")
                self._completed_result = (displays, initial_readings)
                self._detection_ready = True
        except Exception as e:
            log.warning("Background macOS display discovery failed: %s", e)
            # Release a provisional list even on an unexpected worker error.
            # Keep the last good result if this was already a quiet retry.
            with self._state_lock:
                if known_displays is None and not self._is_cancelled():
                    displays = [dict(d, probe_failed=not d['builtin']) for d in self._displays]
                    _store_detection(self._physical_key, displays, {}, fresh=True)
                    self._completed_result = (displays, {})
                    self._detection_ready = True
        finally:
            with self._state_lock:
                self._detection_pending = False

    def _dedupe_display_names(self):
        _dedupe_display_names_list(self._displays)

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
        """True when m1ddc is installed, the display is an unambiguous external
        monitor, and detection did not get a DDC/CI answer yet (e.g. waking)."""
        d = self._find_display(display_name)
        if d is None:
            return False
        return bool(d['probe_failed'])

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
            if self._ddc_worker is not None:
                self._ddc_worker.submit_write(target['uuid'], value)

    def get_brightness(self, display=None):
        """Get current brightness (0-100), or None if unavailable or pending.

        For m1ddc displays this never blocks the caller: it returns the latest
        background reading (None right after a write or before the first read)
        and queues a fresh background read.
        """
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
            if self._ddc_worker is not None:
                return self._ddc_worker.latest_reading(target['uuid'])
        return None

    def cleanup(self, wait=False):
        with self._state_lock:
            self._discovery_cancelled.set()
            worker = self._ddc_worker
            discovery_thread = self._discovery_thread
        if worker is not None:
            worker.stop(wait=wait)
        if wait and discovery_thread is not None:
            discovery_thread.join(timeout=5)
