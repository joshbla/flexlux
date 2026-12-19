import ctypes
import logging

from flexlux.gamma import GammaController

log = logging.getLogger("FlexLux")

_MAX_DISPLAYS = 16
_TABLE_CAPACITY = 1024


class MacGammaController(GammaController):
    """CoreGraphics display transfer tables, keyed by CGDirectDisplayID.

    macOS discards a process's tables when it exits, so the displays return to
    their ColorSync settings even if FlexLux crashes.
    """

    # CoreGraphics accepts full [0.0, 1.0] transfer tables; a non-zero CGError
    # is a write failure rather than a Windows-style partial range limit.
    _SEARCH_STEPS = 0
    _PERSISTS_AFTER_EXIT = False

    def __init__(self, cg=None):
        if cg is None:
            cg = ctypes.cdll.LoadLibrary(
                '/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
            table = ctypes.POINTER(ctypes.c_float)
            cg.CGGetOnlineDisplayList.argtypes = [
                ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
            cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
            cg.CGGetDisplayTransferByTable.argtypes = [
                ctypes.c_uint32, ctypes.c_uint32, table, table, table, ctypes.POINTER(ctypes.c_uint32)]
            cg.CGGetDisplayTransferByTable.restype = ctypes.c_int32
            cg.CGSetDisplayTransferByTable.argtypes = [
                ctypes.c_uint32, ctypes.c_uint32, table, table, table]
            cg.CGSetDisplayTransferByTable.restype = ctypes.c_int32
            if hasattr(cg, "CGDisplayRestoreColorSyncSettings"):
                cg.CGDisplayRestoreColorSyncSettings.argtypes = []
                cg.CGDisplayRestoreColorSyncSettings.restype = None
            if (hasattr(cg, "CGDisplayCopyColorSpace")
                    and hasattr(cg, "CGColorSpaceIsHDR")
                    and hasattr(cg, "CGColorSpaceRelease")):
                cg.CGDisplayCopyColorSpace.argtypes = [ctypes.c_uint32]
                cg.CGDisplayCopyColorSpace.restype = ctypes.c_void_p
                cg.CGColorSpaceIsHDR.argtypes = [ctypes.c_void_p]
                cg.CGColorSpaceIsHDR.restype = ctypes.c_bool
                cg.CGColorSpaceRelease.argtypes = [ctypes.c_void_p]
                cg.CGColorSpaceRelease.restype = None
        self._cg = cg
        super().__init__()

    def _list_outputs(self):
        ids = (ctypes.c_uint32 * _MAX_DISPLAYS)()
        count = ctypes.c_uint32()
        err = self._cg.CGGetOnlineDisplayList(_MAX_DISPLAYS, ids, ctypes.byref(count))
        if err != 0:
            log.warning("CGGetOnlineDisplayList failed: %d", err)
            return []
        return [ids[i] for i in range(count.value)]

    def _read(self, key):
        r, g, b = ((ctypes.c_float * _TABLE_CAPACITY)() for _ in range(3))
        count = ctypes.c_uint32()
        err = self._cg.CGGetDisplayTransferByTable(key, _TABLE_CAPACITY, r, g, b, ctypes.byref(count))
        if err != 0 or count.value < 2:
            return None
        n = min(count.value, _TABLE_CAPACITY)
        return list(r[:n]), list(g[:n]), list(b[:n])

    def _write(self, key, ramps):
        if len(ramps) != 3 or len(ramps[0]) < 2 or not all(len(c) == len(ramps[0]) for c in ramps):
            return False
        tables = [(ctypes.c_float * len(channel))(*(max(0.0, min(1.0, float(v))) for v in channel))
                  for channel in ramps]
        err = self._cg.CGSetDisplayTransferByTable(key, len(ramps[0]), *tables)
        if err != 0:
            log.warning("CGSetDisplayTransferByTable(%d) failed: %d", key, err)
            return False
        return True

    def _is_hdr(self, key):
        if not (hasattr(self._cg, "CGDisplayCopyColorSpace")
                and hasattr(self._cg, "CGColorSpaceIsHDR")
                and hasattr(self._cg, "CGColorSpaceRelease")):
            return False
        cs = self._cg.CGDisplayCopyColorSpace(key)
        if not cs:
            return False
        try:
            return bool(self._cg.CGColorSpaceIsHDR(cs))
        finally:
            self._cg.CGColorSpaceRelease(cs)

    def _restore_all_fallback(self):
        if not hasattr(self._cg, "CGDisplayRestoreColorSyncSettings"):
            return False
        log.warning("Falling back to CGDisplayRestoreColorSyncSettings")
        self._cg.CGDisplayRestoreColorSyncSettings()
        return True
