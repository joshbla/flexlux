"""Native display topology for the Windows/Linux (sbc) backend.

Ties each monitor the backend lists to the desktop output it shows, so its
hardware brightness, overlay and warmth all reach the same physical screen.
Nothing here guesses by list position: a monitor that cannot be identified
unambiguously is reported as unknown.

Enumeration runs on any thread; qt_geometry() reads Qt and must run on the
GUI thread.
"""

import ctypes
import ctypes.util
import ctypes.wintypes
import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("FlexLux")

_DISPLAY_DEVICE_ACTIVE = 0x1
_VCP_BRIGHTNESS = 0x10
_EDID_BLOCK_HEX = 256  # one 128-byte EDID block as hex


@dataclass(frozen=True)
class NativeOutput:
    """Desktop output a monitor shows.

    output: Windows GDI device name (\\\\.\\DISPLAY1) or X11 RandR output name,
    as Qt reports in QScreen.name().
    rect: (x, y, w, h) in native pixels; Qt keeps the top-left unscaled.
    warmth_key: the gamma controller's key for this output alone.
    """
    output: str
    rect: tuple
    warmth_key: object


def same_edid(a, b) -> bool:
    """True when two EDID hex strings share their base block."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    if len(a) < _EDID_BLOCK_HEX or len(b) < _EDID_BLOCK_HEX:
        return False
    return a[:_EDID_BLOCK_HEX].lower() == b[:_EDID_BLOCK_HEX].lower()


def match_by_edid(monitor_edids, outputs):
    """Pair monitors with outputs whose EDID matches, one to one only.

    monitor_edids: list of EDID hex strings (or None) in monitor order.
    outputs: list of (NativeOutput, edid hex or None).
    Returns a list parallel to monitor_edids of NativeOutput or None. A
    monitor whose EDID matches several outputs, or shares its EDID with
    another monitor, stays None.
    """
    result = []
    for i, edid in enumerate(monitor_edids):
        candidates = [out for out, out_edid in outputs if same_edid(edid, out_edid)]
        rivals = [j for j, other in enumerate(monitor_edids) if j != i and same_edid(edid, other)]
        result.append(candidates[0] if len(candidates) == 1 and not rivals else None)
    return result


def qt_geometry(native: NativeOutput, screens) -> Optional[tuple]:
    """Logical (x, y, w, h) of the Qt screen showing this output, or None.

    The screen is the one whose name is the output's, or else the only one
    whose top-left is the output's native top-left (Qt 5 keeps screen
    origins unscaled under high-DPI scaling).
    """
    named = [s for s in screens if s.name() == native.output]
    if len(named) == 1:
        return named[0].geometry().getRect()
    if named:
        return None
    placed = [s for s in screens
              if (s.geometry().x(), s.geometry().y()) == tuple(native.rect[:2])]
    if len(placed) == 1:
        return placed[0].geometry().getRect()
    return None


def gui_screens():
    """Qt screens when called on the GUI thread, else None."""
    from PyQt5.QtCore import QThread
    from PyQt5.QtGui import QGuiApplication
    app = QGuiApplication.instance()
    if app is None or QThread.currentThread() is not app.thread():
        return None
    return app.screens()


# ---------------------------------------------------------------- Windows ---

def screen_device(output):
    """The monitor device shown on a desktop output, or None.

    When exactly one monitor under the output is active it is the screen's
    monitor; otherwise (mirroring, or nothing reported active) the first is
    kept, as screen_brightness_control itself does. A closed laptop panel can
    share an output with the external monitor actually in use and be listed
    first.
    """
    import pywintypes
    import win32api

    children = []
    # The same five indexes sbc tries, skipping any that fail as it does.
    for index in range(5):
        try:
            # EDD_GET_DEVICE_INTERFACE_NAME (1) fills DeviceID, as in sbc.
            children.append(win32api.EnumDisplayDevices(output, index, 1))
        except pywintypes.error:
            continue
    if not children:
        return None
    active = [d for d in children if d.StateFlags & _DISPLAY_DEVICE_ACTIVE]
    return active[0] if len(active) == 1 else children[0]


def device_parts(device_id):
    """(hardware id, instance) from a monitor DeviceID such as
    \\\\?\\DISPLAY#GSM5B7F#5&2f3f9a8&0&UID4352#{guid}, or None."""
    parts = device_id.split('#')
    if len(parts) < 3 or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


