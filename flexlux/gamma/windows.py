import ctypes
import logging

try:
    import winreg
except ImportError:  # Non-Windows hosts running isolated unit tests.
    winreg = None

from flexlux.gamma import GammaController

log = logging.getLogger("FlexLux")

_DISPLAY_DEVICE_ATTACHED_TO_DESKTOP = 0x1
_DISPLAY_DEVICE_MIRRORING_DRIVER = 0x8
_RAMP_SIZE = 256
_ICM_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ICM"
_FULL_GAMMA_RANGE = 256

_QDC_ONLY_ACTIVE_PATHS = 0x00000002
_DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME = 1
_DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO = 9
_ADVANCED_COLOR_ENABLED = 0x2


class _DisplayDevice(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("DeviceName", ctypes.c_wchar * 32),
        ("DeviceString", ctypes.c_wchar * 128),
        ("StateFlags", ctypes.c_uint32),
        ("DeviceID", ctypes.c_wchar * 128),
        ("DeviceKey", ctypes.c_wchar * 128),
    ]


class _Luid(ctypes.Structure):
    _fields_ = [
        ("LowPart", ctypes.c_uint32),
        ("HighPart", ctypes.c_int32),
    ]


class _DisplayConfigRational(ctypes.Structure):
    _fields_ = [
        ("Numerator", ctypes.c_uint32),
        ("Denominator", ctypes.c_uint32),
    ]


class _DisplayConfigPathSourceInfo(ctypes.Structure):
    _fields_ = [
        ("adapterId", _Luid),
        ("id", ctypes.c_uint32),
        ("modeInfoIdx", ctypes.c_uint32),
        ("statusFlags", ctypes.c_uint32),
    ]


class _DisplayConfigPathTargetInfo(ctypes.Structure):
    _fields_ = [
        ("adapterId", _Luid),
        ("id", ctypes.c_uint32),
        ("modeInfoIdx", ctypes.c_uint32),
        ("outputTechnology", ctypes.c_uint32),
        ("rotation", ctypes.c_uint32),
        ("scaling", ctypes.c_uint32),
        ("refreshRate", _DisplayConfigRational),
        ("scanLineOrdering", ctypes.c_uint32),
        ("targetAvailable", ctypes.c_int32),
        ("statusFlags", ctypes.c_uint32),
    ]


class _DisplayConfigPathInfo(ctypes.Structure):
    _fields_ = [
        ("sourceInfo", _DisplayConfigPathSourceInfo),
        ("targetInfo", _DisplayConfigPathTargetInfo),
        ("flags", ctypes.c_uint32),
    ]


class _DisplayConfigModeInfo(ctypes.Structure):
    _fields_ = [
        ("infoType", ctypes.c_uint32),
        ("id", ctypes.c_uint32),
        ("adapterId", _Luid),
        ("_payload", ctypes.c_ubyte * 48),
    ]


class _DisplayConfigDeviceInfoHeader(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int32),
        ("size", ctypes.c_uint32),
        ("adapterId", _Luid),
        ("id", ctypes.c_uint32),
    ]


class _DisplayConfigSourceDeviceName(ctypes.Structure):
    _fields_ = [
        ("header", _DisplayConfigDeviceInfoHeader),
        ("viewGdiDeviceName", ctypes.c_wchar * 32),
    ]


class _DisplayConfigGetAdvancedColorInfo(ctypes.Structure):
    _fields_ = [
        ("header", _DisplayConfigDeviceInfoHeader),
        ("value", ctypes.c_uint32),
        ("colorEncoding", ctypes.c_int32),
        ("bitsPerColorChannel", ctypes.c_uint32),
    ]


_Ramp = (ctypes.c_uint16 * _RAMP_SIZE) * 3


