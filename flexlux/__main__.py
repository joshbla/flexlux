import sys
import os
import platform
import logging

if __package__ is None or __package__ == "":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt5.QtWidgets import QApplication, QMessageBox
from PyQt5.QtCore import Qt

from flexlux import VERSION
from flexlux import autostart
from flexlux.single_instance import SingleInstance, SingleInstanceError, SHOW, ACKNOWLEDGED, QUEUED

log = logging.getLogger("FlexLux")


def _quit_hint():
    system = platform.system()
    if system == "Darwin":
        return "Choose Quit from its menu bar icon, or quit it in Activity Monitor"
    if system == "Windows":
        return "Choose Quit from its tray icon, or end it in Task Manager"
    return "Choose Quit from its tray icon, or end the flexlux process"


def _report_unresponsive():
    hint = _quit_hint()
    box = QMessageBox(QMessageBox.Warning, "FlexLux is already running",
                      "Another copy of FlexLux is already running but is not responding.\n\n"
                      f"{hint}, then open FlexLux again.")
    box.setWindowFlags(box.windowFlags() | Qt.WindowStaysOnTopHint)
    box.exec_()


def _hand_off(instance, login_launch):
    """Exit code for a launch that found FlexLux already running."""
    if login_launch:
        log.info("FlexLux is already running; login launch exits")
        return 0
    result = instance.send(SHOW)
    if result in (ACKNOWLEDGED, QUEUED):
        log.info("FlexLux is already running; asked it to show its panel (%s)", result)
        return 0
    log.warning("FlexLux is already running but did not respond to a second launch")
    _report_unresponsive()
    return 1


def main():
    login_launch = autostart.LOGIN_ARG in sys.argv[1:]
    log.info("FlexLux v%s starting on %s%s", VERSION, platform.system(), " at login" if login_launch else "")
    if platform.system() == "Windows":
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    instance = SingleInstance.for_current_user()
    try:
        is_running_copy = instance.acquire()
    except SingleInstanceError as e:
        log.warning("Duplicate-launch guard unavailable: %s; starting anyway", e)
        is_running_copy = True
    if not is_running_copy:
        sys.exit(_hand_off(instance, login_launch))

    try:
        autostart.repair()
    except Exception:
        log.warning("Could not repair the login entry", exc_info=True)

    # Imported only once this is the running copy, so a duplicate launch exits
    # before loading the brightness and display backends.
    from flexlux.app import FlexLuxApp
    ex = FlexLuxApp()

    def on_message(message):
        if message == SHOW:
            if not ex.isVisible():
                ex.toggle_window()
        else:
            log.warning("Ignoring unknown message from another FlexLux launch: %r", message)

    instance.message_received.connect(on_message)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