@dataclass(frozen=True)
class WindowsMonitor:
    native: NativeOutput
    device_id: str
    # Physical monitors Windows reports for the output; DDC/CI can address
    # this monitor only when it is the single one.
    physical_count: int


def _physical_count(hmonitor):
    count = ctypes.wintypes.DWORD()
    if not ctypes.windll.dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(
            ctypes.wintypes.HMONITOR(hmonitor), ctypes.byref(count)):
        return 0
    return count.value


def windows_monitors():
    """One WindowsMonitor per desktop output, in Windows' monitor order."""
    import win32api

    monitors = []
    for pyhandle, _, _ in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(pyhandle.handle)
        output = info['Device']
        device = screen_device(output)
        if device is None or device_parts(device.DeviceID) is None:
            log.info("No monitor device found for %s", output)
            continue
        left, top, right, bottom = info['Monitor']
        native = NativeOutput(output, (left, top, right - left, bottom - top), output)
        monitors.append(WindowsMonitor(native, device.DeviceID, _physical_count(pyhandle.handle)))
    return monitors


def windows_signature():
    """Outputs and the monitor device on each; changes when a monitor is
    swapped on the same output even if Qt sees no geometry change."""
    import win32api

    signature = []
    for pyhandle, _, _ in win32api.EnumDisplayMonitors():
        output = win32api.GetMonitorInfo(pyhandle.handle)['Device']
        device = screen_device(output)
        signature.append((output, None if device is None else device.DeviceID))
    return tuple(signature)


def windows_registry_edid(device_id):
    """EDID hex from the monitor's registry entry, or None."""
    import winreg

    parts = device_parts(device_id)
    if parts is None:
        return None
    path = rf"SYSTEM\CurrentControlSet\Enum\DISPLAY\{parts[0]}\{parts[1]}\Device Parameters"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            value, _ = winreg.QueryValueEx(key, "EDID")
    except OSError as e:
        log.info("No EDID in the registry for %s: %s", device_id, e)
        return None
    if not isinstance(value, bytes):
        return None
    return value.hex()


def windows_monitor_name(edid_hex, device_id):
    """The name screen_brightness_control gives this monitor, so names (and
    settings saved under them) stay the same as before this module."""
    from screen_brightness_control.exceptions import EDIDParseError
    from screen_brightness_control.helpers import EDID, _monitor_brand_lookup

    if edid_hex is not None:
        try:
            _, manufacturer, model, name, _ = EDID.parse(edid_hex)
        except EDIDParseError:
            name = None
        if name is not None:
            return f'{manufacturer} {model}'
    hardware_id = device_parts(device_id)[0]
    model = hardware_id[3:] if hardware_id[3:] else 'Generic Monitor'
    brand = _monitor_brand_lookup(hardware_id[:3])
    manufacturer = brand[1] if brand is not None else None
    return f'{manufacturer} {model}'


def _wmi_instance(instance_name):
    # The same reduction sbc applies to WMI instance names.
    return instance_name.replace('_0', '', 1).split('\\')[2]


def windows_wmi_instances():
    """Instances of displays with WMI (laptop panel) brightness, in WMI
    order; that order is the index sbc's WMI method takes."""
    from screen_brightness_control.windows import _wmi_init

    with _wmi_init() as wmi:
        return [_wmi_instance(m.InstanceName) for m in wmi.WmiMonitorBrightness()]


@contextmanager
def physical_monitor(device_id):
    """Yield the DDC/CI handle of the monitor with this DeviceID, found
    afresh so a monitor that moved or left is never mistaken for another.
    Raises LookupError when it is not the single monitor on one output."""
    import win32api

    class _PhysicalMonitor(ctypes.Structure):
        _fields_ = [('handle', ctypes.wintypes.HANDLE), ('description', ctypes.wintypes.WCHAR * 128)]

    hmonitors = []
    for pyhandle, _, _ in win32api.EnumDisplayMonitors():
        device = screen_device(win32api.GetMonitorInfo(pyhandle.handle)['Device'])
        if device is not None and device.DeviceID == device_id:
            hmonitors.append(pyhandle.handle)
    if len(hmonitors) != 1:
        raise LookupError(f"monitor is on {len(hmonitors)} outputs")
    count = _physical_count(hmonitors[0])
    if count != 1:
        raise LookupError(f"output has {count} physical monitors")
    array = (_PhysicalMonitor * 1)()
    if not ctypes.windll.dxva2.GetPhysicalMonitorsFromHMONITOR(
            ctypes.wintypes.HMONITOR(hmonitors[0]), ctypes.wintypes.DWORD(1), array):
        raise LookupError("GetPhysicalMonitorsFromHMONITOR failed")
    handle = ctypes.wintypes.HANDLE(array[0].handle)
    try:
        yield handle
    finally:
        ctypes.windll.dxva2.DestroyPhysicalMonitor(handle)


