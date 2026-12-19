# FlexLux

Adjust your monitor brightness through a simple taskbar app. Reach the maximum brightness for your monitor or dim your monitor below its natural settings by artificially darkening the screen.

Compatible with Windows, Linux, and macOS.

## Features

- 🌓 Adjust screen brightness beyond hardware limits
- 🎯 Simple slider interface accessible from system tray
- 🖥️ Cross-platform support (Windows, Linux, macOS)
- 🌑 Artificial darkening for ultra-low brightness
- Screen warmth (blue-light reduction) from neutral down to a deep 1200K
- ⚡ Lightweight and minimal resource usage

## How to Run FlexLux

There are two ways to run FlexLux:

### Option 1: Run from Source (Requires Python)

This method runs the Python script directly. Good for development or if you have Python installed.

#### Quick Start with Launcher Scripts

```bash
# Linux/macOS
./flexlux.sh

# Windows
flexlux.bat
```

These scripts automatically create a virtual environment, install dependencies, and launch the application.

#### Manual Installation

1. Clone the repository:
```bash
git clone https://github.com/joshbla/flexlux.git
cd flexlux
```

2. Create a virtual environment:
```bash
# Windows
python -m venv venv
.\venv\Scripts\activate

# Linux/macOS
python3 -m venv venv
source venv/bin/activate
```

3. Install dependencies:
```bash
pip install -r requirements.txt
# or manually: pip install PyQt5 Pillow screen_brightness_control
```

4. Run the application:
```bash
python -m flexlux
```

### Option 2: Run as Compiled Executable (No Python Required)

This method uses a standalone executable that includes Python and all dependencies. Best for end users.

#### Using Pre-built Executable

If you have a pre-built executable:
- **Windows**: Double-click `flexlux.exe` in the `dist/` folder
- **macOS**: Double-click `flexlux.app` in the `dist/` folder
- **Linux**: Run `./dist/flexlux` from terminal or double-click if your file manager supports it

#### Building Your Own Executable

**Important:** PyInstaller creates platform-specific executables. You must build on each platform to get that platform's native format:

- **Windows**: Creates `flexlux.exe`
- **macOS**: Creates `flexlux.app` bundle
- **Linux**: Creates `flexlux` executable (no extension)

To build:

```bash
# First, install PyInstaller (if running from source)
pip install pyinstaller

# Build using the spec file (recommended)
pyinstaller flexlux.spec

# Or build manually:
# Windows
pyinstaller --onefile --windowed --icon=assets/icon.png --add-data="assets/icon.png;assets/" flexlux/__main__.py

# Linux/macOS  
pyinstaller --onefile --windowed --icon=assets/icon.png --add-data="assets/icon.png:assets/" flexlux/__main__.py
```

The executable will be created in the `dist/` directory.

## Prerequisites

- **For running from source**: Python 3.9 or higher (3.10+ recommended)
- **For compiled executable**: No prerequisites, everything is bundled

## Usage

1. Launch FlexLux - it will appear in your system tray
2. Click the tray icon to show/hide the brightness slider
3. Move the slider:
   - **Right** (100-200): Increase hardware brightness
   - **Center** (100): Minimum hardware brightness
   - **Left** (0-100): Dim below the hardware minimum

On macOS, FlexLux dims each display through its color output when available, avoiding a full-screen overlay. If a display's color controls are unavailable, FlexLux uses an overlay for software dimming. At the darkest setting FlexLux normally keeps each screen faintly visible; see **Restore Black Screens** below for when a screen may go fully black.

### Display setups

FlexLux remembers brightness and the **Link Monitors** choice separately for each connected display setup. A setup is identified by the monitors themselves, not their enumeration order. The first time a setup appears, it keeps the live brightness settings. When a previously seen setup reconnects, FlexLux waits three seconds for display connections to settle, then eases each saved brightness to its previous value over twenty seconds. Moving a monitor's slider during this transition stops the transition for that monitor; other monitors continue to their saved values. Unplugging or connecting displays during the transition stops it and starts setup detection again.

For example, a laptop on its own can have one brightness and link choice, while the same laptop connected to a TV has another. Returning to either arrangement restores that setup's saved values. A newly connected monitor in a known setup starts at its current brightness until saved settings are restored; a monitor without a unique identity cannot be safely restored by identity.

### Primary monitor

With more than one monitor, each monitor's name has a **Primary** marker at the right end (just a dot when the name leaves too little room; a name too long to fit is shortened, and its tooltip shows it in full). Click a marker to make that monitor primary (the filled dot shows the choice) and click it again to clear it. FlexLux never picks a primary on its own. The choice is saved separately for each display setup and matters only while **Link Monitors** is unchecked (the markers are faded while it is checked):

