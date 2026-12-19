import platform
import logging

from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtCore import Qt, QRect, QTimer

from flexlux.platform_ui import get_ui_config

log = logging.getLogger("FlexLux")


_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_MACOS_CONFIG_RETRY_DELAYS_MS = (0, 50, 150)


class _WindowsOverlayStacking:
    """Repair actual z-order and click-through styles on Windows overlays,
    even when Windows still reports WS_EX_TOPMOST or drops styles at alpha=255."""

    def __init__(self, user32=None, dwm=None):
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._types = wintypes
        if user32 is None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            self._callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            user32.EnumWindows.argtypes = [self._callback_type, wintypes.LPARAM]
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            if ctypes.sizeof(ctypes.c_void_p) == 8:
                self._get_style = user32.GetWindowLongPtrW
                self._set_style = user32.SetWindowLongPtrW
            else:
                self._get_style = user32.GetWindowLongW
                self._set_style = user32.SetWindowLongW
            self._get_style.argtypes = [wintypes.HWND, ctypes.c_int]
            self._get_style.restype = ctypes.c_ssize_t
            self._set_style.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            self._set_style.restype = ctypes.c_ssize_t
            user32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]
        else:
            self._callback_type = lambda fn: fn
            self._get_style = (user32.GetWindowLongPtrW
                               if hasattr(user32, "GetWindowLongPtrW") else user32.GetWindowLongW)
            self._set_style = (user32.SetWindowLongPtrW
                               if hasattr(user32, "SetWindowLongPtrW") else user32.SetWindowLongW)
        if dwm is None:
            dwm = ctypes.WinDLL("dwmapi")
            dwm.DwmGetWindowAttribute.argtypes = [
                wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ]
        self._user32 = user32
        self._dwm = dwm
        self._failure_logged = False

    def ensure_click_through(self, overlay):
        """Ensure WS_EX_LAYERED | WS_EX_TRANSPARENT are set so even alpha=255
        full-black overlays pass all pointer events through."""
        required = _WS_EX_LAYERED | _WS_EX_TRANSPARENT
        style = self._get_style(overlay, _GWL_EXSTYLE)
        if (style & required) == required:
            return True
        if hasattr(self._ctypes, "set_last_error"):
            self._ctypes.set_last_error(0)
        prev = self._set_style(overlay, _GWL_EXSTYLE, style | required)
        err = self._ctypes.get_last_error() if hasattr(self._ctypes, "get_last_error") else 0
        if prev == 0 and err != 0:
            if not self._failure_logged:
                log.warning("Could not enforce Windows overlay click-through (error %s)", err)
                self._failure_logged = True
            return False
        return True

    def ensure_above_apps(self, overlay):
        self.ensure_click_through(overlay)
        c, w, user32 = self._ctypes, self._types, self._user32
        bounds = w.RECT()
        if not user32.GetWindowRect(overlay, c.byref(bounds)):
            return
        process = w.DWORD()
        if not user32.GetWindowThreadProcessId(overlay, c.byref(process)):
            return
        found_overlay = False
        obstructed = False
        own_ui = []

        def inspect(hwnd, _):
            nonlocal found_overlay, obstructed
            if hwnd == overlay:
                found_overlay = True
                return True
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            pid = w.DWORD()
            user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
            style = self._get_style(hwnd, _GWL_EXSTYLE)
            if pid.value == process.value:
                # Preserve the panel, menus and tooltips above repaired overlays.
                # Click-through windows are our other dimming overlays.
                if not style & _WS_EX_TRANSPARENT:
                    own_ui.append(hwnd)
                return True
            if found_overlay or obstructed:
                return True
            # Tool windows and non-activating system surfaces (task switcher,
            # notifications, menus) legitimately live above ordinary apps.
            if style & (_WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE):
                return True
            name = c.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, name, len(name))
            if name.value in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd", "MultitaskingViewFrame"):
                return True
            cloaked = w.DWORD()
            if self._dwm.DwmGetWindowAttribute(hwnd, 14, c.byref(cloaked), c.sizeof(cloaked)) != 0:
                return True
            if cloaked.value:
                return True
            rect = w.RECT()
            if user32.GetWindowRect(hwnd, c.byref(rect)):
                obstructed = (rect.left < bounds.right and rect.right > bounds.left
                              and rect.top < bounds.bottom and rect.bottom > bounds.top)
            return True

        # Avoid walking a changing GetWindow chain. Enumerate our UI below the
        # overlay too, so repairs preserve it.
        callback = self._callback_type(inspect)
        if not user32.EnumWindows(callback, 0) or not found_overlay:
            return
        if not obstructed and self._get_style(overlay, _GWL_EXSTYLE) & _WS_EX_TOPMOST:
            return
        if not self._raise_without_activation(overlay):
            return
        # Bottom-to-top preserves the relative order of our visible UI windows.
        for hwnd in reversed(own_ui):
            if not self._raise_without_activation(hwnd):
                return
        self._failure_logged = False
        log.debug("Restored Windows dimming overlay stacking (hwnd=%#x)", overlay)

    def _raise_without_activation(self, hwnd):
        # HWND_TOPMOST; SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE.
        # Never alter focus, geometry, alpha, or click-through styles.
        if self._user32.SetWindowPos(hwnd, self._types.HWND(-1), 0, 0, 0, 0, 0x0013):
            return True
        if not self._failure_logged:
            err = self._ctypes.get_last_error() if hasattr(self._ctypes, "get_last_error") else 0
            log.warning("Could not restore Windows overlay stacking (error %s)", err)
            self._failure_logged = True
        return False