def _retry(attempt_fn, max_tries):
    for attempt in range(max_tries):
        if attempt_fn():
            return True
        # sbc's own retry pacing.
        time.sleep(0.02 if attempt < 20 else 0.1)
    return False


class WindowsVcpControl:
    """DDC/CI brightness of one monitor, addressed by its DeviceID."""

    def __init__(self, device_id):
        self.device_id = device_id

    def get_brightness(self, max_tries=50):
        value = ctypes.wintypes.DWORD()
        with physical_monitor(self.device_id) as handle:
            if not _retry(lambda: ctypes.windll.dxva2.GetVCPFeatureAndVCPFeatureReply(
                    handle, ctypes.wintypes.BYTE(_VCP_BRIGHTNESS), None, ctypes.byref(value), None), max_tries):
                raise OSError(f"no VCP reply after {max_tries} tries")
        return value.value

    def set_brightness(self, value, max_tries=50):
        with physical_monitor(self.device_id) as handle:
            if not _retry(lambda: ctypes.windll.dxva2.SetVCPFeature(
                    handle, ctypes.wintypes.BYTE(_VCP_BRIGHTNESS), ctypes.wintypes.DWORD(value)), max_tries):
                raise OSError(f"VCP write not accepted after {max_tries} tries")


class WindowsWmiControl:
    """WMI (laptop panel) brightness, addressed by its device instance."""

    def __init__(self, instance):
        self.instance = instance

    def _index(self):
        instances = windows_wmi_instances()
        if instances.count(self.instance) != 1:
            raise LookupError(f"WMI lists {self.instance} {instances.count(self.instance)} times")
        return instances.index(self.instance)

    def get_brightness(self):
        from screen_brightness_control.windows import WMI
        return WMI.get_brightness(display=self._index())[0]

    def set_brightness(self, value):
        from screen_brightness_control.windows import WMI
        WMI.set_brightness(value, display=self._index())


# ------------------------------------------------------------------ Linux ---

# Key in an sbc info dict naming the device a Linux method addresses; it
# outlives the method's list index, which shifts when monitors come and go.
LINUX_DEVICE_KEYS = {'SysFiles': 'path', 'I2C': 'i2c_bus', 'DDCUtil': 'i2c_bus'}


class SbcKeyedControl:
    """An sbc method's display, found by its device key on every call."""

    def __init__(self, method, key_field, key_value):
        self.method = method
        self.key_field = key_field
        self.key_value = key_value

    def _index(self):
        matches = [info['index'] for info in self.method.get_display_info()
                   if info.get(self.key_field) == self.key_value]
        if len(matches) != 1:
            raise LookupError(f"{self.method.__name__} lists {self.key_value} {len(matches)} times")
        return matches[0]

    def get_brightness(self):
        return self.method.get_brightness(display=self._index())[0]

    def set_brightness(self, value):
        from screen_brightness_control.helpers import percentage
        # As sbc.Display does on Linux: 0 often switches the backlight off.
        self.method.set_brightness(percentage(value, lower_bound=1), display=self._index())


