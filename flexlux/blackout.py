"""When a monitor at the bottom of its slider may go fully black instead of
stopping at the readable floor."""


def blackout_allowed(monitor_idx, values, screens, peer_min):
    """True when another monitor stays readable on a screen of its own: one
    still connected, different from this monitor's (mirrored monitors share
    a screen), and at least peer_min on its slider. values and screens are
    per monitor; a screen is the one showing the monitor, or None when it is
    unknown or offline.

    Two monitors both at zero never qualify each other, so the last readable
    screen can never go black.
    """
    if values[monitor_idx] != 0 or screens[monitor_idx] is None:
        return False
    for peer in range(len(values)):
        if peer == monitor_idx or screens[peer] is None or screens[peer] == screens[monitor_idx]:
            continue
        # An overlay affects a whole mirrored group. A bright slider in that
        # group is no guarantee the shared screen can show the recovery UI.
        if all(value >= peer_min for value, screen in zip(values, screens) if screen == screens[peer]):
            return True
    return False
