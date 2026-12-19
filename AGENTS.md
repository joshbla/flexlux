# FlexLux

PyQt5 desktop app for adjusting monitor brightness via a system tray slider. The code lives in the `flexlux/` package. See `README.md` for full usage and build instructions.

**Platform note:** Windows and macOS are equally primary; both are used daily. Linux (X11) is supported but less tested.

Outstanding work is tracked in the root `TODO.md`.

## Cursor Cloud specific instructions

### Running the application

```bash
source venv/bin/activate
python3 -m flexlux
```

The app starts as a **system tray icon** — it does not open a visible window by default. Click the tray icon to toggle the brightness slider. Right-click for Quit.

- **Slider left (0–100):** software dimming (macOS display transfer tables where available; translucent overlays otherwise)
- **Slider center (100):** minimum hardware brightness, no overlay
- **Slider right (100–200):** increase hardware brightness

### Caveats on Linux cloud VMs

- `screen-brightness-control` will warn/fail when no real monitor hardware is detected. The overlay-based dimming (left half of slider) still works since it's purely PyQt5.
- The app needs an X11 display. The VM typically has `DISPLAY=:1` with Xvfb or Xorg already running.
- Set `XDG_RUNTIME_DIR=/tmp/runtime-ubuntu` to suppress a harmless Qt warning.
- The system tray icon is very small (~3×3px) in some desktop environments; use `xdotool` to find/interact with FlexLux windows programmatically if needed.

### Hardware brightness caveat (DDC/CI)

Hardware brightness requires an unbroken DDC/CI path over the video cable. KVM switches and budget USB-C hubs commonly drop DDC/CI (the monitor still appears by name, but commands fail), leaving the app overlay-only for that display. Some links relay writes but corrupt replies; the macOS backend then sets brightness without reading it back. The monitor's USB upstream port is not a workaround — it carries no brightness control. The primary Mac reaches the LG 27GN950 through an HDMI KVM switch. From the laptop's own HDMI port, writes work and reads are garbage. Its usual one-cable USB-C hub (MegaChips HDMI converter) blocks DDC/CI entirely, so external hardware brightness is expected to be unavailable while video goes through that hub; do not chase this as a bug. See the README's KVM troubleshooting section for the tested paths.

### Linting

No project-specific lint config exists. For basic checks:

```bash
source venv/bin/activate
flake8 flexlux/ --max-line-length=120
```

Pre-existing style warnings (whitespace, line length) are expected.

### Building

```bash
source venv/bin/activate
pyinstaller flexlux.spec
```

Produces a platform-specific executable in `dist/`. See `README.md` for details.

### Tests

With the virtual environment activated, use `python -m tests` from the project root, or name individual suites (`python -m tests profiles panel`). On macOS and Linux you can also use `venv/bin/python -m tests` directly. The checks use simulated displays and an offscreen Qt platform. Keep tests independent of the live app, user settings and hardware. Physical display behavior still needs hardware verification.