- **Linked**, or **no primary chosen**: Warmth and the daily schedule apply to every monitor.
- **Unlinked with a primary**: Warmth and the daily schedule apply only to the primary. The other monitors stay wherever you set them, and changing them never pauses the schedule. When a monitor stops being scheduled (unlinking, choosing another primary, or the primary being unplugged), its warmth is cleared and its brightness is left as it is; a monitor that joins takes its current brightness as its daytime brightness.

FlexLux remembers a separate primary for each set of displays on this computer. For example, you can choose your desk monitor when it's connected to your laptop, the laptop screen when a TV is connected, and a third choice when all three are connected. Clearing a choice affects only that setup. Reconnecting the same displays in any order restores their choice, even after restarting FlexLux. A new setup starts without a primary.

When upgrading from a version that saved just one primary, FlexLux keeps it for the last saved setup if that setup included it. Otherwise, the choice goes to the first multi-display setup where that monitor can be identified.

FlexLux identifies monitors by vendor, model and serial number, so renaming or mirroring a monitor with a unique ID doesn't change its identity. A monitor without a unique serial can't be chosen as primary. Its name helps identify the setup, so two such displays with the same name may look like the same setup.

FlexLux maps monitor identities to display outputs on Windows and Linux when the system reports a unique EDID match. This lets primary-only Warmth and software dimming target the right screen instead of relying on list order. If an output cannot be identified unambiguously, FlexLux avoids guessing: the primary marker's tooltip explains when Warmth may still affect every display or when that primary cannot receive Warmth, and software dimming may be unavailable if FlexLux cannot locate the screen. Hardware brightness controls remain per monitor. On macOS, if the primary display's color output cannot be adjusted, it gets no Warmth, and no other display is tinted in its place.

### Warmth

The **Warmth** checkbox and slider below the brightness controls tint every display (or only the primary monitor; see above) toward orange, from neutral (6500K) at the left to 1200K at the right; about a third of the way along matches macOS Night Shift's warmest setting. Moving the slider turns warmth on; the checkbox turns it off without losing the level. Warmth works on displays that Night Shift skips, such as TVs.

### Daily schedule

The **Schedule** checkbox below Warmth (also **Daily Schedule** in the tray menu) gradually warms and dims every screen (or only the primary monitor; see Primary monitor) in the evening and eases warmth back in the morning, following the system clock. The row shows the current phase: Day, Winding down, Night, or Waking up. By default it matches a room light on the same routine:

- **Wind down**, 8 PM to midnight: warmth rises steadily from neutral to the night warmth, and brightness falls from each monitor's daytime setting to the night dimming level, quickly at first and leveling off toward midnight (three quarters of the way by 10 PM), which keeps the screen in step with a room light dimming over the same hours.
- **Night**, midnight to 10 AM: holds the night settings.
- **Wake up**, 10 to 11 AM: eases back to neutral warmth. Brightness comes back up only if **Brighten back in the morning** is checked on the schedule page; its **Morning brightness** slider sets the hardware brightness percentage to restore.

The schedule never raises brightness unless **Brighten back in the morning** is checked (it is off by default). With it off, the schedule only darkens: a screen already darker than the schedule's level is left alone, and after night it stays dimmed until you raise it yourself. With it on, wake up brings each monitor to the **Morning brightness** shown under it on the schedule page (a hardware brightness percentage; screens without hardware control end undimmed), and the day continues at that level. Only wake up raises brightness; if the computer sleeps through it, the screen is not brightened.

The arrow at the end of the row opens the schedule page, where the four times, the night warmth (2500K by default), night dimming (45% darker by default), and morning brightness can be changed; each shows its current value. Night dimming matches the Artificial half of the brightness slider: the left end is darkest, and **Not dimmed** means brightness is left at its daytime level all night while Warmth can still change. Wake up has to start after wind down ends; times out of order are not applied. Scheduled dimming uses the same range as the brightness slider, so on a monitor with hardware control the backlight dims first and software dimming takes over below it.

Moving a brightness slider during the day sets that monitor's daytime brightness. If you dim below the hardware minimum during the day, FlexLux holds that level: warmth still follows the schedule, the screen dims further only once the schedule would be darker than the held level, and the hold ends when the next day starts (wake up brings it to the morning brightness only if Brighten back in the morning is checked). Any other change by hand, including warmth at any time and brightness outside the day, pauses the schedule until **Resume** is clicked (on the schedule row or in the tray menu) or the next wake up starts; the pause survives restarts. Starting FlexLux, resuming, and waking the computer from sleep go straight toward the current scheduled state, crossing large differences over about ten seconds instead of jumping. Turning the schedule off leaves the screen as it is.

### Restore Black Screens

At slider zero, FlexLux normally keeps the last screen readable rather than making every display black. An unlinked monitor can go fully black only when FlexLux can distinguish its dimming target from another active monitor that stays at least 40 on the slider (the readable part of the range). Two black screens cannot qualify each other; an unknown or shared display target cannot be used to decide that another screen is safe to black out. Linking monitors or changing display connections immediately restores the readable floor. While any screen is black, **Restore Black Screens** appears in the tray menu; choosing it brings every monitor at slider zero back to 100 (the undimmed position).

