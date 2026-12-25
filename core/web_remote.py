"""Zero-dependency local-network Web Remote HTTP server for QCue."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from core.engine import CueEngine
from core.show_model import CueState, GroupCue, default_control_points, effective_cue_duration_ms


def get_local_ip() -> str:
    """Return the machine's primary LAN IPv4 address (best effort)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return str(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        return "127.0.0.1"


_INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<meta name="color-scheme" content="dark">
<title>QCue Web Remote</title>
<style>
  :root {
    --bg: #14171c;
    --panel: #1d222a;
    --border: #2e3642;
    --text: #e8eef8;
    --muted: #8b95a5;
    --go: #1f8a4c;
    --go-hover: #26a35a;
    --stop: #b83232;
    --stop-hover: #d13d3d;
    --pause: #c4841d;
    --pause-hover: #db9627;
    --standby: #263b5e;
    --running: #1b4d32;
    --paused: #4f3a15;
    --accent: #5b8cff;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    flex-direction: column;
    height: 100dvh;
    overflow: hidden;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 10px 14px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  header h1 {
    margin: 0;
    font-size: 16px;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .status-dot {
    width: 9px; height: 9px; border-radius: 50%;
    background: #3fb950; flex-shrink: 0;
  }
  .status-dot.weak { background: #e3a230; }
  .status-dot.offline { background: #f85149; }

  .transport {
    display: grid;
    grid-template-columns: 1.4fr 1fr 1fr;
    gap: 8px;
    padding: 10px 12px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .btn {
    border: none;
    border-radius: 8px;
    color: #fff;
    font-size: 15px;
    font-weight: 700;
    padding: 14px 10px;
    cursor: pointer;
    letter-spacing: 0.3px;
  }
  .btn:active { transform: scale(0.98); }
  .btn-go { background: var(--go); }
  .btn-go:hover { background: var(--go-hover); }
  .btn-pause { background: var(--pause); }
  .btn-pause:hover { background: var(--pause-hover); }
  .btn-stop { background: var(--stop); }
  .btn-stop:hover { background: var(--stop-hover); }

  main {
    flex: 1;
    overflow-y: auto;
    padding: 10px 12px 24px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .section {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    overflow: hidden;
    flex-shrink: 0;
  }
  .section-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 6px 14px;
    font-size: 14px;
    font-weight: 600;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.5px;
    cursor: pointer;
    user-select: none;
    border-bottom: 1px solid var(--border);
    min-height: 36px;
  }
  .section-header.collapsed { border-bottom: none; }
  .section-header-left {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
  }
  .panel-drag {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 30px;
    border-radius: 5px;
    color: #8b95a5;
    cursor: grab;
    touch-action: none;
    user-select: none;
    flex-shrink: 0;
    font-size: 16px;
    letter-spacing: -1px;
  }
  .panel-drag:hover { background: #262e3a; color: #e8eef8; }
  .panel-drag:active { cursor: grabbing; color: var(--accent); }
  .section.dragging {
    opacity: 0.92;
    border-color: var(--accent);
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.55);
    position: relative;
    z-index: 20;
  }
  .section-arrow {
    font-size: 26px;
    line-height: 1;
    color: #c7d4ea;
    padding: 0 4px;
    flex-shrink: 0;
  }
  .section-body.hidden { display: none; }

  .cards-grid {
    display: grid;
    gap: 8px;
    padding: 10px;
  }
  .card-btn {
    width: 100%;
    min-height: 58px;
    max-height: 110px;
    aspect-ratio: 4 / 3;
    padding: 6px 8px;
    border-radius: 6px;
    border: 1px solid #4c6ea8;
    background: #2c3545;
    color: var(--text);
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    display: flex;
    align-items: center;
    justify-content: center;
    text-align: center;
    overflow: hidden;
    line-height: 1.15;
  }
  .card-label {
    display: block;
    width: 100%;
    max-height: 100%;
    white-space: pre-line;
    overflow-wrap: anywhere;
    word-break: break-word;
  }
  .card-btn.empty {
    background: #1a1e24;
    border: 1px dashed #3a414c;
    color: #5d6673;
    cursor: default;
  }
  .card-btn.running { background: var(--running); border-color: #3fb950; }
  .card-btn.paused { background: var(--paused); border-color: #e3a230; }
  .card-btn.missing { background: #3a2626; border-color: #8c4646; color: #f0b0b0; }

  .cue-list {
    display: flex;
    flex-direction: column;
  }
  .cue-row {
    display: grid;
    grid-template-columns: 56px 1fr auto auto 28px;
    align-items: center;
    gap: 8px;
    padding: 5px 12px;
    border-bottom: 1px solid #262c36;
    cursor: pointer;
  }
  .cue-stop-x {
    width: 24px;
    height: 24px;
    border: none;
    border-radius: 4px;
    background: transparent;
    color: #b8c2d0;
    font-size: 16px;
    font-weight: 700;
    line-height: 1;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0;
  }
  .cue-stop-x:hover { background: #b83232; color: #fff; }
  .cue-stop-spacer { width: 24px; height: 24px; }
  .cue-row:last-child { border-bottom: none; }
  .cue-row.standby { background: var(--standby); border-left: 4px solid var(--accent); padding-left: 8px; }
  .cue-row.running { background: var(--running); }
  .cue-row.paused { background: var(--paused); }
  .cue-row.child { padding-left: 26px; border-left: 3px solid #3b5b6e; }
  .cue-row.child.standby { border-left: 4px solid var(--accent); padding-left: 25px; }
  .cue-row.group { background: #212732; }
  .group-toggle {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    margin-right: 6px;
    border: 1px solid #3c4656;
    border-radius: 6px;
    background: #181c24;
    color: #c7d4ea;
    font-size: 16px;
    cursor: pointer;
    flex-shrink: 0;
    padding: 0;
    touch-action: manipulation;
  }
  .group-toggle:hover { background: #2b3444; border-color: var(--accent); }
  .cue-name-wrap { display: flex; align-items: center; min-width: 0; }
  .cue-num { font-weight: 700; font-size: 14px; color: #c7d4ea; }
  .cue-name { font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .cue-time {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .cue-row.running .cue-time { color: #9be9a8; }
  .cue-row.paused .cue-time { color: #f2cc60; }
  .cue-badge {
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 10px;
    background: #2b323d;
    color: var(--muted);
    text-transform: uppercase;
  }
  .cue-row.running .cue-badge { background: #238636; color: #fff; }
  .cue-row.paused .cue-badge { background: #b57b1b; color: #fff; }
  .cue-row.standby .cue-badge { background: #385898; color: #fff; }
  .empty-msg { padding: 14px; text-align: center; color: var(--muted); font-size: 13px; }

  .offline-overlay {
    position: fixed;
    inset: 0;
    background: rgba(14, 17, 22, 0.9);
    backdrop-filter: blur(4px);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 9999;
    padding: 20px;
  }
  .offline-overlay.hidden { display: none; }
  .offline-card {
    max-width: 380px;
    width: 100%;
    background: var(--panel);
    border: 2px solid #d13d3d;
    border-radius: 12px;
    padding: 22px 20px;
    text-align: center;
    box-shadow: 0 12px 36px rgba(0, 0, 0, 0.55);
  }
  .offline-card h2 {
    margin: 0 0 8px;
    font-size: 18px;
    color: #ff8080;
  }
  .offline-card p {
    margin: 0 0 12px;
    font-size: 13px;
    line-height: 1.45;
    color: var(--muted);
  }
  .offline-meta {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    color: var(--text);
    background: #14171c;
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 10px;
    margin-bottom: 14px;
    word-break: break-all;
  }
  .btn-reconnect {
    width: 100%;
    background: #2f5fb8;
    padding: 11px 14px;
    font-size: 14px;
  }
  .btn-reconnect:hover { background: #3b71d6; }
  .btn:disabled, .card-btn:disabled { opacity: 0.45; cursor: not-allowed; }

  .mapping-controls {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    padding: 10px 10px 8px;
    border-bottom: 1px solid var(--border);
  }
  .mapping-select {
    flex: 1 1 140px;
    min-width: 120px;
    background: #14171c;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px 10px;
    font-size: 13px;
  }
  .btn-map {
    background: #2b323d;
    border: 1px solid var(--border);
    color: var(--text);
    padding: 8px 12px;
    font-size: 13px;
    font-weight: 600;
    border-radius: 6px;
    cursor: pointer;
  }
  .btn-map.active {
    background: var(--pause);
    border-color: #f2cc60;
    color: #fff;
  }
  .btn-map:disabled { opacity: 0.45; cursor: not-allowed; }
  .mapping-zoom-bar {
    display: flex;
    align-items: center;
    gap: 4px;
    margin-left: auto;
  }
  .btn-zoom {
    background: #14171c;
    border: 1px solid var(--border);
    color: var(--text);
    padding: 6px 10px;
    font-size: 13px;
    font-weight: 600;
    border-radius: 6px;
    cursor: pointer;
    min-width: 34px;
  }
  .btn-zoom:hover { background: #2b323d; }
  .btn-zoom:disabled { opacity: 0.45; cursor: not-allowed; }
  .mapping-stage-wrap {
    padding: 10px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .mapping-svg {
    width: 100%;
    aspect-ratio: 16 / 9;
    background: #0d1015;
    border: 1px solid var(--border);
    border-radius: 8px;
    touch-action: none;
    user-select: none;
    display: block;
  }
  .mapping-readout {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px;
    color: var(--muted);
    display: flex;
    justify-content: space-between;
    gap: 8px;
  }
  .map-dot-controls {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    padding-top: 2px;
    font-size: 12px;
  }
  .map-dot-lbl { color: #9be9a8; font-weight: 700; white-space: nowrap; }
  .map-axis-group {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .map-step-btn {
    width: 38px;
    height: 36px;
    border-radius: 6px;
    border: 1px solid #3c4656;
    background: #262c36;
    color: var(--text);
    font-size: 20px;
    font-weight: 700;
    line-height: 1;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 0;
    touch-action: manipulation;
  }
  .map-step-btn:active { background: #3b4658; }
  .map-dot-input {
    width: 72px;
    height: 36px;
    background: #14171c;
    color: var(--text);
    border: 1px solid #3c4656;
    border-radius: 6px;
    padding: 4px 5px;
    text-align: center;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
  }
</style>
</head>
<body>
  <div id="offlineOverlay" class="offline-overlay hidden" role="alertdialog" aria-modal="true">
    <div class="offline-card">
      <h2>Disconnected from QCue</h2>
      <p>QCue may be closed, the Web Remote port may have changed, or your device lost network connection. Triggers are blocked and will not queue while offline.</p>
      <div class="offline-meta" id="offlineMeta"></div>
      <button class="btn btn-reconnect" id="reconnectBtn">Reconnect Now</button>
    </div>
  </div>

  <header>
    <h1 id="showName">QCue Web Remote</h1>
    <div id="statusDot" class="status-dot" title="Connected"></div>
  </header>

  <div class="transport">
    <button class="btn btn-go" id="goBtn">GO [Space]</button>
    <button class="btn btn-pause" id="pauseBtn">Pause [P]</button>
    <button class="btn btn-stop" id="stopBtn">Stop [Esc]</button>
  </div>

  <main id="panelContainer">
    <!-- Cue List (default open) -->
    <section class="section" data-panel="cues">
      <div class="section-header" id="cueToggle">
        <span class="section-header-left">
          <span class="panel-drag" data-drag-panel="cues" title="Drag to reorder panel" aria-label="Reorder Cue List panel">⋮⋮</span>
          <span>Cue List</span>
        </span>
        <span class="section-arrow" id="cueArrow">▾</span>
      </div>
      <div class="section-body" id="cueBody">
        <div id="cueList" class="cue-list">
          <div class="empty-msg">Loading cues…</div>
        </div>
      </div>
    </section>

    <!-- Cards View (collapsible, starts collapsed) -->
    <section class="section" data-panel="cards">
      <div class="section-header collapsed" id="cardsToggle">
        <span class="section-header-left">
          <span class="panel-drag" data-drag-panel="cards" title="Drag to reorder panel" aria-label="Reorder Cards panel">⋮⋮</span>
          <span>Cards</span>
        </span>
        <span class="section-arrow" id="cardsArrow">▸</span>
      </div>
      <div class="section-body hidden" id="cardsBody">
        <div id="cardsGrid" class="cards-grid"></div>
      </div>
    </section>

    <!-- Mapping View (collapsible, starts collapsed) -->
    <section class="section" data-panel="mapping">
      <div class="section-header collapsed" id="mappingToggle">
        <span class="section-header-left">
          <span class="panel-drag" data-drag-panel="mapping" title="Drag to reorder panel" aria-label="Reorder Mapping panel">⋮⋮</span>
          <span>Mapping</span>
        </span>
        <span class="section-arrow" id="mappingArrow">▸</span>
      </div>
      <div class="section-body hidden" id="mappingBody">
        <div class="mapping-controls">
          <select id="surfaceSelect" class="mapping-select" aria-label="Projection Surface"></select>
          <button class="btn-map" id="testPatternBtn" type="button">Test Pattern: Off</button>
          <button class="btn-map" id="resetMeshBtn" type="button">Reset</button>
          <div class="mapping-zoom-bar" aria-label="Canvas Zoom">
            <button class="btn-zoom" id="mapZoomOutBtn" type="button" title="Zoom out">−</button>
            <button class="btn-zoom" id="mapZoomResetBtn" type="button" title="Reset zoom and pan">100%</button>
            <button class="btn-zoom" id="mapZoomInBtn" type="button" title="Zoom in">+</button>
          </div>
        </div>
        <div class="mapping-stage-wrap">
          <svg id="mappingSvg" class="mapping-svg" viewBox="-20 -15 440 255" role="application" aria-label="Projection Mapping Grid"></svg>
          <div class="map-dot-controls">
            <span class="map-dot-lbl" id="mapDotLbl">Dot R1C1</span>
            <span class="map-axis-group">
              <button class="map-step-btn" id="mapXDec" type="button" title="Nudge X left">−</button>
              <input class="map-dot-input" id="mapDotX" type="number" step="0.001" aria-label="Dot X">
              <button class="map-step-btn" id="mapXInc" type="button" title="Nudge X right">+</button>
            </span>
            <span class="map-axis-group">
              <button class="map-step-btn" id="mapYDec" type="button" title="Nudge Y up">−</button>
              <input class="map-dot-input" id="mapDotY" type="number" step="0.001" aria-label="Dot Y">
              <button class="map-step-btn" id="mapYInc" type="button" title="Nudge Y down">+</button>
            </span>
            <button class="btn-map" id="mapDotResetBtn" type="button">Reset Dot</button>
          </div>
          <div class="mapping-readout">
            <span id="mappingHint">Drag dots to warp • drag background to pan • pinch/wheel to zoom</span>
            <span id="mappingCoords"></span>
          </div>
        </div>
      </div>
    </section>
  </main>

<script>
const $ = id => document.getElementById(id);

let isConnected = false;
let actionInFlight = false;
let refreshInFlight = false;
let consecutiveFailures = 0;
let lastOkAt = 0;
const DISCONNECT_FAIL_THRESHOLD = 3;
const DISCONNECT_GRACE_MS = 2000;

function setWeakSignal(reason) {
  const dot = $('statusDot');
  dot.classList.remove('offline');
  dot.classList.add('weak');
  dot.title = `Weak signal — retrying${reason ? ' (' + reason + ')' : ''}`;
}

function setConnected(connected, reason) {
  isConnected = connected;
  const dot = $('statusDot');
  dot.classList.remove('weak');
  dot.classList.toggle('offline', !connected);
  dot.title = connected ? 'Connected' : 'Disconnected';
  $('offlineOverlay').classList.toggle('hidden', connected);
  $('goBtn').disabled = !connected;
  $('pauseBtn').disabled = !connected;
  $('stopBtn').disabled = !connected;
  const tpBtn = $('testPatternBtn');
  const rsBtn = $('resetMeshBtn');
  const surfSel = $('surfaceSelect');
  if (tpBtn) tpBtn.disabled = !connected;
  if (rsBtn) rsBtn.disabled = !connected;
  if (surfSel) surfSel.disabled = !connected;
  if (!connected) {
    $('offlineMeta').textContent = `${location.host}${reason ? ' — ' + reason : ''}`;
  }
}

function recordFailure(reason, forceImmediate = false) {
  consecutiveFailures += 1;
  const elapsed = lastOkAt ? (Date.now() - lastOkAt) : DISCONNECT_GRACE_MS;
  if (forceImmediate || (consecutiveFailures >= DISCONNECT_FAIL_THRESHOLD && elapsed >= DISCONNECT_GRACE_MS)) {
    setConnected(false, reason);
  } else {
    setWeakSignal(reason);
  }
}

const PANEL_META = {
  cues: { header: 'cueToggle', body: 'cueBody', arrow: 'cueArrow' },
  cards: { header: 'cardsToggle', body: 'cardsBody', arrow: 'cardsArrow' },
  mapping: { header: 'mappingToggle', body: 'mappingBody', arrow: 'mappingArrow' },
};
const DEFAULT_PANEL_ORDER = ['cues', 'cards', 'mapping'];
let currentLayout = {
  order: [...DEFAULT_PANEL_ORDER],
  expanded: { cues: true, cards: false, mapping: false },
};
let panelDrag = null; // { panelId, section, pointerId, startOrder }
let layoutDirtyUntil = 0;

function currentDomPanelOrder() {
  const mainEl = $('panelContainer');
  if (!mainEl) return [...DEFAULT_PANEL_ORDER];
  return Array.from(mainEl.querySelectorAll('section.section[data-panel]')).map(s => s.dataset.panel);
}

function setSectionExpanded(panelId, expanded, triggerOnExpand = true) {
  const meta = PANEL_META[panelId];
  if (!meta) return;
  const h = $(meta.header), b = $(meta.body), a = $(meta.arrow);
  if (!h || !b || !a) return;
  const hidden = !expanded;
  const wasHidden = b.classList.contains('hidden');
  b.classList.toggle('hidden', hidden);
  h.classList.toggle('collapsed', hidden);
  a.textContent = hidden ? '▸' : '▾';
  if (!hidden && wasHidden && triggerOnExpand) {
    if (panelId === 'cards') {
      document.querySelectorAll('#cardsGrid .card-btn').forEach(btn => {
        const lbl = btn.querySelector('.card-label');
        if (lbl) fitCardText(btn, lbl);
      });
    } else if (panelId === 'mapping' && lastState && lastState.mapping) {
      renderMapping(lastState.mapping);
    }
  }
}

function savePanelLayout(patch) {
  layoutDirtyUntil = Date.now() + 2000;
  if (patch.order) currentLayout.order = [...patch.order];
  if (patch.expanded) currentLayout.expanded = { ...currentLayout.expanded, ...patch.expanded };
  if (!isConnected) return;
  fetchWithTimeout('/api/layout', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  }, 2000).then(async (res) => {
    if (res.ok) {
      const data = await res.json();
      if (data && data.panel_layout) {
        currentLayout = {
          order: [...(data.panel_layout.order || DEFAULT_PANEL_ORDER)],
          expanded: { ...(data.panel_layout.expanded || currentLayout.expanded) },
        };
      }
    }
  }).catch(() => {});
}

function applyPanelLayout(layout) {
  if (!layout || panelDrag || Date.now() < layoutDirtyUntil) return;
  const mainEl = $('panelContainer');
  if (mainEl && Array.isArray(layout.order) && layout.order.length) {
    const domOrder = currentDomPanelOrder();
    if (domOrder.join(',') !== layout.order.join(',')) {
      for (const id of layout.order) {
        const sec = mainEl.querySelector(`section.section[data-panel="${CSS.escape(id)}"]`);
        if (sec) mainEl.appendChild(sec);
      }
    }
    currentLayout.order = [...layout.order];
  }
  if (layout.expanded && typeof layout.expanded === 'object') {
    for (const id of DEFAULT_PANEL_ORDER) {
      if (typeof layout.expanded[id] === 'boolean') {
        currentLayout.expanded[id] = layout.expanded[id];
        setSectionExpanded(id, layout.expanded[id], true);
      }
    }
  }
}

function toggleSection(panelId, headerId, bodyId, arrowId, onExpand) {
  const h = $(headerId), b = $(bodyId), a = $(arrowId);
  h.addEventListener('click', (ev) => {
    if (ev.target && ev.target.closest && ev.target.closest('.panel-drag')) return;
    const hidden = b.classList.toggle('hidden');
    h.classList.toggle('collapsed', hidden);
    a.textContent = hidden ? '▸' : '▾';
    const expanded = !hidden;
    if (expanded && onExpand) onExpand();
    savePanelLayout({ expanded: { [panelId]: expanded } });
  });
}
toggleSection('cues', 'cueToggle', 'cueBody', 'cueArrow');
toggleSection('cards', 'cardsToggle', 'cardsBody', 'cardsArrow', () => {
  document.querySelectorAll('#cardsGrid .card-btn').forEach(btn => {
    const lbl = btn.querySelector('.card-label');
    if (lbl) fitCardText(btn, lbl);
  });
});
toggleSection('mapping', 'mappingToggle', 'mappingBody', 'mappingArrow', () => {
  if (lastState && lastState.mapping) renderMapping(lastState.mapping);
});

// Panel drag-and-drop reordering via left-side handle (mouse + touch)
document.querySelectorAll('.panel-drag[data-drag-panel]').forEach(handle => {
  handle.addEventListener('click', (ev) => ev.stopPropagation());
  handle.addEventListener('pointerdown', (ev) => {
    const panelId = handle.dataset.dragPanel;
    const section = handle.closest('section.section');
    if (!panelId || !section) return;
    ev.preventDefault();
    ev.stopPropagation();
    handle.setPointerCapture(ev.pointerId);
    panelDrag = {
      panelId,
      section,
      handle,
      pointerId: ev.pointerId,
      startOrder: currentDomPanelOrder().join(','),
    };
    section.classList.add('dragging');
  });
  handle.addEventListener('pointermove', (ev) => {
    if (!panelDrag || ev.pointerId !== panelDrag.pointerId) return;
    ev.preventDefault();
    const mainEl = $('panelContainer');
    if (!mainEl) return;
    const siblings = Array.from(mainEl.querySelectorAll('section.section[data-panel]')).filter(s => s !== panelDrag.section);
    let inserted = false;
    for (const sib of siblings) {
      const rect = sib.getBoundingClientRect();
      if (ev.clientY < rect.top + rect.height * 0.5) {
        if (panelDrag.section.nextElementSibling !== sib) {
          mainEl.insertBefore(panelDrag.section, sib);
        }
        inserted = true;
        break;
      }
    }
    if (!inserted && mainEl.lastElementChild !== panelDrag.section) {
      mainEl.appendChild(panelDrag.section);
    }
  });
  function endPanelDrag(ev) {
    if (!panelDrag || (ev && ev.pointerId !== panelDrag.pointerId)) return;
    panelDrag.section.classList.remove('dragging');
    const newOrder = currentDomPanelOrder();
    const changed = newOrder.join(',') !== panelDrag.startOrder;
    panelDrag = null;
    if (changed) {
      savePanelLayout({ order: newOrder });
    }
  }
  handle.addEventListener('pointerup', endPanelDrag);
  handle.addEventListener('pointercancel', endPanelDrag);
});

async function fetchWithTimeout(url, options, timeoutMs = 2000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: ctrl.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function post(path, body) {
  // Never queue or replay triggers when disconnected or while another trigger is in flight
  if (!isConnected || actionInFlight) return;
  actionInFlight = true;
  try {
    const res = await fetchWithTimeout(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : '{}',
    }, 2000);
    if (!res.ok) throw new Error(res.statusText || `HTTP ${res.status}`);
    await refresh();
  } catch (e) {
    recordFailure(e && e.name === 'AbortError' ? 'Request timed out' : 'Connection lost', true);
  } finally {
    actionInFlight = false;
  }
}

$('goBtn').addEventListener('click', () => post('/api/go'));
$('stopBtn').addEventListener('click', () => post('/api/stop'));
$('pauseBtn').addEventListener('click', () => post('/api/pause_resume'));
$('reconnectBtn').addEventListener('click', () => refresh());

document.addEventListener('keydown', (e) => {
  if (!isConnected || e.repeat) return;
  const tag = (e.target && e.target.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select' || (e.target && e.target.isContentEditable)) return;
  if (e.code === 'Space' && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    post('/api/go');
  } else if ((e.key === 'p' || e.key === 'P') && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    post('/api/pause_resume');
  } else if (e.key === 'Escape') {
    e.preventDefault();
    post('/api/stop');
  }
});

function fmtTime(ms) {
  const sec = Math.max(0, Math.floor((ms || 0) / 1000));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function cueTimeText(c, extraMs = 0) {
  const dur = Math.max(0, Number(c.duration_ms || 0));
  const active = c.state === 'running' || c.state === 'paused' || c.state === 'pre_wait' || c.state === 'post_wait';
  if (active) {
    const el = Math.max(0, Number(c.elapsed_ms || 0) + (c.state === 'running' ? extraMs : 0));
    const rem = dur > 0 ? `-${fmtTime(Math.max(0, dur - el))}` : '-∞';
    return `${fmtTime(el)} / ${rem}`;
  }
  return dur > 0 ? fmtTime(dur) : '';
}

let lastState = null;
let lastStateAt = 0;
const collapsedGroups = new Set();

function isLightHex(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex || '');
  if (!m) return false;
  const n = parseInt(m[1], 16);
  const r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
  return (0.299 * r + 0.587 * g + 0.114 * b) > 155;
}

function fitCardText(btn, label) {
  let size = 13;
  label.style.fontSize = size + 'px';
  const maxW = btn.clientWidth - 6;
  const maxH = btn.clientHeight - 4;
  if (maxW <= 0 || maxH <= 0) return;
  while (size > 8 && (label.scrollHeight > maxH || label.scrollWidth > maxW)) {
    size -= 0.5;
    label.style.fontSize = size + 'px';
  }
}

function render(state) {
  lastState = state;
  lastStateAt = performance.now();
  const mainEl = document.querySelector('main');
  const savedScrollTop = mainEl ? mainEl.scrollTop : 0;
  if (state.panel_layout) applyPanelLayout(state.panel_layout);
  $('showName').textContent = state.show_name || 'QCue Web Remote';
  $('pauseBtn').textContent = state.paused ? 'Resume [P]' : 'Pause [P]';

  // Cue list
  const cueList = $('cueList');
  cueList.innerHTML = '';
  if (!state.cues || !state.cues.length) {
    cueList.innerHTML = '<div class="empty-msg">No cues in show.</div>';
  } else {
    for (const c of state.cues) {
      if (c.parent_id && collapsedGroups.has(c.parent_id)) continue;
      const row = document.createElement('div');
      row.className = 'cue-row';
      if (c.is_group) row.classList.add('group');
      if (c.parent_id) row.classList.add('child');
      if (c.state === 'running') row.classList.add('running');
      else if (c.state === 'paused') row.classList.add('paused');
      else if (c.is_standby) row.classList.add('standby');
      if (c.row_color && /^#[0-9a-f]{6}$/i.test(c.row_color) && c.state !== 'running' && c.state !== 'paused') {
        const pct = c.is_standby ? 48 : 34;
        const base = c.is_standby ? '#263b5e' : '#1d222a';
        row.style.background = `color-mix(in srgb, ${c.row_color} ${pct}%, ${base})`;
      }

      const num = document.createElement('div');
      num.className = 'cue-num';
      num.textContent = c.number ? `Q${c.number}` : '—';

      const nameWrap = document.createElement('div');
      nameWrap.className = 'cue-name-wrap';
      if (c.is_group) {
        const isCollapsed = collapsedGroups.has(c.id);
        const tog = document.createElement('button');
        tog.type = 'button';
        tog.className = 'group-toggle';
        tog.textContent = isCollapsed ? '▸' : '▾';
        tog.title = isCollapsed ? 'Expand group' : 'Collapse group';
        tog.addEventListener('click', (ev) => {
          ev.stopPropagation();
          if (collapsedGroups.has(c.id)) collapsedGroups.delete(c.id);
          else collapsedGroups.add(c.id);
          if (lastState) render(lastState);
        });
        nameWrap.appendChild(tog);
      }

      const name = document.createElement('div');
      name.className = 'cue-name';
      const countSuffix = (c.is_group && collapsedGroups.has(c.id) && c.child_count > 0) ? ` (${c.child_count})` : '';
      name.textContent = (c.name || c.type) + countSuffix;
      nameWrap.appendChild(name);

      const timeEl = document.createElement('div');
      timeEl.className = 'cue-time';
      timeEl.dataset.cueId = c.id;
      timeEl.textContent = cueTimeText(c, 0);

      const badge = document.createElement('div');
      badge.className = 'cue-badge';
      if (c.state === 'running') badge.textContent = 'Running';
      else if (c.state === 'paused') badge.textContent = 'Paused';
      else if (c.is_standby) badge.textContent = 'Next';
      else badge.textContent = c.type;

      const isActive = c.state === 'running' || c.state === 'paused' || c.state === 'pre_wait' || c.state === 'post_wait';
      let stopEl;
      if (isActive) {
        stopEl = document.createElement('button');
        stopEl.type = 'button';
        stopEl.className = 'cue-stop-x';
        stopEl.textContent = '×';
        stopEl.title = `Stop ${c.name || c.type}`;
        stopEl.addEventListener('click', (ev) => {
          ev.stopPropagation();
          post('/api/stop_cue', { cue_id: c.id });
        });
      } else {
        stopEl = document.createElement('span');
        stopEl.className = 'cue-stop-spacer';
      }

      row.append(num, nameWrap, timeEl, badge, stopEl);
      row.addEventListener('click', () => post('/api/standby', { cue_id: c.id }));
      cueList.appendChild(row);
    }
  }

  // Cards grid
  const cards = state.cards || { rows: 3, cols: 4, slots: [] };
  const grid = $('cardsGrid');
  grid.style.gridTemplateColumns = `repeat(${Math.max(1, cards.cols || 4)}, minmax(0, 1fr))`;
  grid.innerHTML = '';
  const slotMap = new Map();
  for (const s of (cards.slots || [])) {
    slotMap.set(`${s.row},${s.col}`, s);
  }
  const rows = Math.max(1, cards.rows || 3);
  const cols = Math.max(1, cards.cols || 4);
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      const s = slotMap.get(`${r},${c}`);
      const btn = document.createElement('button');
      btn.className = 'card-btn';
      const lbl = document.createElement('span');
      lbl.className = 'card-label';
      if (!s || !s.cue_number) {
        btn.classList.add('empty');
        lbl.textContent = '—';
        btn.disabled = true;
      } else {
        const title = s.label || s.cue_name || 'Missing Cue';
        lbl.textContent = `Q${s.cue_number}\n${title}`;
        if (!s.cue_id) {
          btn.classList.add('missing');
          btn.disabled = true;
        } else {
          if (s.color && /^#[0-9a-f]{6}$/i.test(s.color)) {
            btn.style.backgroundColor = s.color;
            btn.style.color = isLightHex(s.color) ? '#111111' : '#f2f5f9';
            btn.style.borderColor = s.color;
          }
          if (s.state === 'running') {
            btn.classList.add('running');
            btn.style.borderColor = '#3fb950';
            btn.style.borderWidth = '2px';
          } else if (s.state === 'paused') {
            btn.classList.add('paused');
            btn.style.borderColor = '#e3a230';
            btn.style.borderWidth = '2px';
          }
          btn.addEventListener('click', () => post('/api/trigger', { cue_id: s.cue_id }));
        }
      }
      btn.appendChild(lbl);
      grid.appendChild(btn);
      fitCardText(btn, lbl);
    }
  }
  renderMapping(state.mapping || { test_pattern: false, surfaces: [] });
  if (mainEl) mainEl.scrollTop = savedScrollTop;
}

// --- Mapping panel state & interactive drag grid ---
const MAP_W = 400;
const MAP_H = 225;
const BASE_VB_W = 440;
const BASE_VB_H = 255;
let mapZoom = 1.0; // 0.2 (wide out) .. 6.0 (fine in)
let mapCenterX = MAP_W * 0.5;
let mapCenterY = MAP_H * 0.5;
let selectedSurfaceId = null;
let mapSelectedPt = { r: 0, c: 0 };
let mappingDrag = null; // { surfaceId, row, col, pointerId }
let mappingPan = null; // { pointerId, startX, startY, startCX, startCY }
const activePointers = new Map(); // pointerId -> { clientX, clientY }
let pinchStart = null; // { dist, zoom }
let lastPointSendAt = 0;

function applyMappingViewBox() {
  const svg = $('mappingSvg');
  if (!svg) return;
  const vbW = BASE_VB_W / mapZoom;
  const vbH = BASE_VB_H / mapZoom;
  const vbX = mapCenterX - vbW * 0.5;
  const vbY = mapCenterY - vbH * 0.5;
  svg.setAttribute('viewBox', `${vbX.toFixed(2)} ${vbY.toFixed(2)} ${vbW.toFixed(2)} ${vbH.toFixed(2)}`);
  const zBtn = $('mapZoomResetBtn');
  if (zBtn) zBtn.textContent = `${Math.round(mapZoom * 100)}%`;
}

function setMapZoom(nextZoom, focusNormX = null, focusNormY = null) {
  const clamped = Math.max(0.12, Math.min(8.0, nextZoom));
  if (focusNormX !== null && focusNormY !== null) {
    const fx = focusNormX * MAP_W;
    const fy = focusNormY * MAP_H;
    const scale = mapZoom / clamped;
    mapCenterX = fx + (mapCenterX - fx) * scale;
    mapCenterY = fy + (mapCenterY - fy) * scale;
  }
  mapZoom = clamped;
  applyMappingViewBox();
  const surface = getSelectedSurface(lastState && lastState.mapping);
  if (surface) drawMappingSvg(surface);
}

function resetMapView() {
  mapZoom = 1.0;
  mapCenterX = MAP_W * 0.5;
  mapCenterY = MAP_H * 0.5;
  applyMappingViewBox();
  const surface = getSelectedSurface(lastState && lastState.mapping);
  if (surface) drawMappingSvg(surface);
}

function getSelectedSurface(mapping) {
  const list = (mapping && mapping.surfaces) || [];
  if (!list.length) return null;
  let found = list.find(s => s.id === selectedSurfaceId);
  if (!found) {
    found = list[0];
    selectedSurfaceId = found.id;
  }
  return found;
}

function sendMappingPoint(surfaceId, row, col, x, y, force = false) {
  if (!isConnected) return;
  const now = performance.now();
  if (!force && now - lastPointSendAt < 33) return;
  lastPointSendAt = now;
  fetchWithTimeout('/api/mapping/point', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ surface_id: surfaceId, row, col, x, y }),
  }, 1500).catch(() => {});
}

function drawMappingSvg(surface) {
  const svg = $('mappingSvg');
  if (!svg) return;
  applyMappingViewBox();
  const NS = 'http://www.w3.org/2000/svg';
  svg.innerHTML = '';
  const inv = 1 / Math.max(0.12, mapZoom);

  const guide = document.createElementNS(NS, 'rect');
  guide.setAttribute('x', '0');
  guide.setAttribute('y', '0');
  guide.setAttribute('width', String(MAP_W));
  guide.setAttribute('height', String(MAP_H));
  guide.setAttribute('fill', '#141922');
  guide.setAttribute('stroke', '#334054');
  guide.setAttribute('stroke-dasharray', `${(4 * inv).toFixed(2)} ${(4 * inv).toFixed(2)}`);
  guide.setAttribute('stroke-width', (1.2 * inv).toFixed(2));
  svg.appendChild(guide);

  if (!surface || !surface.control_points || !surface.control_points.length) return;
  const pts = surface.control_points;
  const rows = pts.length;
  const cols = pts[0].length;

  // Mesh wireframe lines (constant visual thickness at any zoom)
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      const p = pts[r][c];
      const x1 = p.x * MAP_W, y1 = p.y * MAP_H;
      if (c + 1 < cols) {
        const pr = pts[r][c + 1];
        const line = document.createElementNS(NS, 'line');
        line.setAttribute('x1', x1.toFixed(1));
        line.setAttribute('y1', y1.toFixed(1));
        line.setAttribute('x2', (pr.x * MAP_W).toFixed(1));
        line.setAttribute('y2', (pr.y * MAP_H).toFixed(1));
        line.setAttribute('stroke', '#5b8cff');
        line.setAttribute('stroke-width', (1.8 * inv).toFixed(2));
        svg.appendChild(line);
      }
      if (r + 1 < rows) {
        const pd = pts[r + 1][c];
        const line = document.createElementNS(NS, 'line');
        line.setAttribute('x1', x1.toFixed(1));
        line.setAttribute('y1', y1.toFixed(1));
        line.setAttribute('x2', (pd.x * MAP_W).toFixed(1));
        line.setAttribute('y2', (pd.y * MAP_H).toFixed(1));
        line.setAttribute('stroke', '#5b8cff');
        line.setAttribute('stroke-width', (1.8 * inv).toFixed(2));
        svg.appendChild(line);
      }
    }
  }

  // Vertex handles with glow halo on selected / dragged dot (constant touch-friendly visual size)
  for (let r = 0; r < rows; r++) {
    for (let c = 0; c < cols; c++) {
      const p = pts[r][c];
      const cx = p.x * MAP_W, cy = p.y * MAP_H;
      const dragged = mappingDrag && mappingDrag.surfaceId === surface.id && mappingDrag.row === r && mappingDrag.col === c;
      const selected = mapSelectedPt && mapSelectedPt.r === r && mapSelectedPt.c === c;
      if (selected || dragged) {
        const halo = document.createElementNS(NS, 'circle');
        halo.setAttribute('cx', cx.toFixed(1));
        halo.setAttribute('cy', cy.toFixed(1));
        halo.setAttribute('r', (16 * inv).toFixed(2));
        halo.setAttribute('fill', dragged ? 'rgba(255, 209, 102, 0.35)' : 'rgba(127, 255, 158, 0.35)');
        halo.style.pointerEvents = 'none';
        svg.appendChild(halo);
      }
      const hit = document.createElementNS(NS, 'circle');
      hit.setAttribute('cx', cx.toFixed(1));
      hit.setAttribute('cy', cy.toFixed(1));
      hit.setAttribute('r', (18 * inv).toFixed(2));
      hit.setAttribute('fill', 'transparent');
      hit.style.cursor = 'grab';
      hit.dataset.row = String(r);
      hit.dataset.col = String(c);

      const dot = document.createElementNS(NS, 'circle');
      dot.setAttribute('cx', cx.toFixed(1));
      dot.setAttribute('cy', cy.toFixed(1));
      dot.setAttribute('r', ((dragged || selected ? 8 : 6.5) * inv).toFixed(2));
      dot.setAttribute('fill', dragged ? '#ffd166' : (selected ? '#7fff9e' : '#50c878'));
      dot.setAttribute('stroke', dragged || selected ? '#ffffff' : '#0b140d');
      dot.setAttribute('stroke-width', ((dragged || selected ? 2.2 : 1.5) * inv).toFixed(2));
      dot.style.pointerEvents = 'none';

      svg.appendChild(dot);
      svg.appendChild(hit);
    }
  }
}

function syncMapDotInputs() {
  const surface = getSelectedSurface(lastState && lastState.mapping);
  const lbl = $('mapDotLbl');
  const ix = $('mapDotX');
  const iy = $('mapDotY');
  if (!surface || !surface.control_points || !surface.control_points.length || !ix || !iy) return;
  const rows = surface.control_points.length;
  const cols = surface.control_points[0].length;
  mapSelectedPt.r = Math.max(0, Math.min(rows - 1, mapSelectedPt.r));
  mapSelectedPt.c = Math.max(0, Math.min(cols - 1, mapSelectedPt.c));
  const pt = surface.control_points[mapSelectedPt.r][mapSelectedPt.c];
  if (lbl) lbl.textContent = `Dot R${mapSelectedPt.r + 1}C${mapSelectedPt.c + 1}`;
  if (document.activeElement !== ix) ix.value = Number(pt.x).toFixed(4);
  if (document.activeElement !== iy) iy.value = Number(pt.y).toFixed(4);
}

function renderMapping(mapping) {
  const tpBtn = $('testPatternBtn');
  if (tpBtn) {
    const on = !!(mapping && mapping.test_pattern);
    tpBtn.classList.toggle('active', on);
    tpBtn.textContent = on ? 'Test Pattern: ON' : 'Test Pattern: Off';
  }
  const sel = $('surfaceSelect');
  const list = (mapping && mapping.surfaces) || [];
  if (sel) {
    const sig = list.map(s => `${s.id}:${s.name}`).join('|');
    if (sel.dataset.sig !== sig) {
      sel.innerHTML = '';
      for (const s of list) {
        const opt = document.createElement('option');
        opt.value = s.id;
        opt.textContent = s.name || s.id;
        sel.appendChild(opt);
      }
      sel.dataset.sig = sig;
    }
    const cur = getSelectedSurface(mapping);
    if (cur) sel.value = cur.id;
  }
  if (mappingDrag || mappingPan || pinchStart) return; // Don't snap handles while user drags/pans/pinches
  const surface = getSelectedSurface(mapping);
  drawMappingSvg(surface);
  syncMapDotInputs();
}

function svgEventToNorm(ev) {
  const svg = $('mappingSvg');
  const rect = svg.getBoundingClientRect();
  const vb = svg.viewBox.baseVal;
  const px = vb.x + ((ev.clientX - rect.left) / Math.max(1, rect.width)) * vb.width;
  const py = vb.y + ((ev.clientY - rect.top) / Math.max(1, rect.height)) * vb.height;
  return {
    x: Math.max(-3.0, Math.min(4.0, px / MAP_W)),
    y: Math.max(-3.0, Math.min(4.0, py / MAP_H)),
  };
}

$('surfaceSelect').addEventListener('change', (e) => {
  selectedSurfaceId = e.target.value;
  if (lastState && lastState.mapping) renderMapping(lastState.mapping);
});
$('testPatternBtn').addEventListener('click', () => {
  const next = !(lastState && lastState.mapping && lastState.mapping.test_pattern);
  post('/api/mapping/test_pattern', { enabled: next });
});
$('resetMeshBtn').addEventListener('click', () => {
  const cur = getSelectedSurface(lastState && lastState.mapping);
  if (!cur) return;
  post('/api/mapping/reset', { surface_id: cur.id });
});
$('mapZoomOutBtn').addEventListener('click', () => setMapZoom(mapZoom / 1.35));
$('mapZoomInBtn').addEventListener('click', () => setMapZoom(mapZoom * 1.35));
$('mapZoomResetBtn').addEventListener('click', () => resetMapView());

function onMapDotInput() {
  const surface = getSelectedSurface(lastState && lastState.mapping);
  if (!surface || !surface.control_points[mapSelectedPt.r]) return;
  const x = parseFloat($('mapDotX').value);
  const y = parseFloat($('mapDotY').value);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;
  const cx = Math.max(-3.0, Math.min(4.0, x));
  const cy = Math.max(-3.0, Math.min(4.0, y));
  const pt = surface.control_points[mapSelectedPt.r][mapSelectedPt.c];
  pt.x = cx;
  pt.y = cy;
  $('mappingCoords').textContent = `R${mapSelectedPt.r + 1}C${mapSelectedPt.c + 1} (${cx.toFixed(3)}, ${cy.toFixed(3)})`;
  sendMappingPoint(surface.id, mapSelectedPt.r, mapSelectedPt.c, cx, cy, true);
  drawMappingSvg(surface);
}
function nudgeMapDot(axis, delta) {
  const surface = getSelectedSurface(lastState && lastState.mapping);
  if (!surface || !surface.control_points[mapSelectedPt.r]) return;
  const pt = surface.control_points[mapSelectedPt.r][mapSelectedPt.c];
  pt[axis] = Math.round(Math.max(-3.0, Math.min(4.0, Number(pt[axis]) + delta)) * 10000) / 10000;
  syncMapDotInputs();
  $('mappingCoords').textContent = `R${mapSelectedPt.r + 1}C${mapSelectedPt.c + 1} (${pt.x.toFixed(3)}, ${pt.y.toFixed(3)})`;
  sendMappingPoint(surface.id, mapSelectedPt.r, mapSelectedPt.c, pt.x, pt.y, true);
  drawMappingSvg(surface);
}
$('mapXDec').addEventListener('click', () => nudgeMapDot('x', -0.001));
$('mapXInc').addEventListener('click', () => nudgeMapDot('x', 0.001));
$('mapYDec').addEventListener('click', () => nudgeMapDot('y', -0.001));
$('mapYInc').addEventListener('click', () => nudgeMapDot('y', 0.001));
$('mapDotResetBtn').addEventListener('click', () => {
  const surface = getSelectedSurface(lastState && lastState.mapping);
  if (!surface || !surface.control_points || !surface.control_points.length) return;
  const rows = surface.control_points.length;
  const { r, c } = mapSelectedPt;
  if (!surface.control_points[r] || !surface.control_points[r][c]) return;
  const cols = surface.control_points[r].length;
  const dx = Math.round((c / Math.max(1, cols - 1)) * 10000) / 10000;
  const dy = Math.round((r / Math.max(1, rows - 1)) * 10000) / 10000;
  surface.control_points[r][c].x = dx;
  surface.control_points[r][c].y = dy;
  syncMapDotInputs();
  $('mappingCoords').textContent = `R${r + 1}C${c + 1} (${dx.toFixed(3)}, ${dy.toFixed(3)})`;
  sendMappingPoint(surface.id, r, c, dx, dy, true);
  drawMappingSvg(surface);
});
$('mapDotX').addEventListener('input', onMapDotInput);
$('mapDotY').addEventListener('input', onMapDotInput);

const _mapSvg = $('mappingSvg');
_mapSvg.addEventListener('wheel', (ev) => {
  ev.preventDefault();
  const focus = svgEventToNorm(ev);
  const factor = ev.deltaY < 0 ? 1.18 : (1 / 1.18);
  setMapZoom(mapZoom * factor, focus.x, focus.y);
}, { passive: false });

function pinchDistance() {
  const pts = Array.from(activePointers.values());
  if (pts.length < 2) return 0;
  return Math.hypot(pts[1].clientX - pts[0].clientX, pts[1].clientY - pts[0].clientY);
}

_mapSvg.addEventListener('pointerdown', (ev) => {
  if (!isConnected || !lastState || !lastState.mapping) return;
  activePointers.set(ev.pointerId, { clientX: ev.clientX, clientY: ev.clientY });
  if (activePointers.size === 2) {
    // Switch to two-finger pinch zoom
    mappingDrag = null;
    mappingPan = null;
    pinchStart = { dist: Math.max(1, pinchDistance()), zoom: mapZoom };
    ev.preventDefault();
    return;
  }
  const rowAttr = ev.target && ev.target.dataset ? ev.target.dataset.row : undefined;
  const colAttr = ev.target && ev.target.dataset ? ev.target.dataset.col : undefined;
  const surface = getSelectedSurface(lastState.mapping);
  if (!surface) return;
  ev.preventDefault();
  _mapSvg.setPointerCapture(ev.pointerId);
  if (rowAttr !== undefined && colAttr !== undefined) {
    mapSelectedPt = { r: Number(rowAttr), c: Number(colAttr) };
    mappingDrag = { surfaceId: surface.id, row: Number(rowAttr), col: Number(colAttr), pointerId: ev.pointerId };
    syncMapDotInputs();
    drawMappingSvg(surface);
  } else {
    // Drag empty canvas background to pan
    mappingPan = {
      pointerId: ev.pointerId,
      startX: ev.clientX,
      startY: ev.clientY,
      startCX: mapCenterX,
      startCY: mapCenterY,
    };
  }
});
_mapSvg.addEventListener('pointermove', (ev) => {
  if (activePointers.has(ev.pointerId)) {
    activePointers.set(ev.pointerId, { clientX: ev.clientX, clientY: ev.clientY });
  }
  if (pinchStart && activePointers.size >= 2) {
    const d = pinchDistance();
    if (d > 0) setMapZoom(pinchStart.zoom * (d / pinchStart.dist));
    return;
  }
  if (mappingPan && ev.pointerId === mappingPan.pointerId) {
    const rect = _mapSvg.getBoundingClientRect();
    const vb = _mapSvg.viewBox.baseVal;
    const dx = ((ev.clientX - mappingPan.startX) / Math.max(1, rect.width)) * vb.width;
    const dy = ((ev.clientY - mappingPan.startY) / Math.max(1, rect.height)) * vb.height;
    mapCenterX = mappingPan.startCX - dx;
    mapCenterY = mappingPan.startCY - dy;
    applyMappingViewBox();
    return;
  }
  if (!mappingDrag || ev.pointerId !== mappingDrag.pointerId) return;
  const surface = getSelectedSurface(lastState && lastState.mapping);
  if (!surface || !surface.control_points[mappingDrag.row]) return;
  const { x, y } = svgEventToNorm(ev);
  const pt = surface.control_points[mappingDrag.row][mappingDrag.col];
  pt.x = x;
  pt.y = y;
  $('mappingCoords').textContent = `R${mappingDrag.row + 1}C${mappingDrag.col + 1} (${x.toFixed(3)}, ${y.toFixed(3)})`;
  syncMapDotInputs();
  drawMappingSvg(surface);
  sendMappingPoint(surface.id, mappingDrag.row, mappingDrag.col, x, y, false);
});
function endMappingDrag(ev) {
  if (ev) activePointers.delete(ev.pointerId);
  if (activePointers.size < 2) pinchStart = null;
  if (mappingPan && (!ev || ev.pointerId === mappingPan.pointerId)) {
    mappingPan = null;
  }
  if (!mappingDrag || (ev && ev.pointerId !== mappingDrag.pointerId)) return;
  const surface = getSelectedSurface(lastState && lastState.mapping);
  if (surface && surface.control_points[mappingDrag.row]) {
    const pt = surface.control_points[mappingDrag.row][mappingDrag.col];
    sendMappingPoint(surface.id, mappingDrag.row, mappingDrag.col, pt.x, pt.y, true);
  }
  mappingDrag = null;
  $('mappingCoords').textContent = '';
  if (surface) drawMappingSvg(surface);
}
_mapSvg.addEventListener('pointerup', endMappingDrag);
_mapSvg.addEventListener('pointercancel', endMappingDrag);

async function refresh() {
  if (refreshInFlight) return;
  refreshInFlight = true;
  try {
    const res = await fetchWithTimeout('/api/state', { cache: 'no-store' }, 2000);
    if (!res.ok) throw new Error(res.statusText || `HTTP ${res.status}`);
    const data = await res.json();
    consecutiveFailures = 0;
    lastOkAt = Date.now();
    setConnected(true);
    render(data);
  } catch (e) {
    recordFailure(e && e.name === 'AbortError' ? 'Timed out' : 'Unreachable');
  } finally {
    refreshInFlight = false;
  }
}

setWeakSignal('Connecting…');
refresh();
setInterval(refresh, 1000);
setInterval(() => {
  if (!isConnected || !lastState || !lastState.cues) return;
  const extra = performance.now() - lastStateAt;
  for (const c of lastState.cues) {
    if (c.state !== 'running') continue;
    const el = document.querySelector(`.cue-time[data-cue-id="${CSS.escape(c.id)}"]`);
    if (el) el.textContent = cueTimeText(c, extra);
  }
}, 250);
</script>
</body>
</html>
"""


DEFAULT_PANEL_ORDER = ("cues", "cards", "mapping")
DEFAULT_PANEL_EXPANDED = {"cues": True, "cards": False, "mapping": False}


def normalize_panel_layout(raw: Any) -> dict[str, Any]:
    """Validate and normalize Web Remote panel order and expanded flags."""
    order: list[str] = []
    if isinstance(raw, dict) and isinstance(raw.get("order"), list):
        for item in raw["order"]:
            key = str(item).strip().lower()
            if key in DEFAULT_PANEL_ORDER and key not in order:
                order.append(key)
    for key in DEFAULT_PANEL_ORDER:
        if key not in order:
            order.append(key)

    expanded = dict(DEFAULT_PANEL_EXPANDED)
    if isinstance(raw, dict) and isinstance(raw.get("expanded"), dict):
        for key in DEFAULT_PANEL_ORDER:
            if key in raw["expanded"]:
                expanded[key] = bool(raw["expanded"][key])
    return {"order": order, "expanded": expanded}


class WebRemoteServer:
    """Background HTTP server exposing QCue transport, cue list, cards, and mapping to the LAN."""

    def __init__(
        self,
        engine: CueEngine,
        host: str = "0.0.0.0",
        port: int = 7777,
        on_mapping_changed: Callable[[str], None] | None = None,
        panel_layout: dict[str, Any] | None = None,
        on_layout_changed: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._engine = engine
        self.host = host
        self.port = port
        self._on_mapping_changed = on_mapping_changed
        self._on_layout_changed = on_layout_changed
        self._layout_lock = threading.Lock()
        self._panel_layout = normalize_panel_layout(panel_layout)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def get_panel_layout(self) -> dict[str, Any]:
        with self._layout_lock:
            return {
                "order": list(self._panel_layout["order"]),
                "expanded": dict(self._panel_layout["expanded"]),
            }

    def update_panel_layout(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._layout_lock:
            merged: dict[str, Any] = {
                "order": list(self._panel_layout["order"]),
                "expanded": dict(self._panel_layout["expanded"]),
            }
            if isinstance(patch.get("order"), list):
                merged["order"] = patch["order"]
            if isinstance(patch.get("expanded"), dict):
                merged["expanded"].update(patch["expanded"])
            self._panel_layout = normalize_panel_layout(merged)
            snapshot = {
                "order": list(self._panel_layout["order"]),
                "expanded": dict(self._panel_layout["expanded"]),
            }
        if self._on_layout_changed is not None:
            self._on_layout_changed(snapshot)
        return snapshot

    @property
    def is_running(self) -> bool:
        return self._httpd is not None

    @property
    def url(self) -> str:
        return f"http://{get_local_ip()}:{self.port}"

    def _build_state(self) -> dict[str, Any]:
        show = self._engine.show
        standby_id = self._engine.standby_cue_id
        now = self._engine._clock_ns()
        by_number: dict[str, Any] = {}
        cues_out: list[dict[str, Any]] = []
        any_paused = False
        any_running = False

        grouped_child_ids: set[str] = set()
        for cue in show.cues:
            if isinstance(cue, GroupCue):
                grouped_child_ids.update(cue.children)

        ordered: list[tuple[Any, str | None]] = []
        seen_ids: set[str] = set()
        for cue in show.cues:
            if cue.id in seen_ids or cue.id in grouped_child_ids:
                continue
            seen_ids.add(cue.id)
            ordered.append((cue, None))
            if isinstance(cue, GroupCue):
                for child_id in cue.children:
                    child = show.get_cue(child_id)
                    if child is not None and child.id not in seen_ids:
                        seen_ids.add(child.id)
                        ordered.append((child, cue.id))

        for cue, parent_id in ordered:
            rt = self._engine.get_runtime(cue.id)
            state = rt.state
            if state == CueState.PAUSED:
                any_paused = True
            elif state == CueState.RUNNING:
                any_running = True
            num = str(cue.number or "").strip()
            if num and num not in by_number:
                by_number[num] = (cue, state)
            is_active = state in (CueState.PRE_WAIT, CueState.RUNNING, CueState.PAUSED, CueState.POST_WAIT)
            cues_out.append(
                {
                    "id": cue.id,
                    "number": num,
                    "name": cue.name or "",
                    "type": str(getattr(cue, "type", "cue")),
                    "state": state.value.lower(),
                    "is_standby": cue.id == standby_id,
                    "row_color": str(getattr(cue, "row_color", None) or ""),
                    "elapsed_ms": int(rt.elapsed_ms(now)) if is_active else 0,
                    "duration_ms": int(effective_cue_duration_ms(cue)),
                    "is_group": isinstance(cue, GroupCue),
                    "parent_id": parent_id,
                    "child_count": len(cue.children) if isinstance(cue, GroupCue) else 0,
                }
            )

        cfg = show.cards_grid if isinstance(show.cards_grid, dict) else {}
        slots_out: list[dict[str, Any]] = []
        for slot in cfg.get("slots", []):
            try:
                num = str(slot.get("cue_number", "")).strip()
                match = by_number.get(num)
                slots_out.append(
                    {
                        "row": int(slot["row"]),
                        "col": int(slot["col"]),
                        "cue_number": num,
                        "label": str(slot.get("label", "")).strip(),
                        "color": str(slot.get("color", "")).strip(),
                        "cue_id": match[0].id if match else None,
                        "cue_name": match[0].name if match else "",
                        "state": match[1].value.lower() if match else "missing",
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue

        video = getattr(self._engine, "_video", None)
        surfaces_out: list[dict[str, Any]] = []
        for s in (getattr(show, "surfaces", None) or []):
            pts = getattr(s, "control_points", None) or []
            surfaces_out.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "rows": len(pts),
                    "cols": len(pts[0]) if pts else 0,
                    "control_points": pts,
                }
            )

        return {
            "show_name": show.show_name,
            "standby_cue_id": standby_id,
            "paused": any_paused and not any_running,
            "cues": cues_out,
            "cards": {
                "rows": max(1, min(8, int(cfg.get("rows", 3)))),
                "cols": max(1, min(6, int(cfg.get("cols", 4)))),
                "slots": slots_out,
            },
            "mapping": {
                "test_pattern": bool(video.test_pattern) if video is not None else False,
                "surfaces": surfaces_out,
            },
            "panel_layout": self.get_panel_layout(),
        }

    def _toggle_pause_resume(self) -> None:
        active = list(self._engine.active_cue_ids())
        if not active:
            return
        states = {cid: self._engine.get_state(cid) for cid in active}
        has_running = any(st == CueState.RUNNING for st in states.values())
        if has_running:
            for cid, st in states.items():
                if st == CueState.RUNNING:
                    self._engine.pause_resume_cue(cid)
        else:
            for cid, st in states.items():
                if st == CueState.PAUSED:
                    self._engine.pause_resume_cue(cid)

    def start(self) -> str:
        if self._httpd is not None:
            return self.url

        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return  # Keep booth stdout quiet

            def _send_json(self, payload: dict[str, Any], code: int = 200) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return {}

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    data = _INDEX_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif path == "/api/state":
                    self._send_json(server._build_state())
                else:
                    self._send_json({"error": "not_found"}, 404)

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                body = self._read_json()
                if path == "/api/go":
                    server._engine.go()
                    self._send_json({"ok": True})
                elif path == "/api/stop":
                    server._engine.panic()
                    self._send_json({"ok": True})
                elif path == "/api/stop_cue":
                    cue_id = str(body.get("cue_id", "")).strip()
                    if cue_id:
                        server._engine.fade_stop_cue(cue_id)
                    self._send_json({"ok": True})
                elif path == "/api/pause_resume":
                    server._toggle_pause_resume()
                    self._send_json({"ok": True})
                elif path == "/api/trigger":
                    cue_id = str(body.get("cue_id", "")).strip()
                    if cue_id:
                        server._engine.trigger_out_of_band(cue_id, source="web")
                    self._send_json({"ok": True})
                elif path == "/api/standby":
                    cue_id = str(body.get("cue_id", "")).strip()
                    if cue_id:
                        server._engine.set_standby(cue_id)
                    self._send_json({"ok": True})
                elif path == "/api/mapping/test_pattern":
                    enabled = bool(body.get("enabled", False))
                    video = getattr(server._engine, "_video", None)
                    if video is not None:
                        video.set_test_pattern(enabled)
                    if server._on_mapping_changed is not None:
                        server._on_mapping_changed("test_pattern")
                    self._send_json({"ok": True, "enabled": enabled})
                elif path == "/api/mapping/point":
                    surf_id = str(body.get("surface_id", "")).strip()
                    try:
                        r = int(body.get("row", -1))
                        c = int(body.get("col", -1))
                        x = max(-3.0, min(4.0, float(body.get("x", 0.0))))
                        y = max(-3.0, min(4.0, float(body.get("y", 0.0))))
                    except (TypeError, ValueError):
                        self._send_json({"ok": False, "error": "invalid_params"}, 400)
                        return
                    surf = next(
                        (s for s in (server._engine.show.surfaces or []) if s.id == surf_id),
                        None,
                    )
                    if surf is None or not (0 <= r < len(surf.control_points)) or not (0 <= c < len(surf.control_points[r])):
                        self._send_json({"ok": False, "error": "invalid_vertex"}, 404)
                        return
                    surf.control_points[r][c]["x"] = x
                    surf.control_points[r][c]["y"] = y
                    if server._on_mapping_changed is not None:
                        server._on_mapping_changed("point")
                    self._send_json({"ok": True})
                elif path == "/api/layout":
                    layout = server.update_panel_layout(body if isinstance(body, dict) else {})
                    self._send_json({"ok": True, "panel_layout": layout})
                elif path == "/api/mapping/reset":
                    surf_id = str(body.get("surface_id", "")).strip()
                    surf = next(
                        (s for s in (server._engine.show.surfaces or []) if s.id == surf_id),
                        None,
                    )
                    if surf is None:
                        self._send_json({"ok": False, "error": "surface_not_found"}, 404)
                        return
                    rows = max(2, len(surf.control_points))
                    cols = max(2, len(surf.control_points[0]) if surf.control_points else 2)
                    surf.control_points = default_control_points(rows, cols)
                    if server._on_mapping_changed is not None:
                        server._on_mapping_changed("reset")
                    self._send_json({"ok": True})
                else:
                    self._send_json({"error": "not_found"}, 404)

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self._thread = None
