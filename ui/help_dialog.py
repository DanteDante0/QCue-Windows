"""Searchable offline Help / User Guide dialog for QCue for Windows."""

from __future__ import annotations

import html
import re
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "QCue for Windows"

_CSS = """
<style>
  body {
    color: #E2EAE5;
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
    line-height: 1.5;
    margin: 0;
    padding: 4px 8px 18px 8px;
  }
  h1 {
    color: #50C878;
    font-size: 20px;
    margin: 4px 0 8px 0;
    border-bottom: 1px solid #2A342E;
    padding-bottom: 6px;
  }
  h2 {
    color: #CFE9D7;
    font-size: 14px;
    margin: 14px 0 6px 0;
  }
  p { margin: 6px 0; }
  ul, ol { margin: 4px 0 8px 20px; padding: 0; }
  li { margin: 3px 0; }
  code, kbd {
    background-color: #1B231E;
    color: #A7F3C0;
    border: 1px solid #304036;
    border-radius: 3px;
    padding: 1px 5px;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 12px;
  }
  table {
    border-collapse: collapse;
    width: 100%;
    margin: 8px 0;
  }
  th, td {
    border: 1px solid #2E3B33;
    padding: 5px 8px;
    text-align: left;
  }
  th {
    background-color: #1B241E;
    color: #9EE6B5;
  }
  .tip {
    background-color: #17231C;
    border-left: 3px solid #50C878;
    padding: 7px 10px;
    margin: 8px 0;
  }
  .warn {
    background-color: #2A2013;
    border-left: 3px solid #F59E0B;
    padding: 7px 10px;
    margin: 8px 0;
  }
  mark {
    background-color: #D97706;
    color: #111111;
    padding: 0 2px;
    border-radius: 2px;
  }
</style>
"""

