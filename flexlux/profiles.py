"""Display preferences remembered separately for each set of connected
monitors: each monitor's brightness and daytime brightness, and whether the
monitors are linked. Monitors are keyed by the app's stable monitor keys,
never by list position."""

from dataclasses import dataclass, field
import hashlib
import json
import logging

log = logging.getLogger("FlexLux")

_ROOT = 'display_setups'
# Old monitor names already copied into a setup, outside the profile group so
# clearing or listing profiles never touches them.
_LEGACY_MIGRATED = 'display_setups_migrated'


def setup_hash(connected):
    # Enumeration order can change on reconnect. EDID strings may contain
    # separators and QSettings keys can be case insensitive on Windows.
    encoded = json.dumps(sorted(connected)).encode('ascii')
    return hashlib.sha256(encoded).hexdigest()


def monitor_slot(monitor_key):
    """Settings-safe stand-in for a monitor key."""
    return hashlib.sha256(monitor_key.encode('utf-8')).hexdigest()[:24]


def _int(settings, key):
    raw = settings.value(key, None)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        log.warning("Ignoring corrupt saved value %s: %r", key, raw)
        return None


def _bool(settings, key):
    raw = settings.value(key, None)
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    return str(raw).lower() == 'true'


@dataclass
class SetupProfile:
    # None when the setup was saved with a single monitor (no link choice).
    link: bool = None
    brightness: dict = field(default_factory=dict)
    day_brightness: dict = field(default_factory=dict)


class DisplayProfiles:
    def __init__(self, settings):
        self._settings = settings

    def load(self, setup, monitor_keys):
        """The saved profile for setup, limited to monitor_keys, or None
        when this setup was never saved."""
        group = f'{_ROOT}/{setup}'
        if not self._settings.contains(f'{group}/saved'):
            return None
        profile = SetupProfile(link=_bool(self._settings, f'{group}/link'))
        for key in monitor_keys:
            prefix = f'{group}/monitors/{monitor_slot(key)}'
            value = _int(self._settings, f'{prefix}/brightness')
            if value is not None:
                profile.brightness[key] = value
            day = _int(self._settings, f'{prefix}/day_brightness')
            if day is not None:
                profile.day_brightness[key] = day
        return profile

    def save(self, setup, profile):
        group = f'{_ROOT}/{setup}'
        self._settings.remove(group)
        self._settings.setValue(f'{group}/saved', True)
        if profile.link is not None:
            self._settings.setValue(f'{group}/link', profile.link)
        for key, value in profile.brightness.items():
            self._settings.setValue(f'{group}/monitors/{monitor_slot(key)}/brightness', value)
        for key, value in profile.day_brightness.items():
            self._settings.setValue(f'{group}/monitors/{monitor_slot(key)}/day_brightness', value)

    def _ambiguous_legacy_names(self):
        """Names an older version gave to identical monitors ("LG", "LG 2"):
        which physical monitor each meant depended on enumeration order."""
        self._settings.beginGroup('brightness')
        names = set(self._settings.childKeys())
        self._settings.endGroup()
        ambiguous = set()
        for name in names:
            base, _, suffix = name.rpartition(' ')
            if suffix.isdigit() and base in names:
                ambiguous.update((name, base))
        return ambiguous

    def migrate_legacy(self, setup, monitors):
        """Copy pre-profile settings, saved by monitor name, into a setup
        seen for the first time. monitors: (monitor key, name) pairs for the
        monitors whose values can be trusted to be theirs.

        Each old name is imported once, into the first new setup that has
        it, so a name reused later never carries a value to another setup;
        names that identical monitors shared are never imported. The old
        Link Monitors choice was global, so every new multi-monitor setup
        starts from it. The old settings stay in place so an older version
        still finds them.
        """
        s = self._settings
        if s.contains(f'{_ROOT}/{setup}/saved'):
            return
        ambiguous = self._ambiguous_legacy_names()
        legacy = SetupProfile()
        if len(monitors) > 1 and s.contains('link_monitors'):
            legacy.link = _bool(s, 'link_monitors')
        imported = []
        for key, name in monitors:
            marker = f'{_LEGACY_MIGRATED}/{monitor_slot(name)}'
            if name in ambiguous or s.contains(marker):
                continue
            value = _int(s, f'brightness/{name}')
            day = _int(s, f'schedule/day_brightness/{name}')
            if value is not None:
                legacy.brightness[key] = value
            if day is not None:
                legacy.day_brightness[key] = day
            if value is not None or day is not None:
                imported.append(marker)
        if legacy.link is None and not imported:
            return
        self.save(setup, legacy)
        for marker in imported:
            s.setValue(marker, True)
        s.sync()
        log.info("Copied earlier saved brightness for %d monitor(s) into this display setup", len(imported))
