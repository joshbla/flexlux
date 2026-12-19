import logging
import platform
from typing import Protocol, Optional, Union


log = logging.getLogger("FlexLux")


class BrightnessBackend(Protocol):
    min_brightness: int

    def list_monitors(self) -> list[str]: ...
    # Physical changes not represented by Qt's screen list.
    def monitors_changed(self) -> bool: ...
    def has_hardware_control(self, display: str) -> bool: ...
    # True when the display has a hardware control that did not answer when
    # probed, so detecting again later may find it working.
    def hardware_probe_failed(self, display: str) -> bool: ...
    def get_brightness(self, display: str) -> Optional[int]: ...
    def set_brightness(self, value: int, display: str) -> None: ...
    def get_display_bounds(self, display: str) -> Optional[tuple]: ...
    def gamma_dimming_key(self, display: str) -> Optional[int]: ...
    def allows_black_dimming(self, display: str) -> bool: ...
    # Gamma controller key of the display's own output, for tinting it alone,
    # or None when the backend cannot identify it.
    def warmth_output_key(self, display: str) -> Optional[Union[int, str]]: ...
    # Identifier of the physical monitor that stays the same across restarts,
    # reconnection and mirroring, or None when it has none. Identical monitors
    # without serial numbers share one.
    def monitor_identity(self, display: str) -> Optional[str]: ...
    def cleanup(self) -> None: ...


def get_backend() -> BrightnessBackend:
    if platform.system() == "Darwin":
        from flexlux.brightness.mac import MacBrightnessBackend
        return MacBrightnessBackend()
    else:
        from flexlux.brightness.sbc_backend import SbcBrightnessBackend
        return SbcBrightnessBackend()


def get_key_interceptor():
    """Return a brightness-key interceptor for this platform, or None.

    On Darwin a constructed (but not yet started) MacBrightnessKeyInterceptor
    is returned. On every other platform None is returned. Construction is
    cheap; callers own start()/stop() lifecycle. Returns None if construction
    fails so callers can degrade gracefully without touching platform APIs.
    """
    if platform.system() != "Darwin":
        return None
    try:
        from flexlux.brightness.mac_keys import MacBrightnessKeyInterceptor
        return MacBrightnessKeyInterceptor()
    except Exception as e:
        log.warning("Could not create brightness key interceptor: %s", e)
        return None
