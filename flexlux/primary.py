"""One primary choice per set of monitors in this computer's settings."""

from flexlux.profiles import setup_hash


def setup_key(connected):
    return 'primary_by_setup/' + setup_hash(connected)


def migrate_primary(settings, connected):
    """Associate the old global choice with just one setup, once."""
    if not settings.contains('primary_monitor') or settings.contains('primary_migrated'):
        return
    primary = settings.value('primary_monitor', type=str)
    previous = settings.value('schedule/connected', [], type=list)
    # Prefer the last saved setup, even if the displays changed while the
    # app was closed. Otherwise wait for a setup with this monitor. A lone
    # display or an ambiguous serial cannot have been chosen as primary.
    for monitors in (previous, connected):
        if len(monitors) > 1 and monitors.count(primary) == 1:
            key = setup_key(monitors)
            if not settings.contains(key):
                settings.setValue(key, primary)
            settings.setValue('primary_migrated', True)
            settings.sync()
            return
