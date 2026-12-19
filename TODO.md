# TODO

## Verification

- Verify display profiles on physical Mac and Windows setups: connect a second display during settling and during a fade, interrupt the transition by hand, unplug the last bright monitor, and check recovery from black with extended and mirrored screens. Include a monitor with a slow hardware response.

- Verify macOS software dimming on displays where CoreGraphics silently ignores gamma changes (for example, some HDR configurations). The overlay handles reported failures; a successful write that has no visible effect needs hardware verification.

- Verify the daily schedule on macOS: warmth and dimming follow the schedule, Resume works, and the built-in display dims its backlight before software dimming starts. Checked on Windows and in a simulated macOS schedule.
- Verify on macOS that the schedule page's time fields take typing in the installed app, and that closing the panel from the tray icon gives the keyboard back to the app that was in front. Checked only in a scripted test window with synthetic clicks and keys.
- Verify on macOS that evening auto-brightness leaves the schedule active and the link choice unchanged with a real brightness key interceptor.

- Verify the shared black panel on real Windows and Linux: it matches macOS, sits above the taskbar on the screen under the cursor (Linux now uses the same work-area placement as Windows, which should fix stacked secondary screens), and the warmth page's time fields accept typing. Checked only on macOS.
- Verify warmth on real Windows hardware: the slider tints every display, the default gamma limit triggers the "Allow Stronger Warmth" offer, the elevated registry change works after sign-in, and quitting restores neutral color. Untested; written on macOS.
- Verify warmth on Linux X11 (XRandR gamma): tint applies per CRTC, quitting restores, and the panel hides warmth under Wayland. Untested.

- Verify the Windows monitor-enumeration patch (it prefers the active monitor when a closed laptop panel shares an output) with the lid open, with two external monitors, and in mirror mode. Checked only with the lid closed and one external monitor. Recheck the patch before upgrading the pinned screen-brightness-control.
- Verify the schedule's Morning brightness on a real morning: with "Brighten back in the morning" off the screen stays dimmed after night; with it on, wake up ends at the shown percent and the day stays there. Checked only by code review and an offscreen render.
- Verify hardware brightness detection on Linux: the startup probe offers the right half only for monitors that answer, and detection reruns after a screen change. Checked on Windows (automated tests plus the running build).
- Verify background brightness I/O on real Windows hardware: dragging the slider and leaving the panel open should stay smooth, including with a monitor whose DDC/CI is blocked (KVM/hub). Simulated slow-monitor checks passed on macOS; not yet run on Windows or Linux.

- Verify the primary monitor per connected display set on real hardware: alternate two multi-display setups, check the markers and confirm the unlinked evening schedule warms and dims only each setup's primary (macOS: built-in plus external). On Windows/Linux, check that monitors report an EDID serial so they can be chosen.

- Check Windows and X11 hardware with swapped monitor order and duplicate names. Verify overlay and warmth target selection and measure overlay stacking cost on Windows.
- Verify Launch at Startup with a quarantined, then moved, macOS release and check login after the move.

## Investigate

- Investigate intermittent Windows flashing: compare gamma reset and recovery events with overlay transitions if it recurs.

- Consolidate repeated offscreen panel fixtures for simulated displays, settings and clocks when extending profile and schedule tests. Consider separating panel construction from the main application so the wiring can be tested independently.

- Decide whether FlexLux should control the LG 27GN950's rear lighting over its USB connection, using the protocol OpenRGB already decoded. See [docs/lg-27gn950-usb.md](docs/lg-27gn950-usb.md).
- macOS: verify the unreliable-read handling on the LG 27GN950 through the HDMI KVM (laptop HDMI port or a replacement hub): FlexLux should offer hardware brightness and set it, without the slider jumping. Logic checked only against a monitor whose DDC/CI is fully blocked.

- macOS: running from source (Python 3.14, Qt 5.15.19) crashes with SIGTRAP after the event loop exits, with or without the background-worker change. Determine whether the packaged app also crashes on Quit.
- `logging_setup.py` uses default-value fallbacks for `LOCALAPPDATA` and `XDG_DATA_HOME`; decide whether to keep the XDG spec default and require `LOCALAPPDATA` explicitly.