def _apply_macos_overlay_config(widget, target_geometry):
    """Set NSWindow properties so the overlay stays click-through, above
    fullscreen content, and invisible in Mission Control. Called after the Qt
    window is fully realised; the Qt-level flags are left untouched.

    Also forces the NSWindow frame to *target_geometry* (a QRect in Qt logical
    coordinates) via Cocoa, bypassing macOS constraints that can shrink
    frameless Qt windows to less than full-screen size.

    Returns True if the NSWindow was configured, False otherwise.
    """
    import ctypes

    try:
        objc = ctypes.cdll.LoadLibrary('/usr/lib/libobjc.A.dylib')
    except OSError:
        log.warning("Could not load libobjc — macOS overlay config skipped")
        return False

    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]

    send = ctypes.cast(
        objc.objc_msgSend,
        ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p))
    send_long = ctypes.cast(
        objc.objc_msgSend,
        ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long))
    send_ulong = ctypes.cast(
        objc.objc_msgSend,
        ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong))
    send_bool = ctypes.cast(
        objc.objc_msgSend,
        ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool))

    view = int(widget.winId())
    ns_window = send(view, objc.sel_registerName(b'window'))
    if not ns_window:
        log.warning("Could not obtain NSWindow from overlay — config skipped")
        return False

    # Enforce click-through and deactivation persistence before elevating the
    # window to screen-saver level, so it can never intercept clicks.
    send_bool(ns_window, objc.sel_registerName(b'setIgnoresMouseEvents:'), True)
    send_bool(ns_window, objc.sel_registerName(b'setHidesOnDeactivate:'), False)

    # Window level: kCGScreenSaverWindowLevel (1000).
    send_long(ns_window, objc.sel_registerName(b'setLevel:'), 1000)

    # Collection behaviour — one flag from each mutually-exclusive group:
    #   canJoinAllSpaces    (1 << 0 = 1)
    #   stationary           (1 << 4 = 16)   — no tile in Mission Control
    #   ignoresCycle         (1 << 6 = 64)   — skip Cmd+` cycling
    #   fullScreenAuxiliary  (1 << 8 = 256)  — allowed on fullscreen Spaces
    send_ulong(ns_window, objc.sel_registerName(b'setCollectionBehavior:'), 1 | 16 | 64 | 256)

    primary = QApplication.primaryScreen()
    if primary is None:
        log.warning("No primary screen available — macOS overlay frame skipped")
        return False

    # Force NSWindow frame to the exact target screen geometry.
    # macOS can silently constrain frameless Qt windows to ~20px less than
    # full-screen size; setting the frame at the Cocoa level bypasses this.
    class CGPoint(ctypes.Structure):
        _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]

    class CGSize(ctypes.Structure):
        _fields_ = [('width', ctypes.c_double), ('height', ctypes.c_double)]

    class CGRect(ctypes.Structure):
        _fields_ = [('origin', CGPoint), ('size', CGSize)]

    primary_h = primary.geometry().height()
    cocoa_x = float(target_geometry.x())
    cocoa_y = float(primary_h - target_geometry.y() - target_geometry.height())
    frame = CGRect(
        CGPoint(cocoa_x, cocoa_y),
        CGSize(float(target_geometry.width()), float(target_geometry.height())))

    send_frame = ctypes.cast(
        objc.objc_msgSend,
        ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, CGRect, ctypes.c_bool))
    send_frame(ns_window, objc.sel_registerName(b'setFrame:display:'), frame, True)

    log.info("macOS overlay: NSWindow %#x  level=1000  behavior=337  frame=(%g,%g %gx%g)",
             ns_window, cocoa_x, cocoa_y, target_geometry.width(), target_geometry.height())
    return True