HELP_TOPICS: list[dict[str, Any]] = [
    {
        "id": "quickstart",
        "title": "Quick Start",
        "keywords": "start begin overview workflow intro first show",
        "html": """
<h1>Quick Start</h1>
<p><b>QCue for Windows</b> is a live show control application combining <b>WASAPI audio with DSP</b>, <b>Qt Multimedia video with projection mapping</b>, <b>40 Hz Art-Net DMX lighting</b>, <b>Followspot / Joystick control</b>, <b>OSC / MIDI</b>, and a built-in LAN <b>Web Remote</b>.</p>
<ol>
  <li>Create or open a show via <b>File → Saved Shows Manager…</b> or <b>File → Open…</b>.</li>
  <li>Drag audio, video, or image files directly into the cue list — or click <b>+ Add Cue</b> to insert any cue type.</li>
  <li>Configure Art-Net, target IP, and per-cue defaults in <b>File → Show Settings…</b>.</li>
  <li>Press <kbd>Space</kbd> (or click <b>GO</b>) to fire the highlighted standby cue. Press <kbd>Esc</kbd> to smoothly stop/fade out; double-tap <kbd>Esc</kbd> for immediate hard blackout.</li>
  <li>Open the Web Remote URL shown in the bottom-right status bar (default port <code>7777</code>) on any phone, tablet, or browser on the same LAN.</li>
</ol>
<div class="tip"><b>Tip:</b> Press <kbd>F1</kbd> anytime to open this Help dialog. You can leave it open alongside the main booth window while you work.</div>
""",
    },
    {
        "id": "transport",
        "title": "Transport & Safety",
        "keywords": "go stop panic blackout esc spacebar armed text input audition show lock grand master artnet led",
        "html": """
<h1>Transport &amp; Safety</h1>
<ul>
  <li><b>GO [<kbd>Space</kbd>]</b> — Fires the current standby cue. Includes a configurable debounce countdown (<b>go_debounce_ms</b>) to prevent accidental double-triggers.</li>
  <li><b>STOP [<kbd>Esc</kbd>]</b> — Smoothly fades out active cues using the show's panic fade time. <b>Double-tap <kbd>Esc</kbd></b> follows the <b>Double-Esc Lights</b> setting in <b>File → Show Settings…</b> (<b>Ignore Lights</b> by default, or <b>Blackout Lights</b>).</li>
  <li><b>Audition</b> — Runs cues locally for previewing without sending live stage output.</li>
  <li><b>Blackout [<kbd>Ctrl+B</kbd>]</b> — Toggles live stage blackout.</li>
  <li><b>Show Lock [<kbd>Ctrl+L</kbd>]</b> — Locks editing so accidental clicks or drags cannot alter your show during a live performance.</li>
</ul>
<h2>Status Indicators</h2>
<ul>
  <li><b>SPACEBAR ARMED</b> (green) — <kbd>Space</kbd> fires GO.</li>
  <li><b>TEXT INPUT</b> (amber) — A text field has focus so typing spaces won't accidentally fire a cue. Hover for hint; press <kbd>Esc</kbd> to exit text input and re-arm Spacebar.</li>
  <li><b>● 40Hz Art-Net (count)</b> — Fixed-width packet counter showing active Art-Net transmission.</li>
  <li><b>Joystick status pill</b> (bottom status bar) — Shows <code>Joystick: Disarmed</code>, <code>● Spot Armed (Cue)</code>, or <code>● OVERRIDE: …</code>. Click it to jump straight to <b>Lighting → Joystick</b>.</li>
</ul>
<h2>Exit Dialog</h2>
<p>Closing QCue opens a combined <b>Exit QCue</b> dialog with unsaved-changes actions plus an optional <b>Zero out all lights</b> checkbox and <b>Keep Pan/Tilt positions</b> toggle.</p>
""",
    },
    {
        "id": "cuelist",
        "title": "Cue List & Basics",
        "keywords": "cue list basics pre wait duration post wait follow auto continue hotkey color notes multi select batch edit",
        "html": """
<h1>Cue List &amp; Basics</h1>
<ul>
  <li><b>Cue # &amp; Auto-#</b> — Toggle <b>Auto-#</b> to automatically number cues. Use <code>Start</code>, <code>Stop</code>, <code>Load</code>, <code>Goto</code>, <code>Wait</code>, <code>Memo</code>, and <code>OSC</code> cues to build automation.</li>
  <li><b>Timing</b> — Set <b>Pre-Wait</b> (delay before start), <b>Duration</b> (fade or cue length), and <b>Post-Wait</b> (delay before follow triggers).</li>
  <li><b>Follow Mode</b> — Cycle with <kbd>C</kbd>: <code>none</code> (wait for GO), <code>auto_continue</code> (trigger next cue immediately when this cue starts), or <code>auto_follow</code> (trigger next cue after this cue completes).</li>
  <li><b>Hotkeys</b> — Assign a single-key trigger to any cue; hotkey cues stay preloaded for instant playback.</li>
  <li><b>Row Colors</b> — Right-click a cue to set a custom cuelist row color (cards inherit the linked cue's color).</li>
  <li><b>Batch Editing</b> — Select multiple cues to edit shared Basics fields (timing, follow mode, colors) in one step.</li>
</ul>
""",
    },
    {
        "id": "audio",
        "title": "Audio Cues & DSP",
        "keywords": "audio wasapi sounddevice waveform eq compressor delay hpf lpf pan speed pitch loop devamp slice gain fade",
        "html": """
<h1>Audio Cues &amp; DSP</h1>
<p>On Windows, QCue uses a native <b>WASAPI</b> backend (<code>sounddevice</code>) with FFmpeg PCM decoding and an in-memory cache for instant repeat triggers and sample-accurate seeks. If <code>sounddevice</code> is unavailable, it falls back automatically to <code>QtMultimedia</code>.</p>
<ul>
  <li><b>Waveform &amp; Trim</b> — Drag start/end markers to trim non-destructively. New dropped audio files inherit <b>Default Audio Gain</b>, <b>Fade In</b>, <b>Fade Out</b>, and <b>Follow Mode</b> from Show Settings.</li>
  <li><b>Looping &amp; Devamp Slices</b> — Add slice markers and loop regions. Firing a <b>Devamp</b> cue exits the current loop cleanly at the next slice boundary.</li>
  <li><b>Speed &amp; Pitch</b> — Adjust playback rate with optional pitch preservation.</li>
  <li><b>Real-Time DSP</b> — Built-in peaking EQ bands, HPF/LPF filters, compressor, delay/echo, constant-power stereo pan, and soft-clip safety limiting.</li>
</ul>
""",
    },
    {
        "id": "video",
        "title": "Video, Image, Text & Mapping",
        "keywords": "video image text projection mapping surface warp mesh test pattern transform vignette filter transcode h264 nvenc qsv amf",
        "html": """
<h1>Video, Image, Text &amp; Projection Mapping</h1>
<p>Video decoding uses native <b>Qt Multimedia</b> (<code>QMediaPlayer</code> + <code>QVideoSink</code>) feeding QCue's OpenGL Stage Output &amp; Preview windows without requiring GStreamer.</p>
<ul>
  <li><b>Cue / Transform / Filters Sub-Tabs</b> — Position, scale, rotate, blend modes, per-cue bypass toggle, vignette masking, and global or per-cue color filters (B&amp;W, Sepia, Invert, Colorize).</li>
  <li><b>Projection Mapping</b> — Select or rename surfaces inline, pick an output display and Fullscreen/Windowed mode, and drag mesh vertices on the zoomable canvas (fine X/Y nudge and Reset included).</li>
  <li><b>Test Pattern</b> — Toggle <b>Test Pattern</b> from the desktop app or Web Remote to align physical projectors.</li>
  <li><b>Hardware Transcoding</b> — Modern codecs (H.265/HEVC, VP9, AV1) are supported natively; incompatible files can be transcoded with automatic probing for <code>h264_nvenc</code>, <code>h264_qsv</code>, or <code>h264_amf</code> (falling back to <code>libx264</code>).</li>
</ul>
""",
    },
    {
        "id": "fade",
        "title": "Fade & Devamp Cues",
        "keywords": "fade devamp opacity volume db stop target curve s_curve linear",
        "html": """
<h1>Fade &amp; Devamp Cues</h1>
<ul>
  <li><b>Fade Cue</b> — Target an existing Audio, Video, Image, or Text cue and adjust the desired target levels directly inside the <b>Audio</b> or <b>Video</b> inspector tabs.</li>
  <li><b>Stop Target When Fade Completes</b> — Toggle this option inside the <b>Basics</b> tab to automatically stop the target cue after the fade finishes.</li>
  <li><b>Defaults</b> — Configure default fade duration, curve, target audio dB, video opacity, and stop-on-complete in <b>File → Show Settings…</b>.</li>
  <li><b>Devamp Cue</b> — Exits a looping audio cue cleanly at the next slice boundary (and optionally advances to the next cue).</li>
</ul>
""",
    },
    {
        "id": "lighting",
        "title": "Lighting & Art-Net DMX",
        "keywords": "lighting artnet dmx universe 32767 patch fixture profile auto address batch locate grand master stage pad home invert match color",
        "html": """
<h1>Lighting &amp; Art-Net DMX (40 Hz)</h1>
<h2>Patching &amp; Profiles</h2>
<ul>
  <li><b>29 Built-In Fixture Profiles</b> (<code>fixtures/profiles.json</code>) plus custom profiles via <b>Edit Profile</b> or <b>double-clicking a fixture's Profile cell</b> in the Patch Fixtures table.</li>
  <li><b>Searchable Profile Picker</b> — Type to filter; recently used profiles appear at the top under <i>── Recently Used ──</i>. Use <b>Save as New Profile</b> inside the Profile Editor to duplicate with a unique ID.</li>
  <li><b>Full Art-Net 4 Universe Range</b> — Universes span <b><code>0–32767</code></b> (32,768 universes) in both the patch spinbox and inline table editor.</li>
  <li><b>Smart Auto-Addressing &amp; Batch Patch</b> — Automatically finds the first free contiguous DMX address block and patches <code>×1</code>–<code>×64</code> fixtures at once. Press <kbd>Enter</kbd> in <b>Fixture Label</b> to add immediately.</li>
  <li><b>Patch Import/Export</b> — Use <i>Load patch from show:</i> on new shows, or export/import CSV/JSON backups.</li>
</ul>
<h2>Live Control &amp; Recording</h2>
<ul>
  <li><b>HSV Color Wheel &amp; Favorites</b> — Click any of the 21 (3×7) favorite slots to save/recall colors; right-click a favorite to clear or <b>Add to Joystick Mapping</b>.</li>
  <li><b>2D Stage Pad (16-bit Pan/Tilt) &amp; Position Palettes</b> — Editable <code>0–65535</code> fields (step <code>50</code>), fixed-width <b>Home</b> (save Home), <b>Reset</b> (jump to saved Home), and <b>Invert H / V</b> toggles. The 4-column scrollable blue preset grid stores <b>per-fixture coordinates</b> so selecting a mover group recalls every fixture's own position simultaneously. Preset borders glow <b>green</b> when saved for the selected fixture(s) and <b>amber</b> when not yet updated—clicking an amber preset auto-saves that fixture's current position on the first click (undoable with <kbd>Ctrl+Z</kbd>).</li>
  <li><b>Match Color Toggle</b> — Next to <b>● Record Cue</b> (ON by default). Mirrors the color wheel onto newly recorded Light Cues' cuelist row color.</li>
  <li><b>Locate &amp; Grand Master</b> — <b>Locate</b> highlights selected fixtures at full; <b>Grand Master</b> scales total output (fixed-width label prevents jitter).</li>
  <li><b>Cue Transitions</b> — Firing a Light or Chase cue automatically clears stale manual live overrides so cuelist transitions play back cleanly.</li>
</ul>
""",
    },
    {
        "id": "special_lx",
        "title": "Special LX Overlays",
        "keywords": "special lx overlay toggle house lights spotlight persist blackout panic stop hotkey card web remote osc midi active cues",
        "html": """
<h1>Special LX Overlays</h1>
<p><b>Special LX</b> cues are independent, latching lighting overlays ideal for house lights, work lights, or a solo spotlight that you want to toggle on top of your main show without disturbing the current Light Cue.</p>
<ul>
  <li><b>Create / Update</b> — In <b>Lighting</b>, select fixtures (in <b>Patch Fixtures</b> or <b>Fixture Groups</b>) or a group (in <b>Groups</b>), dial in their values, and right-click to choose <b>Create Special LX…</b> or <b>Add to Special LX ▸</b>. Updating an active Special applies live immediately.</li>
  <li><b>Specials Inspector Tab</b> — Displays a centered card with editable <b>Name</b>, <b>Duration (ms)</b> (used for both fade-in and fade-out), inline <b>Hotkey</b>, and a <b>State</b> toggle button (<code>● ON</code> / <code>OFF</code>). Right-click a row to <b>Toggle ON / OFF</b>, <b>Add to Cards</b>, <b>Set Hotkey…</b>, <b>Set Color…</b>, or <b>Remove Special</b>.</li>
  <li><b>Layering &amp; Safety</b> — Special LX cues are not triggered by <b>GO [<kbd>Space</kbd>]</b>, persist across normal Light Cues, and ignore <b>Stop [<kbd>Esc</kbd>]</b>, <b>Panic</b>, <b>Blackout [<kbd>Ctrl+B</kbd>]</b>, and <b>Grand Master</b>. Multiple Specials run independently; overlapping fixtures use <b>LTP (last-triggered wins)</b> and fade back to any other active Special before returning to the underlying Light Cue.</li>
  <li><b>Active Cues Override</b> — Active Specials appear in <b>Active / Running Cues</b> as <code>★ &lt;name&gt; [SPL]</code> with a <code>×</code> button to toggle them off manually.</li>
  <li><b>Cards, Web Remote &amp; External Control</b> — Assign Specials to <b>Cards</b> (desktop and Web Remote show a lit <code>★ ON</code> indicator), trigger via assigned <b>hotkeys</b>, <b>MIDI</b>, or <b>OSC</b> (<code>/special/&lt;name_or_index&gt;</code> with optional <code>/toggle</code>, <code>/on</code>, or <code>/off</code>).</li>
</ul>
""",
    },
    {
        "id": "chases",
        "title": "Chases & Effects",
        "keywords": "chase effect step loop crossfade preview preset duration curve",
        "html": """
<h1>Chases &amp; Effects</h1>
<ul>
  <li><b>Chase Library</b> — Create reusable <code>ChasePreset</code> entries saved with the show (<code>+ New</code>, <code>- Del</code>, <code>Target:</code> selector, and <code>Default</code> pin toggle).</li>
  <li><b>Step Builder</b> — Edit per-step fixture states, step duration (<code>0–60000 ms</code>), crossfade time, and curve.</li>
  <li><b>Quick Capture</b> — Use <b>+ Chase Step</b> from the main Lighting controls to append the current look directly to the active/pinned chase.</li>
  <li><b>Live Preview</b> — Click <b>▶ Preview Chase</b> / <b>■ Stop Chase</b> to test timing before recording.</li>
</ul>
""",
    },
    {
        "id": "joystick",
        "title": "Followspot / Joystick",
        "keywords": "joystick followspot gamepad xbox dualsense ps5 ps4 sdl2 pygame hot strobe override arm trigger hold fade slider extract",
        "html": """
<h1>Followspot / Joystick Control</h1>
<p>Located at <b>Lighting → Joystick</b>. Supports USB/Bluetooth gamepads via <code>pygame-ce</code> (SDL2) and remote touch/HTML5 gamepads via Web Remote.</p>
<h2>Slots &amp; Profiles</h2>
<ul>
  <li>Create one or more Followspot slots, each assigned to a fixture or group and an input source: <b>Unassigned</b>, <b>Web Remote Only</b>, or a connected local controller.</li>
  <li>Built-in profiles (<code>Xbox Standard Followspot</code>, <code>PS5 DualSense / PS4 Spot</code>, <code>Dual-Followspot Minimal</code>, and <code>Web Remote (Touch + 8 Buttons)</code>) apply immediately when selected — no separate Apply button. Hardware profiles <b>only premap Override</b>; all other buttons and newly added/learned rows default to <b>— None —</b>.</li>
  <li>Selecting <b>Web Remote (Touch + 8 Buttons)</b> auto-selects <b>Web Remote</b> as the controller and displays numbered buttons (<code>1</code>, <code>2</code>, <code>3</code>…) in the <b>Input</b> column with a per-row <b>Color</b> picker swatch (left-click to pick, right-click to clear). Click <b>+ Add Mapping</b> to add more numbered buttons.</li>
</ul>
<h2>Cue Arming vs. Manual Override</h2>
<ul>
  <li><b>Joystick Toggle (Lighting Inspector)</b> — Per-cue toggle saved on each Light Cue. When a cue with Joystick ON triggers, Followspot tracking arms automatically; off-cues disarm after their fade duration finishes.</li>
  <li><b>Override (Sticky Lock)</b> — Locks manual Joystick control regardless of cues. Click the status bar pill to jump directly to the Joystick tab.</li>
</ul>
<h2>Button Mapping &amp; Timed Fades</h2>
<ul>
  <li><b>Click Any DMX Slider Label</b> — Extracts that parameter and its current value directly into the Joystick Mapping table. Picking <b>Dimmer</b> or an additive color channel from the Parameter dropdown defaults its value to <code>255</code>.</li>
  <li><b>Value vs. Slider Mode</b> — <i>Value</i> snaps/fades to a saved DMX value; <i>Slider</i> latches and rides the live UI slider or analog axis.</li>
  <li><b>Toggle / Hold / Trigger + Time</b> — Click the <b>Press</b> column button to cycle between <i>Toggle</i> (default — press again to restore previous/cue value), <i>Hold</i> (active only while held, restores on release), and <i>Trigger</i> (one-shot). Fade time (<code>0.00–30.00 s</code>) runs locked to the 40 Hz Art-Net clock for smooth fades.</li>
  <li><b>Hot Strobe &amp; Modifiers</b> — Configure momentary/toggle Hot Strobe (automatically restores prior dimmer/color on release), Fine (<code>0.25x</code>), Boost (<code>2x</code>), Park, and Home.</li>
</ul>
""",
    },
    {
        "id": "groups",
        "title": "Groups (Cuelist & Fixtures)",
        "keywords": "group timeline playlist fixture group membership checkable",
        "html": """
<h1>Groups</h1>
<h2>Cuelist Groups</h2>
<ul>
  <li>Select multiple cues and press <kbd>Ctrl+G</kbd> (or use <b>Group Sel</b>) to wrap them in a <b>Timeline</b> group (starts all children together) or <b>Playlist</b> group (plays sequentially).</li>
  <li>Groups collapse/expand cleanly in both the desktop cue list and the Web Remote.</li>
</ul>
<h2>Fixture Groups</h2>
<ul>
  <li>Located under <b>Lighting → Fixture Groups</b>. Create, rename, or delete groups on the left.</li>
  <li>The streamlined <b>Membership</b> panel shows <code>Membership — '&lt;name&gt;' (&lt;count&gt;):</code> with checkable rows formatted as <code>&lt;label&gt; (Ch &lt;n&gt; • U&lt;uni&gt;.&lt;addr&gt; • &lt;profile&gt;[, &lt;fp&gt;ch])</code>.</li>
  <li>Check/uncheck boxes to toggle group membership; click a row to select and edit that fixture individually.</li>
</ul>
""",
    },
    {
        "id": "cards",
        "title": "Cards Inspector",
        "keywords": "cards grid button busking add to card clear all color inherit edit mode drag",
        "html": """
<h1>Cards Inspector</h1>
<ul>
  <li>Responsive button grid up to <b>8×6</b> for fast busking and live playback.</li>
  <li>Right-click any cue (or multi-selection) in the cuelist and choose <b>Add to Card(s)</b> — empty slots auto-fill and unnumbered cues auto-number (<code>C1</code>, <code>C2</code>, …).</li>
  <li><b>Color Inheritance</b> — Cards automatically inherit their linked cue's <code>row_color</code> for <b>all cue types</b> (both right-click Add and manual Assign).</li>
  <li>Toggle <b>Edit Mode</b> to drag-and-drop cards or assign cues manually. Use <b>Clear All</b> (with confirmation) to reset the grid; undo/redo is supported.</li>
</ul>
""",
    },
    {
        "id": "osc_midi",
        "title": "OSC & MIDI",
        "keywords": "osc midi trigger console preset wildcard argument patch port",
        "html": """
<h1>OSC &amp; MIDI</h1>
<ul>
  <li><b>OSC Console Library</b> — Includes <b>21 mainstream console &amp; VJ presets</b> (<code>core/osc_profiles.json</code>) with wildcard matching, discrete preset dropdowns, and a live dB/% argument slider.</li>
  <li><b>OSC Patches</b> — Define named host/port destinations in the <b>OSC</b> inspector tab and trigger them via OSC cues.</li>
  <li><b>MIDI</b> — Trigger cues externally over MIDI note/control messages alongside OSC commands.</li>
</ul>
""",
    },
    {
        "id": "web_remote",
        "title": "Web Remote",
        "keywords": "web remote browser phone tablet port 7777 drag reorder collapse mapping joystick html5 gamepad dark mode persist pin auth user access log custom buttons invert",
        "html": """
<h1>Web Remote (Default Port 7777)</h1>
<p>Open the clickable URL in the bottom-right status bar on any device on the same LAN (click to copy, or change the port directly in the status bar spinbox).</p>
<ul>
  <li><b>6 Collapsible &amp; Draggable Panels</b> — <b>Transport</b> (GO/Pause/Stop), <b>Selected Cue</b> (performer-friendly large view of the currently selected/standby cue with <code>Q#</code> &amp; name on the same row, smaller type badge, notes, row-color accent, and <b>⛶ Full Screen</b> takeover), <b>Cue List</b>, <b>Cards</b>, <b>Mapping</b>, and <b>Followspot / Joystick</b>.</li>
  <li><b>Layout Persistence</b> — Click the header bar to collapse/expand any panel, or drag the <b><code>⋮⋮</code></b> handle on the left to reorder. Order and expanded state persist across restarts via <code>QSettings</code>.</li>
  <li><b>Mapping Panel</b> — Toggle <b>Test Pattern</b>, select surfaces, zoom (<code>12%–800%</code>), pan, drag vertices (<code>[-3.0, 4.0]</code> range), and nudge X/Y coordinates remotely.</li>
  <li><b>Followspot / Joystick Panel</b> — Touch XY pad (Relative/Absolute), two-way synced <b>Inv H / Inv V</b> toggles, browser-supported controller via <b>HTML5 Gamepad API</b>, Override lock, Hold Strobe, Fine/Fast/Park, Dimmer (fast-polled during fades), Zoom, Color &amp; Gobo chips, and a <b>2×4 custom button card</b> right next to the joystick (auto-resizes inside that space when more buttons are added, shows chosen colors, and highlights with a green border when active/toggled on).</li>
  <li><b>Remote Security &amp; Access Log (Remote Tab)</b> — Optional PIN-protected login (<code>HttpOnly; SameSite=Strict</code> session cookies, constant-time PIN check, same-origin CSRF guard), per-user PIN Manager, and a live 500-entry Access Log showing who triggered cues/commands and when.</li>
</ul>
<div class="warn"><b>Tip:</b> Avoid running two instances of the app or leaving stale pre-restart browser tabs open — a second instance can overwrite saved Web Remote layout settings on exit.</div>
""",
    },
    {
        "id": "settings",
        "title": "Show Settings & Defaults",
        "keywords": "settings defaults save cancel artnet target ip fade duration light audio gain follow chase",
        "html": """
<h1>Show Settings &amp; Defaults</h1>
<p>Open <b>File → Show Settings…</b> to configure global show settings. Clicking <b>Save</b> applies all changes immediately and closes the dialog (there is no separate Apply button).</p>
<ul>
  <li><b>Network &amp; Art-Net</b> — Art-Net interface IP, subnet mask, Universe 0 target IP, and Web Remote port.</li>
  <li><b>Default Light Fade</b> — Sets <b>both</b> <code>fade_time_ms</code> and <code>duration_ms</code> on newly added and recorded Light Cues.</li>
  <li><b>Default Audio Values</b> — Gain (dB), Fade In (ms), and Fade Out (ms) apply to both <b>+ Add Cue</b> and dropped audio files.</li>
  <li><b>Default Fade Cue Values</b> — Duration, curve, target audio dB, video opacity, and stop-target-on-complete.</li>
  <li><b>Per-Type Follow Mode</b> — Set default follow behavior independently for every cue type, including <code>chase</code>, plus fallback follow mode for dropped Audio, Image, and Video cues.</li>
  <li><b>Presentation Clicker &amp; Navigation Hotkeys</b> — Configure optional global <b>GO Hotkey</b>, <b>STOP Hotkey</b>, <b>Previous Cue Key (Up)</b>, and <b>Next Cue Key (Down)</b> bindings for wireless clickers or foot pedals.</li>
</ul>
""",
    },
    {
        "id": "shortcuts",
        "title": "Keyboard Shortcuts",
        "keywords": "keyboard shortcut hotkey keybinding f1 f11 space esc ctrl",
        "html": """
<h1>Keyboard Shortcuts</h1>
<table>
  <tr><th>Shortcut</th><th>Action</th></tr>
  <tr><td><kbd>F1</kbd></td><td>Open Help / User Guide</td></tr>
  <tr><td><kbd>Space</kbd></td><td>GO (fire standby cue)</td></tr>
  <tr><td><kbd>Esc</kbd></td><td>Panic fade out (double-tap: Ignore Lights by default, or Blackout Lights)</td></tr>
  <tr><td><kbd>L</kbd></td><td>Load selected cue</td></tr>
  <tr><td><kbd>P</kbd></td><td>Pause / Resume selected cue</td></tr>
  <tr><td><kbd>S</kbd></td><td>Stop selected cue</td></tr>
  <tr><td><kbd>V</kbd></td><td>Preview selected cue</td></tr>
  <tr><td><kbd>C</kbd></td><td>Cycle Follow Mode</td></tr>
  <tr><td><kbd>G</kbd> / <kbd>Ctrl+F</kbd></td><td>Jump to cue</td></tr>
  <tr><td><kbd>Ctrl+S</kbd></td><td>Save show</td></tr>
  <tr><td><kbd>Ctrl+Z</kbd> / <kbd>Ctrl+Y</kbd></td><td>Undo / Redo</td></tr>
  <tr><td><kbd>Ctrl+G</kbd></td><td>Group selected cues (Timeline)</td></tr>
  <tr><td><kbd>Ctrl+B</kbd></td><td>Toggle Blackout</td></tr>
  <tr><td><kbd>Ctrl+L</kbd></td><td>Toggle Show Lock</td></tr>
  <tr><td><kbd>Ctrl+O</kbd> / <kbd>F11</kbd></td><td>Toggle Stage Output window</td></tr>
</table>
""",
    },
    {
        "id": "compat",
        "title": ".cueshow Compatibility & Tips",
        "keywords": "cueshow compatibility qcue lx mac export bundle backup troubleshooting ffmpeg license gpl",
        "html": """
<h1>.cueshow Compatibility &amp; Troubleshooting</h1>
<ul>
  <li><b>QCue ↔ QCue LX Compatibility</b> — Both editions share the same <code>.cueshow</code> v1.0 format. Opening a full QCue show inside <b>QCue LX</b> safely omits non-lighting cues (audio, video, image, text, fade, devamp); opening an LX show in full QCue loads everything intact.</li>
  <li><b>Portable Show Bundles</b> — Use <b>File → Export Show Bundle (.zip)…</b> to package your show file and referenced media for moving between computers.</li>
  <li><b>FFmpeg</b> — Bundled automatically in release builds (<code>ffmpeg.exe</code> + <code>ffprobe.exe</code>) for WASAPI audio decoding, waveforms, and video transcoding.</li>
  <li><b>License</b> — GNU General Public License v3.0 (<code>GPL-3.0-or-later</code>). See <code>LICENSE</code> or <code>gnu.org/licenses/gpl-3.0.html</code>.</li>
</ul>
""",
    },
]