class WindowsGammaController(GammaController):
    """GDI device gamma ramps, keyed by display device name (\\\\.\\DISPLAY1).

    Windows keeps a ramp after the process exits, so restore() must run on
    quit. By default it also rejects ramps far from neutral; the
    GdiIcmGammaRange registry value lifts that limit after the next sign-in.
    """

    def __init__(self, user32=None, gdi32=None, shell32=None):
        if user32 is None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.EnumDisplayDevicesW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(_DisplayDevice), ctypes.c_uint32]
            user32.EnumDisplayDevicesW.restype = ctypes.c_int32
            if (hasattr(user32, "GetDisplayConfigBufferSizes")
                    and hasattr(user32, "QueryDisplayConfig")
                    and hasattr(user32, "DisplayConfigGetDeviceInfo")):
                user32.GetDisplayConfigBufferSizes.argtypes = [
                    ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
                user32.GetDisplayConfigBufferSizes.restype = ctypes.c_int32
                user32.QueryDisplayConfig.argtypes = [
                    ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p, ctypes.c_void_p]
                user32.QueryDisplayConfig.restype = ctypes.c_int32
                user32.DisplayConfigGetDeviceInfo.argtypes = [ctypes.c_void_p]
                user32.DisplayConfigGetDeviceInfo.restype = ctypes.c_int32
        if gdi32 is None:
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            gdi32.CreateDCW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p]
            gdi32.CreateDCW.restype = ctypes.c_void_p
            gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
            gdi32.DeleteDC.restype = ctypes.c_int32
            gdi32.GetDeviceGammaRamp.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            gdi32.GetDeviceGammaRamp.restype = ctypes.c_int32
            gdi32.SetDeviceGammaRamp.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            gdi32.SetDeviceGammaRamp.restype = ctypes.c_int32
        if shell32 is None:
            shell32 = ctypes.WinDLL("shell32")
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
            shell32.ShellExecuteW.restype = ctypes.c_void_p
        self._user32 = user32
        self._gdi32 = gdi32
        self._shell32 = shell32
        super().__init__()

    def _list_outputs(self):
        names = []
        index = 0
        while True:
            device = _DisplayDevice()
            device.cb = ctypes.sizeof(_DisplayDevice)
            if not self._user32.EnumDisplayDevicesW(None, index, ctypes.byref(device), 0):
                return names
            flags = device.StateFlags
            if (flags & _DISPLAY_DEVICE_ATTACHED_TO_DESKTOP
                    and not (flags & _DISPLAY_DEVICE_MIRRORING_DRIVER)):
                names.append(device.DeviceName)
            index += 1

    def _with_dc(self, key, action):
        # Pass "DISPLAY" as lpszDriver and the monitor name (e.g. \\.\DISPLAY1)
        # as lpszDevice per CreateDCW documentation for per-display HDCs.
        hdc = self._gdi32.CreateDCW("DISPLAY", key, None, None)
        if not hdc:
            err = ctypes.get_last_error() if hasattr(ctypes, "get_last_error") else 0
            log.warning("CreateDCW failed for %s (error %s)", key, err)
            return False
        try:
            return action(hdc)
        finally:
            self._gdi32.DeleteDC(hdc)

    def _read(self, key):
        ramp = _Ramp()
        if not self._with_dc(key, lambda hdc: self._gdi32.GetDeviceGammaRamp(hdc, ctypes.byref(ramp))):
            return None
        return tuple([v / 65535 for v in channel] for channel in ramp)

    def _write(self, key, ramps):
        if len(ramps) != 3 or not all(len(c) == _RAMP_SIZE for c in ramps):
            return False
        ramp = _Ramp()
        for channel, values in zip(ramp, ramps):
            for i, v in enumerate(values):
                channel[i] = int(round(max(0.0, min(1.0, float(v))) * 65535))
        # A rejected ramp is expected under the default range limit; the
        # caller verifies readback, searches for the strongest accepted one,
        # and logs the result.
        return bool(self._with_dc(key, lambda hdc: self._gdi32.SetDeviceGammaRamp(hdc, ctypes.byref(ramp))))

    def _is_hdr(self, key):
        """Return True when Windows Advanced Color / HDR is enabled for key."""
        if not (hasattr(self._user32, "GetDisplayConfigBufferSizes")
                and hasattr(self._user32, "QueryDisplayConfig")
                and hasattr(self._user32, "DisplayConfigGetDeviceInfo")):
            return False
        num_paths = ctypes.c_uint32()
        num_modes = ctypes.c_uint32()
        if self._user32.GetDisplayConfigBufferSizes(
                _QDC_ONLY_ACTIVE_PATHS, ctypes.byref(num_paths), ctypes.byref(num_modes)) != 0:
            return False
        if num_paths.value == 0:
            return False
        paths = (_DisplayConfigPathInfo * num_paths.value)()
        modes = (_DisplayConfigModeInfo * max(1, num_modes.value))()
        if self._user32.QueryDisplayConfig(
                _QDC_ONLY_ACTIVE_PATHS, ctypes.byref(num_paths), paths,
                ctypes.byref(num_modes), modes, None) != 0:
            return False
        for i in range(num_paths.value):
            path = paths[i]
            src_name = _DisplayConfigSourceDeviceName()
            src_name.header.type = _DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME
            src_name.header.size = ctypes.sizeof(_DisplayConfigSourceDeviceName)
            src_name.header.adapterId = path.sourceInfo.adapterId
            src_name.header.id = path.sourceInfo.id
            if self._user32.DisplayConfigGetDeviceInfo(ctypes.byref(src_name)) != 0:
                continue
            if src_name.viewGdiDeviceName != key:
                continue
            color_info = _DisplayConfigGetAdvancedColorInfo()
            color_info.header.type = _DISPLAYCONFIG_DEVICE_INFO_GET_ADVANCED_COLOR_INFO
            color_info.header.size = ctypes.sizeof(_DisplayConfigGetAdvancedColorInfo)
            color_info.header.adapterId = path.targetInfo.adapterId
            color_info.header.id = path.targetInfo.id
            if self._user32.DisplayConfigGetDeviceInfo(ctypes.byref(color_info)) != 0:
                continue
            if color_info.value & _ADVANCED_COLOR_ENABLED:
                return True
        return False

    def can_unlock_full_range(self):
        if winreg is None:
            return False
        if self._base and self._hdr_blocked and set(self._base).issubset(self._hdr_blocked):
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _ICM_KEY) as key:
                value, _ = winreg.QueryValueEx(key, "GdiIcmGammaRange")
        except FileNotFoundError:
            return True
        return value != _FULL_GAMMA_RANGE

    def unlock_full_range(self):
        """Ask for administrator approval to set GdiIcmGammaRange.

        Returns True if the elevated registry command was launched. Windows
        applies the new limit after the user signs out and back in.
        """
        args = (f'add "HKLM\\{_ICM_KEY}" /v GdiIcmGammaRange /t REG_DWORD '
                f'/d {_FULL_GAMMA_RANGE} /f')
        result = self._shell32.ShellExecuteW(None, "runas", "reg.exe", args, None, 0)
        launched = result is not None and result > 32
        if not launched:
            log.warning("Could not launch elevated GdiIcmGammaRange update (code %s)", result)
        return launched
