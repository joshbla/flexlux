import sys
import os
import re
import platform
import plistlib
import logging

logger = logging.getLogger("FlexLux")

LOGIN_ARG = "--login"

_MAIN_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "__main__.py")
_LABEL = "com.flexlux.app"
_PLIST_PATH = "~/Library/LaunchAgents/com.flexlux.app.plist"
_DESKTOP_PATH = "~/.config/autostart/flexlux.desktop"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

_TRANSLOCATED_MESSAGE = (
    "macOS is running this copy of FlexLux from a temporary location because it was opened "
    "straight from its download, so it can't open at login from here.\n\n"
    "Quit FlexLux, drag FlexLux into the Applications folder in Finder, open it from there, "
    "then turn on Launch at Startup again.")


class AutostartError(Exception):
    """The login entry could not be changed; the message is written for the user."""


def _is_frozen():
    return getattr(sys, 'frozen', False)


def is_translocated(path):
    """macOS App Translocation runs quarantined downloads from a randomized
    read-only path that disappears, so it must never be saved for login."""
    return "/AppTranslocation/" in path


def _command_args():
    if _is_frozen():
        return [sys.executable, LOGIN_ARG]
    return [sys.executable, _MAIN_SCRIPT, LOGIN_ARG]


def _same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


# --- Windows -------------------------------------------------------------

def _windows_command(args):
    return " ".join(f'"{a}"' if a != LOGIN_ARG else a for a in args)


def parse_windows_command(command):
    return [quoted if quoted else bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', command)]


def _read_windows():
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_READ)
    except FileNotFoundError:
        return None
    try:
        value, _ = winreg.QueryValueEx(key, "FlexLux")
        return parse_windows_command(value)
    except FileNotFoundError:
        return None
    finally:
        winreg.CloseKey(key)


def _write_windows(args):
    import winreg
    key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE)
    try:
        if args is None:
            try:
                winreg.DeleteValue(key, "FlexLux")
            except FileNotFoundError:
                pass
        else:
            winreg.SetValueEx(key, "FlexLux", 0, winreg.REG_SZ, _windows_command(args))
    finally:
        winreg.CloseKey(key)


# --- macOS ---------------------------------------------------------------

def _read_plist():
    path = os.path.expanduser(_PLIST_PATH)
    if not os.path.exists(path):
        return None
    with open(path, 'rb') as f:
        return list(plistlib.load(f)["ProgramArguments"])


def _write_plist(args):
    path = os.path.expanduser(_PLIST_PATH)
    if args is None:
        if os.path.exists(path):
            os.remove(path)
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        plistlib.dump({"Label": _LABEL, "ProgramArguments": args, "RunAtLoad": True}, f)


# --- Linux ---------------------------------------------------------------

def _escape_desktop_arg(arg):
    escaped = (
        arg.replace('\\', '\\\\')
        .replace('"', '\\"')
        .replace('`', '\\`')
        .replace('$', '\\$')
        .replace('%', '%%')
    )
    return f'"{escaped}"'


def _desktop_exec(args):
    return " ".join(_escape_desktop_arg(a) if a != LOGIN_ARG else a for a in args)


def parse_desktop_exec(exec_line):
    # Desktop-entry spec: inside double quotes a backslash escapes " ` $ and
    # itself; %% is the field-code escape.
    args = []
    for quoted, bare in re.findall(r'"((?:[^"\\]|\\.)*)"|(\S+)', exec_line):
        arg = re.sub(r'\\(["`$\\])', r'\1', quoted) if quoted else bare
        args.append(arg.replace('%%', '%'))
    return args


def _read_desktop():
    path = os.path.expanduser(_DESKTOP_PATH)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        for line in f:
            if line.startswith("Exec="):
                return parse_desktop_exec(line[len("Exec="):].rstrip("\n"))
    return []


def _write_desktop(args):
    path = os.path.expanduser(_DESKTOP_PATH)
    if args is None:
        if os.path.exists(path):
            os.remove(path)
        return
    entry = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=FlexLux\n"
        f"Exec={_desktop_exec(args)}\n"
        "Hidden=false\n"
        "NoDisplay=false\n"
        "X-GNOME-Autostart-enabled=true\n")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(entry)


# --- Public --------------------------------------------------------------

def _read_entry():
    """The saved login command as an argument list, or None if there is none."""
    system = platform.system()
    if system == "Windows":
        return _read_windows()
    if system == "Darwin":
        return _read_plist()
    return _read_desktop()


def _write_entry(args):
    system = platform.system()
    if system == "Windows":
        _write_windows(args)
    elif system == "Darwin":
        _write_plist(args)
    else:
        _write_desktop(args)


def is_enabled():
    """True only if a login entry exists and still points at an existing
    program, so a broken entry shows as off and can be turned back on."""
    try:
        args = _read_entry()
    except Exception:
        logger.warning("Could not read the login entry", exc_info=True)
        return False
    if not args:
        return False
    return all(os.path.exists(a) for a in args if a != LOGIN_ARG)


def set_enabled(enabled):
    if enabled and platform.system() == "Darwin" and is_translocated(sys.executable):
        raise AutostartError(_TRANSLOCATED_MESSAGE)
    try:
        _write_entry(_command_args() if enabled else None)
    except Exception as e:
        logger.warning("Failed to %s autostart", "enable" if enabled else "disable", exc_info=True)
        raise AutostartError(f"FlexLux could not {'add' if enabled else 'remove'} its login item: {e}") from e


def repair():
    """Point the login entry at this copy when the copy it names is gone (the
    app was moved) or is this copy with an outdated command. Entries naming
    another existing copy, or a source checkout, are left alone. Returns True
    if the entry was rewritten."""
    if not _is_frozen():
        return False
    stored = _read_entry()
    desired = _command_args()
    if stored is None or stored == desired:
        return False
    target = stored[0] if stored else None
    if target is not None and os.path.exists(target) and not _same_path(target, sys.executable):
        logger.info("Login entry starts another copy of FlexLux (%s); leaving it", target)
        return False
    if platform.system() == "Darwin" and is_translocated(sys.executable):
        logger.warning("Login entry names a missing FlexLux (%s), and this copy runs from a temporary "
                       "App Translocation path; move FlexLux to Applications to repair it", target)
        return False
    _write_entry(desired)
    logger.info("Login entry updated from %s to %s", stored, desired)
    return True