class _XRRScreenResources(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("configTimestamp", ctypes.c_ulong),
        ("ncrtc", ctypes.c_int),
        ("crtcs", ctypes.POINTER(ctypes.c_ulong)),
        ("noutput", ctypes.c_int),
        ("outputs", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _XRROutputInfo(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("crtc", ctypes.c_ulong),
        ("name", ctypes.c_char_p),
        ("nameLen", ctypes.c_int),
        ("mm_width", ctypes.c_ulong),
        ("mm_height", ctypes.c_ulong),
        ("connection", ctypes.c_ushort),
    ]


class _XRRCrtcInfo(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_uint),
        ("height", ctypes.c_uint),
        ("mode", ctypes.c_ulong),
    ]


_RR_CONNECTED = 0


def _load_xrandr():
    x11_path = ctypes.util.find_library("X11")
    xrandr_path = ctypes.util.find_library("Xrandr")
    if x11_path is None or xrandr_path is None:
        raise OSError("libX11/libXrandr not found")
    x11 = ctypes.cdll.LoadLibrary(x11_path)
    xrr = ctypes.cdll.LoadLibrary(xrandr_path)
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x11.XInternAtom.restype = ctypes.c_ulong
    x11.XFree.argtypes = [ctypes.c_void_p]
    xrr.XRRGetScreenResourcesCurrent.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    xrr.XRRGetScreenResourcesCurrent.restype = ctypes.POINTER(_XRRScreenResources)
    xrr.XRRFreeScreenResources.argtypes = [ctypes.POINTER(_XRRScreenResources)]
    xrr.XRRGetOutputInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XRRScreenResources), ctypes.c_ulong]
    xrr.XRRGetOutputInfo.restype = ctypes.POINTER(_XRROutputInfo)
    xrr.XRRFreeOutputInfo.argtypes = [ctypes.POINTER(_XRROutputInfo)]
    xrr.XRRGetCrtcInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XRRScreenResources), ctypes.c_ulong]
    xrr.XRRGetCrtcInfo.restype = ctypes.POINTER(_XRRCrtcInfo)
    xrr.XRRFreeCrtcInfo.argtypes = [ctypes.POINTER(_XRRCrtcInfo)]
    xrr.XRRGetOutputProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
        ctypes.c_int, ctypes.c_int, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte))]
    xrr.XRRGetOutputProperty.restype = ctypes.c_int
    return x11, xrr


def _output_edid(x11, xrr, display, output, edid_atom):
    actual_type = ctypes.c_ulong()
    actual_format = ctypes.c_int()
    nitems = ctypes.c_ulong()
    bytes_after = ctypes.c_ulong()
    data = ctypes.POINTER(ctypes.c_ubyte)()
    # 128 longs (512 bytes) covers the base block and extensions that matter.
    status = xrr.XRRGetOutputProperty(display, output, edid_atom, 0, 128, 0, 0, 0,
                                      ctypes.byref(actual_type), ctypes.byref(actual_format),
                                      ctypes.byref(nitems), ctypes.byref(bytes_after), ctypes.byref(data))
    if status != 0 or not data:
        return None
    try:
        if actual_format.value != 8 or nitems.value < 128:
            return None
        return bytes(data[:nitems.value]).hex()
    finally:
        x11.XFree(data)


def x11_outputs():
    """[(NativeOutput, EDID hex or None)] for each lit X11 RandR output.

    Opens its own short-lived connection, so it is safe off the GUI thread.
    The warmth key is the output's CRTC, as X11GammaController keys it.
    """
    x11, xrr = _load_xrandr()
    display = x11.XOpenDisplay(None)
    if not display:
        raise OSError("cannot open X display")
    outputs = []
    try:
        root = x11.XDefaultRootWindow(display)
        edid_atom = x11.XInternAtom(display, b"EDID", 1)
        resources = xrr.XRRGetScreenResourcesCurrent(display, root)
        if not resources:
            raise OSError("XRRGetScreenResourcesCurrent failed")
        try:
            for i in range(resources.contents.noutput):
                output = resources.contents.outputs[i]
                info = xrr.XRRGetOutputInfo(display, resources, output)
                if not info:
                    continue
                try:
                    name = info.contents.name.decode("utf-8", "replace")
                    crtc = info.contents.crtc
                    connected = info.contents.connection == _RR_CONNECTED
                finally:
                    xrr.XRRFreeOutputInfo(info)
                if not connected or not crtc:
                    continue
                crtc_info = xrr.XRRGetCrtcInfo(display, resources, crtc)
                if not crtc_info:
                    continue
                try:
                    c = crtc_info.contents
                    rect = (c.x, c.y, c.width, c.height)
                    lit = c.mode != 0
                finally:
                    xrr.XRRFreeCrtcInfo(crtc_info)
                if not lit:
                    continue
                edid = _output_edid(x11, xrr, display, output, edid_atom) if edid_atom else None
                outputs.append((NativeOutput(name, rect, crtc), edid))
        finally:
            xrr.XRRFreeScreenResources(resources)
    finally:
        x11.XCloseDisplay(display)
    return outputs