class OverlayWindow(QWidget):
    def __init__(self, geometry=None):
        super().__init__()
        self.alpha = 0
        self._stacking = None
        self._stack_timer = None
        self._macos_config_timer = None
        self._macos_config_attempt = 0
        self._macos_config_applied = False
        self._is_macos = platform.system() == 'Darwin'
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        if platform.system() == 'Windows':
            self._stacking = _WindowsOverlayStacking()
            self._stack_timer = QTimer(self)
            self._stack_timer.setInterval(500)
            self._stack_timer.timeout.connect(self._ensure_stacking)
        if self._is_macos:
            self._macos_config_timer = QTimer(self)
            self._macos_config_timer.setSingleShot(True)
            self._macos_config_timer.timeout.connect(self._apply_macos_config_if_visible)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        ui = get_ui_config()
        self._hide_when_transparent = ui.hide_transparent_overlay
        # WindowTransparentForInput enforces native click-through immediately
        # on macOS (ignoresMouseEvents), Windows (WS_EX_LAYERED |
        # WS_EX_TRANSPARENT) and Linux X11 (XShape input mask), including at
        # alpha=255 full black and before delayed Cocoa configuration runs.
        self.setWindowFlags(
            ui.overlay_flags | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)

        if geometry is None:
            desktop = QApplication.desktop()
            total_rect = QRect()
            for i in range(desktop.screenCount()):
                total_rect = total_rect.united(desktop.screenGeometry(i))
            geometry = total_rect

        self._target_geometry = geometry
        self.setGeometry(geometry)
        if not self._hide_when_transparent:
            self.show()
            if self._is_macos:
                self._schedule_macos_config(reset_retries=True)

    def _cancel_macos_config(self):
        if self._macos_config_timer is not None:
            self._macos_config_timer.stop()
        self._macos_config_attempt = 0
        self._macos_config_applied = False

    def _schedule_macos_config(self, reset_retries=False):
        if self._macos_config_timer is None:
            return
        if reset_retries:
            self._macos_config_attempt = 0
            self._macos_config_applied = False
        if self._macos_config_timer.isActive():
            return
        if self._macos_config_attempt >= len(_MACOS_CONFIG_RETRY_DELAYS_MS):
            return
        delay = _MACOS_CONFIG_RETRY_DELAYS_MS[self._macos_config_attempt]
        self._macos_config_timer.start(delay)

    def _apply_macos_config_if_visible(self):
        if not self.isVisible() or (self._hide_when_transparent and self.alpha <= 0):
            self._cancel_macos_config()
            return
        if _apply_macos_overlay_config(self, self._target_geometry):
            if self._macos_config_timer is not None:
                self._macos_config_timer.stop()
            self._macos_config_applied = True
            self._macos_config_attempt = 0
            return
        self._macos_config_attempt += 1
        if self._macos_config_attempt < len(_MACOS_CONFIG_RETRY_DELAYS_MS):
            delay = _MACOS_CONFIG_RETRY_DELAYS_MS[self._macos_config_attempt]
            self._macos_config_timer.start(delay)

    def setTransparency(self, alpha):
        alpha = max(0, min(255, int(alpha)))
        if (self.alpha == 0) != (alpha == 0):
            log.info("Dimming overlay %s at %s: alpha %d -> %d",
                     "on" if alpha else "off", self.geometry().getRect(), self.alpha, alpha)
        self.alpha = alpha
        if self._hide_when_transparent:
            if alpha > 0:
                if not self.isVisible():
                    self.show()
                    if self._is_macos:
                        self._schedule_macos_config(reset_retries=True)
                elif self._is_macos and not self._macos_config_applied:
                    self._schedule_macos_config()
                self.repaint()
            else:
                self._cancel_macos_config()
                if self.isVisible():
                    self.hide()
            return
        if alpha > 0 and not self.isVisible():
            self.show()
        if self.isVisible():
            self.repaint()
        if self._stack_timer is not None:
            if alpha > 0 and self.isVisible():
                self._ensure_stacking()
                if not self._stack_timer.isActive():
                    self._stack_timer.start()
            else:
                self._stack_timer.stop()

    def _ensure_stacking(self):
        if self._stacking is not None and self.alpha > 0 and self.isVisible():
            self._stacking.ensure_above_apps(int(self.winId()))

    def showEvent(self, event):
        super().showEvent(event)
        if self.alpha:
            log.debug("Dimming overlay shown at %s: alpha %d", self.geometry().getRect(), self.alpha)
        if self._is_macos and (not self._hide_when_transparent or self.alpha > 0):
            self._schedule_macos_config(reset_retries=True)
        if self._stacking is not None:
            self._stacking.ensure_click_through(int(self.winId()))
        if self._stack_timer is not None and self.alpha > 0:
            self._ensure_stacking()
            self._stack_timer.start()

    def hideEvent(self, event):
        if self.alpha:
            log.debug("Dimming overlay hidden at %s: alpha %d", self.geometry().getRect(), self.alpha)
        self._cancel_macos_config()
        if self._stack_timer is not None:
            self._stack_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _):
        painter = QPainter(self)
        # Source mode overwrites the backing store cleanly so reducing alpha
        # from 255 (solid black) down to 0 never leaves stale dark pixels.
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        color = QColor(0, 0, 0, self.alpha)
        painter.fillRect(self.rect(), color)