### Running FlexLux more than once

FlexLux runs one copy per user. Opening it again asks the running copy to show its panel rather than starting a second copy. A duplicate launch at login exits quietly. If the running copy cannot respond, FlexLux explains how to quit it before trying again.

### Gamma notes

Warmth on all platforms and software dimming on macOS use each display's gamma ramp. Other apps that also write it, such as f.lux, can cause flicker; quit them while using these features. FlexLux puts the original ramps back when it quits.

- **Windows**: by default Windows refuses strong gamma changes, so very warm settings are weakened. When that happens FlexLux offers **Allow Stronger Warmth...** in the tray menu, which asks for administrator approval to set the `GdiIcmGammaRange` registry value; sign out and back in for it to take effect. Gamma changes do not apply to displays running in HDR mode.
- **Linux**: requires X11 (XRandR). Warmth is hidden under Wayland, where X11 gamma changes never reach the screen.

Right-click the tray icon for additional options.

## Platform Notes

- **Windows**: Full functionality supported
- **Linux**: Requires X11 window system. Wayland support may be limited
- **macOS**: Artificial darkening works out of the box. Hardware brightness control for the built-in display uses the native DisplayServices framework. For **external monitors**, install [`m1ddc`](https://github.com/waydabber/m1ddc) to enable hardware brightness via DDC/CI:
  ```bash
  brew install m1ddc
  ```
  This is optional — if `m1ddc` is not installed, or if a display doesn't support DDC/CI (common with TVs), the hardware brightness side of the slider will be grayed out and software dimming still works normally.

## Troubleshooting

If brightness control doesn't work:
- Ensure your display drivers are up to date
- On Linux, you may need to run with elevated privileges: `sudo python -m flexlux`
- On macOS, if the hardware brightness slider is grayed out for an external monitor, install `m1ddc` (`brew install m1ddc`) and restart FlexLux. If it's still grayed out, your display likely doesn't support DDC/CI
- Check that `screen_brightness_control` supports your hardware

### Hardware brightness stopped working after a monitor firmware update

Some monitors turn off DDC/CI, or hide its menu option, while Variable Refresh Rate (VRR, also called Adaptive-Sync, FreeSync or G-SYNC) is on. A firmware update can also reset the setting. The symptom is that the hardware side of the slider is unavailable, or controls a different screen, and only software dimming affects the monitor.

- Turn off VRR in the monitor's on-screen menu, then check that DDC/CI is enabled.
- Quit and reopen FlexLux. It looks for hardware brightness only at startup and when the screen setup changes.

Tested with an ASUS ROG Strix OLED XG32UCWMG: after a firmware update, DDC/CI was missing from the menu and FlexLux could not control the monitor's brightness. With VRR off, DDC/CI appeared under System Setup > OSD Setup, and hardware brightness worked again after restarting FlexLux.

### Hardware brightness not working through a KVM switch or USB-C hub

Hardware brightness uses DDC/CI, which travels over the video cable itself. Many KVM switches and budget USB-C hubs/docks pass the monitor's identity (EDID) but drop DDC/CI traffic, so the display still appears by name while brightness commands fail. The symptom is that the hardware side of the slider is unavailable and only software dimming works.

- On macOS, you can confirm this with `m1ddc`: run `m1ddc display list` to find the display number, then `m1ddc display <number> get luminance`. A "DDC communication failure" error while the monitor is listed means something in the video path is blocking DDC/CI.
- Some links relay brightness changes but corrupt the monitor's replies, so reads return a different, often impossible, value each time. FlexLux detects this at startup: it still offers hardware brightness but stops reading it back, so brightness changed with the monitor's own buttons is not reflected in the slider.
- Connecting the monitor's USB upstream port does not help. It only enables the monitor's built-in USB ports, vendor lighting software, and firmware updates — brightness control does not travel over USB.
- Fixes: connect the video cable directly to the computer, use a Thunderbolt dock (which tunnels native DisplayPort, including DDC/CI), or use a KVM/hub that explicitly supports DDC/CI passthrough.

Tested with an LG 27GN950 and an HDMI KVM switch:

- A MacBook Pro's video through a GenesysLogic-based USB-C hub into the KVM: DDC/CI fails. The hub was the blocker.
- The MacBook Pro's own HDMI port into the KVM: brightness changes work, but reads return garbage.
- A Windows PC through the same KVM: LG OnScreen Control reads and sets brightness, with the monitor's USB cable unplugged.
- The MacBook Pro directly to the monitor's DisplayPort input: reads and writes both work.
- The monitor's USB connection exposes only LG's lighting and firmware channels; it sent nothing when brightness changed, and LG's apps use it only for lighting. See [docs/lg-27gn950-usb.md](docs/lg-27gn950-usb.md).

## License

This project is licensed under the terms in the License.md file.
