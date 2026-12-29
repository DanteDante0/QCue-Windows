# QCue for Windows

QCue is a live show control application built with Python, PySide6, OpenGL, and Art-Net DMX. This repository is the **Windows-native edition** of [QCue](https://github.com/DanteDante0/QCUE), featuring low-latency **WASAPI** audio playback with real-time DSP, native **Qt Multimedia** video decoding, and automatic hardware H.264 transcoding.

## Screenshots

### Desktop App
![QCue Desktop App](screenshots/qcue-desktop.jpg)

### Web Remote (Transport, Cue List, Cards, Mapping & Joystick)
![QCue Web Remote](screenshots/qcue-web-remote.png)

## Windows Native Architecture

- **Audio Engine (`media/win_audio_backend.py`)**: Uses `sounddevice` (**Windows WASAPI**) + `ffmpeg` PCM decoding with an in-memory cache for instant repeat triggers, sample-accurate `start_time_ms` seeks, and real-time DSP (constant-power stereo pan, peaking EQ bands, HPF/LPF, compressor, delay/echo, and soft-clip safety limiting). Falls back to `PySide6.QtMultimedia` automatically if `sounddevice` is unavailable.
- **Video Engine (`media/video_gl.py`)**: Uses a native `PySide6.QtMultimedia` (`QMediaPlayer` + `QVideoSink`) `QObject` frame decoder that feeds QCue's projection mapping, transforms, vignette, blend modes, color filters, and Stage Output / Preview windows without requiring GStreamer.
- **Hardware Transcoding (`media/transcoder.py`)**: Recognizes modern Windows video codecs (H.265/HEVC, VP9, AV1) as compatible and probes FFmpeg hardware H.264 encoders (`h264_nvenc`, `h264_qsv`, `h264_amf`) with automatic fallback to `libx264`.

## Features

- **Audio Cues**: Waveform viewer, start/end trimming, pitch/speed control, looping & devamp slices, EQ/compressor/delay/filter DSP, and volume/pan automation.
- **Video, Image & Text Cues**: Multi-point projection mapping (inline surface renaming, integrated output display & Fullscreen/Windowed mode, aspect-locked `16:9`/display-matched mesh canvas with zoom/pan, automatic Stage Output window for **Test Pattern**), **Cue** / **Transform** / **Filters** sub-tabs, global & per-cue color filters (B&W, Sepia, Invert, Colorize), per-cue bypass toggle, and vignette masking.
- **Lighting & Art-Net DMX (40 Hz)**:
  - Bundled library of **29 fixture profiles** (`fixtures/profiles.json`) covering mainstream LED pars, bars, bi-color panels, blinders, strobes, hazers, and moving heads (wash/spot/beam), plus custom profile creation/editing.
  - Clean empty patch on new shows with **`Load patch from show:`** import for fixtures, groups, and custom profiles; CSV/JSON patch export/import.
  - Smart **auto-addressing** (finds the first free contiguous DMX block automatically on profile/universe changes, load, add, or remove), **batch fixture patching** (`×1`–`×64`), narrower universe/address fields, and `Enter` in **Fixture Label** triggers **`+ Add Fixture`**.
  - Fixture Groups with 1-click checkable membership and individual fixture selection.
  - HSV color wheel with **21-slot (3×7) persistent favorite colors**, dimmer/RGBWAUV/extra channel sliders.
  - 16-bit pan/tilt **2D Stage Pad** with `56px` **`Pan`/`Tilt`** fields (`0–65535`, step `50`), fixed-width **`Home`** button (recalled on bootup for moving fixtures; right-click to recall or reset), **`Reset`** button (jump to saved Home), **`Invert H (Pan)` / `Invert V (Tilt)`** toggles, and **Per-Fixture Position Palettes** (4-column scrollable blue grid with green `#50C878` saved / amber `#f59e0b` unsaved borders, first-click auto-save on amber, batch group recall, and `Ctrl+Z` undo/redo).
  - **Record Cue** & **Update Cue** directly from the Lighting panel (triggering a Light/Chase cue clears stale manual live overrides so cuelist transitions always play back cleanly), plus the wrapped **`Match Color`** toggle next to **`● Record Cue`** (ON by default — mirrors the color wheel onto recorded Light Cues' cuelist row color, and Cards automatically inherit their linked cue's `row_color`).
  - Searchable fixture profile picker with **`── Recently Used ──`** sorting and **`Save as New Profile`** inside the Profile Editor.
  - **Patching Safety & Dynamic Profile Labels**: Fixture labels dynamically suffix `<name> (<count>ch)` from actual channel count (stripping duplicates), batch patching (`×1`–`×99`) prompts for a DMX address offset (default `10`), and inline Universe/DMX edits block overlaps per universe and `512`-channel overflow.
- **Special LX Overlay Cues (`ui/specials_inspector.py`)**:
  - Dedicated centered **Specials** inspector tab (one-third app width card) with **`Name`**, **`Duration (ms)`**, **`Hotkey`** (inline edit), and **`State`** (`● ON` / `OFF`) columns.
  - Right-click selected fixtures or groups in **Lighting** to **Create Special LX…** or **Add to Special LX ▸** (updates live if active).
  - Independent latching overlays that persist across normal Light Cues, ignore **GO (`Space`)**, **Stop (`Esc`)**, **Panic**, **Blackout (`Ctrl+B`)**, and **Grand Master**, and resolve overlaps with **LTP (last-triggered wins)** and smooth fade-in/fade-out.
  - Appears in **Active / Running Cues** (`★ <name> [SPL]`) with a `×` button to toggle OFF as a manual override; triggerable via **Cards** (desktop + Web Remote with lit `★ ON` state), **hotkeys**, **MIDI**, and **OSC** (`/special/<name_or_index>[/toggle|on|off]`).
- **Followspot / Joystick Control (`core/joystick_engine.py`, `ui/joystick_panel.py`)**:
  - Multi-controller USB/Bluetooth gamepad support via `pygame-ce` (SDL2) with 40 Hz eased kinematics, relative/absolute XY control, deadzone/curve/smoothing, Fine (`0.25x`) & Boost (`2x`) speed modifiers, Park, Home, and momentary/toggle **Hot Strobe** with automatic restore.
  - Per-cue **`Joystick`** arm toggle (plus delayed disarm on off-cue fades) vs. sticky **Manual Override** lock, with live status pill in the status bar (`● Spot Armed (Cue)` / `● OVERRIDE: ...`).
  - Built-in profiles (`fixtures/joystick_profiles.json` — Xbox, DualSense, Minimal Spot, and **`Web Remote (Touch + 8 Buttons)`**) **apply immediately on selection** (no separate Apply button). Hardware profiles only premap Override; all other buttons and newly added/learned rows default to **`— None —`**.
  - Selecting **`Web Remote (Touch + 8 Buttons)`** auto-selects **Web Remote** as the controller and shows numbered inputs (`1`, `2`, `3`…) with a per-row **Color** picker swatch (left-click to pick, right-click to clear) and compact fixed column widths so **Parameter** has generous space.
  - Click any DMX slider label to extract its parameter/value into Joystick Mapping (selecting **Dimmer** or an additive color channel from the dropdown defaults to **`255`**), with **Value / Slider** mode and 3-way **`Toggle` (default) / `Hold` / `Trigger`** press modes plus timed fade durations (`0.00`–`30.00 s`) locked to the **40 Hz Art-Net clock** for smooth fades.
- **Chase Library & Effects**:
  - Persistent `ChasePreset` library saved with the show (`+ New`, `- Del`, `Target:` selector, and `Default` pin toggle).
  - Step builder with per-step channel editor, `0 ms`–`60000 ms` step duration, crossfade time, live **`▶ Preview Chase`** / **`■ Stop Chase`**, and quick **`+ Chase Step`** button.
- **Fade Cues**: Adjust target parameters directly in the **`Audio`** or **`Video`** tabs; **`Stop Target When Fade Completes`** toggle lives in **`Basics`**.
- **Cards Inspector Tab**: Customizable responsive card grid (up to **8×6**) with colors, auto-shrinking labels, smart reflow, Edit Mode drag-and-drop, right-click **`Add to Card` / `Add Selected to Card(s)`** from the cuelist (auto-filling empty slots and auto-numbering unnumbered cues as `C1`, `C2`, …), **`Clear All`** with confirmation, and undo/redo.
- **OSC Inspector & Console Library**: Bundled offline library (`core/osc_profiles.json`) with **21 mainstream console & VJ presets**, wildcard matching, live dB/% argument slider, and discrete preset dropdown.
- **Local-Network Web Remote**: Built-in browser remote (`http://<local-ip>:7777`) with collapsible/draggable **Transport** (GO/Pause/Stop), **Selected Cue** (large performer view of the standby/selected cue with `Q#` & name on the same row, smaller type badge, notes, row-color accent, and **⛶ Full Screen** takeover), **Cue List** (live timers, row coloring, collapsible Groups with larger touch toggles), **Cards**, zoomable **Mapping** (`12%`–`800%` zoom, `[-3.0, 4.0]` vertex range, selected-dot glow, fine X/Y nudge/reset, **Test Pattern** toggle), and **Followspot / Joystick** (touch XY pad, two-way synced **`Inv H` / `Inv V`** buttons, **2×4 custom button card** right next to the joystick that auto-resizes when more buttons are added, shows custom colors, and highlights with a `#50C878` green border when active, HTML5 Gamepad API, Override, Hot Strobe, Fine/Fast/Park, fast-polled Dimmer during fades, Zoom, Color & Gobo chips) panels — **drag-to-reorder panels (`⋮⋮` handles) and collapsed/expanded states persisted via `QSettings`**, debounced disconnect detection, plus **Remote Security & Access Log** (`Remote` tab: optional PIN login with `HttpOnly; SameSite=Strict` cookies, CSRF guard, per-user PIN Manager, and 500-entry Access Log).
- **Show Management & Safety**: Unified transport bar with `GO` / `STOP` safety countdown, fixed-width Art-Net packet & Spacebar status indicators (`TEXT INPUT` with Esc tooltip), `Save | Cancel` Show Settings dialog with properly wired defaults (Light fade/duration, Audio gain/fade-in/fade-out, per-type Follow including `chase`, dropped media defaults, and optional **GO / STOP / Previous Cue / Next Cue clicker & navigation hotkeys**), configurable **Double-Esc Lights** behavior (**Ignore Lights** default / **Blackout Lights**), batch editing in **Basics**, Saved Shows manager, combined **Exit QCue** dialog (unsaved changes + optional **Zero out all lights** with **Keep Pan/Tilt positions** toggle), collapsible Group cues, Active/Running Cues sidebar, preflight checker, Show Lock, Audition mode, and smooth/hard Stop blackout (`Esc`).

## Prerequisites

- **Windows 10 / 11 (64-bit)**
- **Python 3.12+** (install from [python.org](https://www.python.org/downloads/) or via `winget install Python.Python.3.12`)
- **FFmpeg** on `PATH` (for waveform decoding, native WASAPI PCM decode, and video transcoding):
  ```powershell
  winget install Gyan.FFmpeg
  ```

## Quick Start

1. Clone this repository:
   ```powershell
   git clone https://github.com/DanteDante0/QCue-Windows.git
   cd QCue-Windows
   ```
2. Double-click **`Start QCue Windows.bat`**.
   On first run it automatically invokes `scripts\setup_win.bat`, which:
   - Finds Python via `py -3` (avoiding the Microsoft Store `python` stub)
   - Creates `.venv` and installs `requirements.txt` (including `PySide6`, `PyOpenGL`, `numpy`, `sounddevice`, `python-osc`, `mido`, `pygame-ce`)
   - Checks for `ffmpeg` on `PATH`
   - Launches QCue

## Building a Standalone Windows `.exe`

Double-click **`Build QCue Windows.bat`** (or run `scripts\build_win_app.bat`). It uses PyInstaller to bundle Python, Qt (`QtMultimedia` & `QtOpenGLWidgets`), `sounddevice`, `fixtures/`, `core/osc_profiles.json`, and `QCue pixel tears icon.ico` into:

```text
dist\QCue\QCue.exe
```

## Windows Files

| File | Purpose |
| --- | --- |
| `Start QCue Windows.bat` | Sets up `.venv` if needed and launches QCue |
| `Build QCue Windows.bat` | Wrapper to build standalone `dist\QCue\QCue.exe` |
| `scripts\setup_win.bat` | Creates `.venv`, installs dependencies, checks FFmpeg |
| `scripts\build_win_app.bat` | PyInstaller build script for Windows |
| `QCue pixel tears icon.ico` | Application icon |

## Keyboard Shortcuts

| Shortcut | Action |
| --- | --- |
| `Space` | GO (fire standby cue) |
| `Esc` | Panic (fade out; double-tap for hard blackout) |
| `L` | Load selected cue |
| `P` | Pause / Resume selected cue |
| `S` | Stop selected cue |
| `V` | Preview selected cue |
| `C` | Cycle Follow Mode |
| `G` / `Ctrl+F` | Jump to cue |
| `Ctrl+S` | Save show |
| `Ctrl+Z` / `Ctrl+Y` | Undo / Redo |
| `Ctrl+G` | Group selected cues (Timeline) |
| `Ctrl+B` | Toggle Blackout |
| `Ctrl+L` | Toggle Show Lock |
| `Ctrl+O` / `F11` | Toggle Stage Output window |

## Project Structure

- `main.py` — Application entry point
- `core/` — Show data model (`show_model.py`), Cue Engine (`engine.py`), Art-Net DMX engine (`artnet.py`), Joystick/Followspot engine & profiles (`joystick_engine.py`, `joystick_profiles.py`), OSC/MIDI, OSC console library (`osc_profiles.json`), Web Remote (`web_remote.py`), preflight checker (`preflight.py`)
- `media/` — Native Windows WASAPI audio backend (`win_audio_backend.py`), audio engine (`audio_engine.py`), Qt Multimedia/OpenGL video stage & mapping (`video_gl.py`), transcoder (`transcoder.py`), waveform generator (`waveform.py`)
- `ui/` — Main booth window (`main_window.py`), Lighting & Chase inspector (`light_inspector.py`), Joystick/Followspot tab (`joystick_panel.py`), Audio inspector (`waveform_widget.py`), Video/Surface editor (`surface_editor.py`), Cue table, Group inspector, theme
- `fixtures/` — Built-in and custom DMX fixture profiles (`profiles.json`) and Joystick profiles (`joystick_profiles.json`)
- `tests/` — Unit test suite

## Running Tests

```powershell
.venv\Scripts\python.exe -m unittest tests/test_engine.py tests/test_artnet.py tests/test_custom_fixtures_and_groups.py tests/test_show_model.py tests/test_preflight_and_ui.py -v
```

## License

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0-or-later)**. See [LICENSE](LICENSE) or <https://www.gnu.org/licenses/gpl-3.0.html> for the full license text.