def _plain_text(markup: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", markup)).strip()


def _highlight_html(body_html: str, query: str) -> str:
    q = query.strip()
    if not q:
        return body_html
    pattern = re.compile(re.escape(q), re.IGNORECASE)
    # Highlight only inside text nodes (outside <...> tags)
    parts = re.split(r"(<[^>]+>)", body_html)
    for i, part in enumerate(parts):
        if not part.startswith("<"):
            parts[i] = pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", part)
    return "".join(parts)


class HelpDialog(QDialog):
    """Non-modal, searchable offline Help / User Guide dialog."""

    def __init__(self, parent: QWidget | None = None, app_name: str = APP_NAME, topics: list[dict[str, Any]] | None = None) -> None:
        super().__init__(parent)
        self._app_name = app_name
        self._topics = list(topics if topics is not None else HELP_TOPICS)
        self._indexed = [
            (
                t,
                f"{t['title']} {t.get('keywords', '')} {_plain_text(t['html'])}".lower(),
            )
            for t in self._topics
        ]
        self.setWindowTitle(f"{app_name} — User Guide")
        self.resize(920, 620)
        self.setMinimumSize(680, 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        search_row = QHBoxLayout()
        search_lbl = QLabel("Search:")
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search help topics (e.g., Art-Net, joystick, universe, hotkey, fade)...")
        self.search_edit.setClearButtonEnabled(True)
        self.match_lbl = QLabel(f"{len(self._topics)} topics")
        self.match_lbl.setStyleSheet("color: #9AA6A0; font-size: 11px; padding-left: 4px;")
        search_row.addWidget(search_lbl)
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.match_lbl)
        root.addLayout(search_row)

        splitter = QSplitter(Qt.Horizontal)
        self.topic_list = QListWidget()
        self.topic_list.setMinimumWidth(200)
        self.topic_list.setMaximumWidth(280)
        self.topic_list.setStyleSheet(
            "QListWidget { background-color: #141A16; border: 1px solid #2A352E; border-radius: 4px; }"
            "QListWidget::item { padding: 7px 10px; }"
            "QListWidget::item:selected { background-color: #1E5631; color: #E8F8ED; font-weight: 700; }"
        )
        splitter.addWidget(self.topic_list)

        self.viewer = QTextBrowser()
        self.viewer.setOpenExternalLinks(True)
        self.viewer.setStyleSheet(
            "QTextBrowser { background-color: #101512; border: 1px solid #2A352E; border-radius: 4px; padding: 6px; }"
        )
        splitter.addWidget(self.viewer)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([230, 670])
        root.addWidget(splitter, 1)

        btn_row = QHBoxLayout()
        hint = QLabel("Tip: Press F1 anywhere in the app to open this guide.")
        hint.setStyleSheet("color: #7D8B83; font-size: 11px;")
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(hint)
        btn_row.addStretch(1)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

        self.search_edit.textChanged.connect(self._apply_filter)
        self.topic_list.currentRowChanged.connect(self._render_current_topic)

        self._apply_filter("")

    def focus_search(self) -> None:
        self.search_edit.setFocus(Qt.ShortcutFocusReason)
        self.search_edit.selectAll()

    def _apply_filter(self, query: str) -> None:
        q = query.strip().lower()
        terms = [t for t in q.split() if t]
        prev_item = self.topic_list.currentItem()
        prev_id = prev_item.data(Qt.UserRole)["id"] if prev_item is not None else None

        self.topic_list.blockSignals(True)
        self.topic_list.clear()
        matched_topics = [
            topic
            for topic, haystack in self._indexed
            if all(term in haystack for term in terms)
        ]
        target_row = 0
        for idx, topic in enumerate(matched_topics):
            item = QListWidgetItem(topic["title"])
            item.setData(Qt.UserRole, topic)
            self.topic_list.addItem(item)
            if topic["id"] == prev_id:
                target_row = idx
        self.topic_list.blockSignals(False)

        count = len(matched_topics)
        if terms:
            self.match_lbl.setText(f"{count} match{'es' if count != 1 else ''}")
        else:
            self.match_lbl.setText(f"{count} topics")

        if count > 0:
            self.topic_list.setCurrentRow(target_row)
            self._render_current_topic(target_row)
        else:
            safe_q = html.escape(query.strip())
            self.viewer.setHtml(
                f"<html><head>{_CSS}</head><body>"
                f"<h1>No matching topics</h1>"
                f"<p>No help topics matched <code>{safe_q}</code>. Try a shorter keyword like "
                f"<code>Art-Net</code>, <code>joystick</code>, <code>universe</code>, or <code>hotkey</code>.</p>"
                f"</body></html>"
            )

    def _render_current_topic(self, row: int) -> None:
        item = self.topic_list.item(row)
        if item is None:
            return
        topic = item.data(Qt.UserRole)
        body = topic["html"]
        q = self.search_edit.text().strip()
        if q:
            for term in sorted({t for t in q.split() if len(t) >= 2}, key=len, reverse=True):
                body = _highlight_html(body, term)
        self.viewer.setHtml(f"<html><head>{_CSS}</head><body>{body}</body></html>")
