#!/usr/bin/env python3
"""
Quest Gallery — USB Video Browser
Connects to Meta Quest 3 via ADB over USB.
Opens a web gallery in your browser showing all Quest videos.
Select files and download them directly to your PC.

Requirements:
    pip install flask
    ADB must be installed and on your PATH.
    Download ADB: https://developer.android.com/tools/releases/platform-tools

Usage:
    python quest_gallery.py
"""

import os
import re
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
import json
import urllib.parse
import mimetypes
import base64

PORT = 7777
SAVE_DIR = Path("./quest_downloads")
SAVE_DIR.mkdir(exist_ok=True)

# ── Auto-locate ADB ──────────────────────────────────────────────────────────
def find_adb() -> str:
    """Return path to adb executable. Searches 2 levels deep next to script, then PATH."""
    script_dir = Path(__file__).parent
    for candidate in script_dir.iterdir():
        if not candidate.is_dir():
            continue
        # level 1: e.g. platform-tools/adb.exe
        adb = candidate / "adb.exe"
        if adb.exists():
            return str(adb)
        # level 2: e.g. platform-tools-latest-windows/platform-tools/adb.exe
        for sub in candidate.iterdir():
            if sub.is_dir():
                adb = sub / "adb.exe"
                if adb.exists():
                    return str(adb)
    # Fall back to PATH
    return "adb"

ADB = find_adb()

# Directories to scan on the Quest
QUEST_SCAN_DIRS = [
    "/sdcard/Movies/Gorilla Tag",
]

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".3gp"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


# ── ADB helpers ──────────────────────────────────────────────────────────────

def run_adb(*args, timeout=30):
    try:
        result = subprocess.run(
            [ADB, *args],
            capture_output=True, text=True, timeout=timeout
        )
        return result.stdout.strip(), result.stderr.strip(), result.returncode
    except FileNotFoundError:
        return "", "ADB_NOT_FOUND", 1
    except subprocess.TimeoutExpired:
        return "", "TIMEOUT", 1


def check_adb():
    stdout, stderr, code = run_adb("version")
    if stderr == "ADB_NOT_FOUND":
        return {"status": "no_adb"}
    out, err, code = run_adb("devices")
    lines = [l.strip() for l in out.splitlines() if l.strip() and "List of devices" not in l]
    devices = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) == 2:
            devices.append({"serial": parts[0], "state": parts[1]})
    if not devices:
        return {"status": "no_device"}
    if any(d["state"] == "unauthorized" for d in devices):
        return {"status": "unauthorized"}
    if any(d["state"] == "device" for d in devices):
        return {"status": "connected", "devices": devices}
    return {"status": "no_device"}


def list_files():
    """Scan Quest dirs using two simple adb calls: ls for names, ls -l for sizes."""
    import re as _re
    files = []
    seen = set()

    for scan_dir in QUEST_SCAN_DIRS:
        # Get just the file paths — pass path as separate arg to avoid shell quoting issues
        quoted = scan_dir.replace("'", "'\"'\"'")
        stdout, _, code = run_adb("shell", f"find '{quoted}' -type f", timeout=30)
        if not stdout:
            print(f"  [debug] no output for {scan_dir}")
            continue

        print(f"  [debug] found {len(stdout.splitlines())} lines in {scan_dir}")

        for line in stdout.splitlines():
            path = line.strip()
            if not path:
                continue
            if path in seen:
                continue
            ext = Path(path).suffix.lower()
            if ext not in VIDEO_EXTS and ext not in IMAGE_EXTS:
                continue
            seen.add(path)

            # Get size with ls -l (one call per file is slow, but reliable)
            # Instead batch: use ls -l on the whole directory
            # Size from filename not needed — get it separately below
            m = _re.search(r'(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})', path)
            date = (m.group(1) + ' ' + m.group(2).replace('-', ':')) if m else ""

            files.append({
                "path": path,
                "name": Path(path).name,
                "size": 0,  # filled in below
                "date": date,
                "type": "video" if ext in VIDEO_EXTS else "image",
                "ext": ext,
            })

    # Batch get sizes with one ls -l per directory
    for scan_dir in QUEST_SCAN_DIRS:
        quoted = scan_dir.replace("'", "'\"'\"'")
        stdout, _, _ = run_adb("shell", f"ls -l '{quoted}'", timeout=30)
        if not stdout:
            continue
        for line in stdout.splitlines():
            parts = line.split()
            # ls -l format: permissions links owner group size date time name
            if len(parts) < 8:
                continue
            try:
                size = int(parts[4])
                name = parts[-1]
            except (ValueError, IndexError):
                continue
            for f in files:
                if f["name"] == name:
                    f["size"] = size
                    break

    files.sort(key=lambda f: f["date"], reverse=True)
    print(f"  [debug] total files returning: {len(files)}")
    return files

def pull_file(remote_path, local_name):
    local_path = SAVE_DIR / local_name
    # Avoid overwrite
    stem = Path(local_name).stem
    suffix = Path(local_name).suffix
    counter = 1
    while local_path.exists():
        local_path = SAVE_DIR / f"{stem}_{counter}{suffix}"
        counter += 1
    _, stderr, code = run_adb("pull", remote_path, str(local_path), timeout=300)
    if code == 0:
        return str(local_path), None
    return None, stderr


def get_thumbnail(remote_path):
    """Pull a small preview by reading first chunk (for images) or return placeholder."""
    ext = Path(remote_path).suffix.lower()
    if ext in IMAGE_EXTS:
        # Pull entire image for thumbnail (images are small enough)
        stdout, _, code = run_adb("shell", f"cat '{remote_path}' | base64 2>/dev/null")
        if code == 0 and stdout:
            # Clean up base64 (adb may add \r)
            clean = stdout.replace("\r", "")
            mime = "image/jpeg" if ext in {".jpg", ".jpeg"} else f"image/{ext[1:]}"
            return f"data:{mime};base64,{clean}"
    return None


# ── HTML UI ──────────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Quest Gallery</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Mono:wght@300;400;500&family=Syne:wght@400;600;700;800&display=swap');

:root {
  --bg: #0a0a0f;
  --surface: #111118;
  --border: #1e1e2e;
  --accent: #7c6af7;
  --accent2: #f7a26a;
  --green: #5af78e;
  --red: #f75a7a;
  --text: #e2e0f0;
  --muted: #4a4860;
  --card: #13131c;
}

* { box-sizing: border-box; margin: 0; padding: 0; }

body {
  background: var(--bg);
  color: var(--text);
  font-family: 'Syne', sans-serif;
  min-height: 100vh;
}

/* noise texture */
body::before {
  content: '';
  position: fixed; inset: 0;
  background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 256 256' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='0.04'/%3E%3C/svg%3E");
  pointer-events: none; z-index: 0; opacity: 0.6;
}

.app { position: relative; z-index: 1; }

/* ── HEADER ── */
header {
  display: flex; align-items: center; gap: 16px;
  padding: 20px 32px;
  border-bottom: 1px solid var(--border);
  background: rgba(10,10,15,0.9);
  backdrop-filter: blur(12px);
  position: sticky; top: 0; z-index: 100;
}

.logo {
  font-size: 1.2rem; font-weight: 800;
  letter-spacing: -0.01em; color: var(--text);
}
.logo span { color: var(--accent); }

#conn-badge {
  display: flex; align-items: center; gap: 7px;
  padding: 5px 12px;
  border-radius: 20px;
  border: 1px solid var(--border);
  font-family: 'DM Mono', monospace;
  font-size: 0.68rem;
  letter-spacing: 0.05em;
  transition: all 0.3s;
}
#conn-badge .dot { width: 7px; height: 7px; border-radius: 50%; }
#conn-badge.connected { border-color: var(--green); color: var(--green); }
#conn-badge.connected .dot { background: var(--green); box-shadow: 0 0 8px var(--green); animation: blink 2s infinite; }
#conn-badge.disconnected { border-color: var(--red); color: var(--red); }
#conn-badge.disconnected .dot { background: var(--red); }
#conn-badge.checking { border-color: var(--accent); color: var(--accent); }
#conn-badge.checking .dot { background: var(--accent); animation: blink 0.8s infinite; }

@keyframes blink { 0%,100%{opacity:1} 50%{opacity:0.3} }

.header-actions { margin-left: auto; display: flex; gap: 10px; align-items: center; }

/* ── BUTTONS ── */
.btn {
  display: inline-flex; align-items: center; gap: 7px;
  padding: 8px 18px; border-radius: 8px;
  font-family: 'DM Mono', monospace; font-size: 0.75rem;
  cursor: pointer; border: none; transition: all 0.2s;
  letter-spacing: 0.04em; text-transform: uppercase; font-weight: 500;
}
.btn-primary { background: var(--accent); color: #fff; }
.btn-primary:hover { background: #9585ff; transform: translateY(-1px); box-shadow: 0 4px 20px rgba(124,106,247,0.4); }
.btn-primary:disabled { opacity: 0.3; cursor: not-allowed; transform: none; box-shadow: none; }
.btn-ghost { background: transparent; color: var(--muted); border: 1px solid var(--border); }
.btn-ghost:hover { color: var(--text); border-color: var(--muted); }
.btn-sm { padding: 5px 12px; font-size: 0.68rem; }

/* ── MAIN LAYOUT ── */
main { padding: 28px 32px; max-width: 1400px; margin: 0 auto; }

/* ── STATUS SCREENS ── */
.status-screen {
  display: flex; flex-direction: column; align-items: center;
  justify-content: center; min-height: 60vh; gap: 16px; text-align: center;
}
.status-icon { font-size: 3.5rem; margin-bottom: 8px; }
.status-title { font-size: 1.4rem; font-weight: 700; }
.status-sub { color: var(--muted); font-size: 0.85rem; line-height: 1.6; max-width: 440px; font-family: 'DM Mono', monospace; }
.status-sub a { color: var(--accent); text-decoration: none; }
.status-sub a:hover { text-decoration: underline; }

/* ── TOOLBAR ── */
.toolbar {
  display: flex; align-items: center; gap: 12px;
  margin-bottom: 24px; flex-wrap: wrap;
}
.toolbar-left { display: flex; gap: 10px; align-items: center; flex: 1; flex-wrap: wrap; }

.filter-btn {
  padding: 5px 14px; border-radius: 20px; border: 1px solid var(--border);
  background: transparent; color: var(--muted); cursor: pointer;
  font-family: 'DM Mono', monospace; font-size: 0.7rem; letter-spacing: 0.05em;
  text-transform: uppercase; transition: all 0.2s;
}
.filter-btn.active { background: var(--accent); border-color: var(--accent); color: #fff; }
.filter-btn:hover:not(.active) { border-color: var(--muted); color: var(--text); }

.count-label {
  font-family: 'DM Mono', monospace; font-size: 0.7rem; color: var(--muted);
}
.count-label span { color: var(--accent2); }

/* ── GRID ── */
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  gap: 14px;
}

.card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
  cursor: pointer;
  transition: transform 0.2s, border-color 0.2s, box-shadow 0.2s;
  position: relative;
  animation: fadeUp 0.3s ease both;
}
.card:hover { transform: translateY(-3px); border-color: var(--accent); box-shadow: 0 8px 30px rgba(124,106,247,0.15); }
.card.selected { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent); }

@keyframes fadeUp { from { opacity:0; transform:translateY(12px); } to { opacity:1; transform:translateY(0); } }

.card-thumb {
  width: 100%; aspect-ratio: 16/9;
  background: #1a1a26;
  display: flex; align-items: center; justify-content: center;
  position: relative; overflow: hidden;
}
.card-thumb img { width: 100%; height: 100%; object-fit: cover; }
.card-thumb .thumb-icon { font-size: 2rem; opacity: 0.3; }
.card-type-badge {
  position: absolute; top: 8px; left: 8px;
  background: rgba(0,0,0,0.7); border-radius: 4px;
  padding: 2px 7px; font-family: 'DM Mono', monospace;
  font-size: 0.6rem; color: #fff; letter-spacing: 0.06em;
  text-transform: uppercase;
}
.card-check {
  position: absolute; top: 8px; right: 8px;
  width: 22px; height: 22px; border-radius: 50%;
  border: 2px solid rgba(255,255,255,0.4);
  background: rgba(0,0,0,0.5);
  display: flex; align-items: center; justify-content: center;
  transition: all 0.2s;
  font-size: 0.7rem;
}
.card.selected .card-check { background: var(--accent); border-color: var(--accent); }

.card-body { padding: 10px 12px; }
.card-name {
  font-size: 0.78rem; font-weight: 600;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  margin-bottom: 4px;
}
.card-meta {
  font-family: 'DM Mono', monospace; font-size: 0.65rem;
  color: var(--muted); display: flex; justify-content: space-between;
}

/* ── DOWNLOAD BAR ── */
#dl-bar {
  position: fixed; bottom: 0; left: 0; right: 0;
  background: var(--surface);
  border-top: 1px solid var(--border);
  padding: 14px 32px;
  display: flex; align-items: center; gap: 16px;
  transform: translateY(100%);
  transition: transform 0.3s ease;
  z-index: 200;
  backdrop-filter: blur(12px);
}
#dl-bar.visible { transform: translateY(0); }

#dl-bar-info {
  font-family: 'DM Mono', monospace; font-size: 0.78rem; color: var(--text);
}
#dl-bar-info span { color: var(--accent2); }
#dl-bar-size { color: var(--muted); font-size: 0.68rem; margin-top: 2px; }

.dl-progress-wrap { flex: 1; max-width: 300px; display: none; }
.dl-progress-wrap.active { display: block; }
.dl-progress-track {
  height: 4px; background: var(--border); border-radius: 4px; overflow: hidden;
}
.dl-progress-fill {
  height: 100%; background: linear-gradient(90deg, var(--accent), var(--accent2));
  border-radius: 4px; width: 0%; transition: width 0.3s;
}
.dl-progress-label {
  font-family: 'DM Mono', monospace; font-size: 0.65rem;
  color: var(--muted); margin-top: 4px;
}

/* ── TOAST ── */
#toast {
  position: fixed; bottom: 90px; left: 50%;
  transform: translateX(-50%) translateY(20px);
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 20px;
  font-family: 'DM Mono', monospace; font-size: 0.75rem;
  opacity: 0; transition: all 0.3s; z-index: 300;
  pointer-events: none;
}
#toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }

</style>
</head>
<body>
<div class="app">

<header>
  <div class="logo">Quest<span>Gallery</span></div>
  <div id="conn-badge" class="checking">
    <div class="dot"></div>
    <span id="conn-text">CHECKING...</span>
  </div>
  <div class="header-actions">
    <button class="btn btn-ghost btn-sm" onclick="rescan()">↺ RESCAN</button>
    <button class="btn btn-ghost btn-sm" onclick="openSaveDir()">📁 SAVE FOLDER</button>
  </div>
</header>

<main>
  <!-- Status screens -->
  <div id="screen-no-adb" class="status-screen" style="display:none">
    <div class="status-icon">⚙️</div>
    <div class="status-title">ADB Not Found</div>
    <div class="status-sub">
      Download <a href="https://developer.android.com/tools/releases/platform-tools" target="_blank">Android Platform Tools</a>,
      extract it, and add the folder to your system PATH.<br><br>
      Then restart this server and reconnect your Quest.
    </div>
  </div>

  <div id="screen-no-device" class="status-screen" style="display:none">
    <div class="status-icon">🔌</div>
    <div class="status-title">No Quest Detected</div>
    <div class="status-sub">
      1. Connect your Quest 3 via USB cable<br>
      2. Put on the headset — tap <strong>Allow</strong> on the USB debugging prompt<br>
      3. In Quest settings, enable <strong>Developer Mode</strong> if you haven't<br>
      4. Click Rescan above
    </div>
  </div>

  <div id="screen-unauthorized" class="status-screen" style="display:none">
    <div class="status-icon">🥽</div>
    <div class="status-title">Put On Your Headset</div>
    <div class="status-sub">
      Your Quest is connected but waiting for permission.<br>
      Put on the headset and tap <strong>"Allow USB Debugging"</strong> on the popup,
      then click Rescan.
    </div>
  </div>

  <div id="screen-loading" class="status-screen" style="display:none">
    <div class="status-icon">🔍</div>
    <div class="status-title">Scanning Quest...</div>
    <div class="status-sub">Reading your video and screenshot folders. This may take a moment.</div>
  </div>

  <div id="screen-empty" class="status-screen" style="display:none">
    <div class="status-icon">📭</div>
    <div class="status-title">No Files Found</div>
    <div class="status-sub">No videos or images were found in the standard Quest folders.<br>Try recording something or check if your Quest has content.</div>
  </div>

  <!-- Gallery -->
  <div id="screen-gallery" style="display:none">
    <div class="toolbar">
      <div class="toolbar-left">
        <button class="filter-btn active" data-filter="all" onclick="setFilter('all', this)">ALL</button>
        <button class="filter-btn" data-filter="video" onclick="setFilter('video', this)">VIDEOS</button>
        <button class="filter-btn" data-filter="image" onclick="setFilter('image', this)">IMAGES</button>
        <div class="count-label">Showing <span id="visible-count">0</span> files</div>
      </div>
      <button class="btn btn-ghost btn-sm" onclick="selectAll()">SELECT ALL</button>
      <button class="btn btn-ghost btn-sm" onclick="clearSelection()">CLEAR</button>
    </div>
    <div class="grid" id="grid"></div>
  </div>
</main>

<!-- Download bar -->
<div id="dl-bar">
  <div>
    <div id="dl-bar-info"><span id="dl-count">0</span> files selected</div>
    <div id="dl-bar-size" class="dl-bar-size"></div>
  </div>
  <div class="dl-progress-wrap" id="dl-progress-wrap">
    <div class="dl-progress-track"><div class="dl-progress-fill" id="dl-progress-fill"></div></div>
    <div class="dl-progress-label" id="dl-progress-label"></div>
  </div>
  <div style="margin-left:auto; display:flex; gap:10px;">
    <button class="btn btn-ghost" onclick="clearSelection()">✕ CLEAR</button>
    <button class="btn btn-primary" id="dl-btn" onclick="downloadSelected()">⬇ DOWNLOAD TO PC</button>
  </div>
</div>

<div id="toast"></div>

<script>
let allFiles = [];
let selected = new Set();
let currentFilter = 'all';
let downloading = false;

// ── Init ──
async function init() {
  setBadge('checking', 'CHECKING...');
  showScreen('loading');

  const conn = await api('/api/check');
  if (conn.status === 'no_adb') { setBadge('disconnected', 'NO ADB'); showScreen('no-adb'); return; }
  if (conn.status === 'unauthorized') { setBadge('disconnected', 'UNAUTHORIZED'); showScreen('unauthorized'); return; }
  if (conn.status === 'no_device') { setBadge('disconnected', 'NO DEVICE'); showScreen('no-device'); return; }

  setBadge('connected', 'CONNECTED');
  showScreen('loading');

  const data = await api('/api/files');
  allFiles = data.files || [];

  if (allFiles.length === 0) { showScreen('empty'); return; }

  renderGallery();
  showScreen('gallery');
}

async function rescan() {
  selected.clear();
  updateDlBar();
  init();
}

// ── Render ──
function renderGallery() {
  const grid = document.getElementById('grid');
  const filtered = allFiles.filter(f => currentFilter === 'all' || f.type === currentFilter);
  document.getElementById('visible-count').textContent = filtered.length;

  grid.innerHTML = filtered.map((f, i) => `
    <div class="card ${selected.has(f.path) ? 'selected' : ''}"
         data-path="${escHtml(f.path)}"
         style="animation-delay:${Math.min(i * 0.03, 0.5)}s">
      <div class="card-thumb">
        ${f.thumb
          ? `<img src="${f.thumb}" loading="lazy">`
          : `<div class="thumb-icon">${f.type === 'video' ? '🎬' : '🖼️'}</div>`}
        <div class="card-type-badge">${f.ext.slice(1)}</div>
        <div class="card-check">${selected.has(f.path) ? '✓' : ''}</div>
      </div>
      <div class="card-body">
        <div class="card-name" title="${escHtml(f.name)}">${escHtml(f.name)}</div>
        <div class="card-meta">
          <span>${formatBytes(f.size)}</span>
          <span>${f.date.slice(0,10)}</span>
        </div>
      </div>
    </div>
  `).join('');

  // Attach click handlers via JS so path with spaces/quotes is never in HTML
  grid.querySelectorAll('.card').forEach(card => {
    card.addEventListener('click', () => toggleSelect(card.dataset.path));
  });
}

function setFilter(f, btn) {
  currentFilter = f;
  document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  renderGallery();
}

function toggleSelect(path) {
  if (selected.has(path)) selected.delete(path);
  else selected.add(path);
  updateDlBar();
  // Update just this card
  renderGallery();
}

function selectAll() {
  const filtered = allFiles.filter(f => currentFilter === 'all' || f.type === currentFilter);
  filtered.forEach(f => selected.add(f.path));
  updateDlBar(); renderGallery();
}

function clearSelection() {
  selected.clear();
  updateDlBar(); renderGallery();
}

function updateDlBar() {
  const bar = document.getElementById('dl-bar');
  const count = selected.size;
  document.getElementById('dl-count').textContent = count;

  // Total size
  const totalBytes = [...selected].reduce((sum, path) => {
    const f = allFiles.find(x => x.path === path);
    return sum + (f ? f.size : 0);
  }, 0);
  document.getElementById('dl-bar-size').textContent = count > 0 ? formatBytes(totalBytes) + ' total' : '';

  if (count > 0) bar.classList.add('visible');
  else bar.classList.remove('visible');
}

// ── Download ──
async function downloadSelected() {
  if (downloading || selected.size === 0) return;
  downloading = true;
  document.getElementById('dl-btn').disabled = true;

  const paths = [...selected];
  const prog = document.getElementById('dl-progress-wrap');
  const fill = document.getElementById('dl-progress-fill');
  const label = document.getElementById('dl-progress-label');
  prog.classList.add('active');

  let done = 0;
  let errors = 0;

  for (const path of paths) {
    const name = path.split('/').pop();
    label.textContent = `Downloading ${name}...`;
    fill.style.width = `${(done / paths.length) * 100}%`;

    const res = await api('/api/pull', { method: 'POST', body: JSON.stringify({ path }) });
    if (res.ok) done++;
    else { errors++; console.error('Failed:', path, res.error); }
  }

  fill.style.width = '100%';
  label.textContent = `Done — ${done} saved, ${errors} failed`;

  setTimeout(() => {
    prog.classList.remove('active');
    fill.style.width = '0%';
    downloading = false;
    document.getElementById('dl-btn').disabled = false;
  }, 3000);

  toast(errors === 0
    ? `✓ ${done} file${done !== 1 ? 's' : ''} saved to quest_downloads/`
    : `⚠ ${done} saved, ${errors} failed`);
}

// ── Utils ──
async function api(url, opts = {}) {
  opts.headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  const r = await fetch(url, opts);
  return r.json();
}

async function openSaveDir() {
  await fetch('/api/open_save_dir');
}

function showScreen(name) {
  ['no-adb','no-device','unauthorized','loading','empty','gallery'].forEach(s => {
    const el = document.getElementById(`screen-${s}`);
    if (el) el.style.display = s === name ? (s === 'gallery' ? 'block' : 'flex') : 'none';
  });
}

function setBadge(cls, text) {
  const b = document.getElementById('conn-badge');
  b.className = `${cls}`;
  document.getElementById('conn-text').textContent = text;
  b.id = 'conn-badge'; // keep id
}

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 4000);
}

function formatBytes(b) {
  if (!b) return '—';
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b/1024).toFixed(1) + ' KB';
  if (b < 1073741824) return (b/1048576).toFixed(1) + ' MB';
  return (b/1073741824).toFixed(2) + ' GB';
}

function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

init();
</script>
</div>
</body>
</html>
"""


# ── HTTP server ───────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/" or path == "/index.html":
            self._send(200, "text/html; charset=utf-8", HTML.encode())

        elif path == "/api/check":
            result = check_adb()
            self._json(result)

        elif path == "/api/files":
            files = list_files()
            # Attach thumbnails for images
            for f in files:
                if f["type"] == "image":
                    f["thumb"] = get_thumbnail(f["path"])
                else:
                    f["thumb"] = None
            self._json({"files": files})

        elif path == "/api/open_save_dir":
            abs_path = str(SAVE_DIR.resolve())
            if sys.platform == "win32":
                os.startfile(abs_path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", abs_path])
            else:
                subprocess.Popen(["xdg-open", abs_path])
            self._json({"ok": True})

        else:
            self._send(404, "text/plain", b"Not found")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/api/pull":
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length))
            remote_path = body.get("path", "")
            if not remote_path:
                self._json({"ok": False, "error": "No path"})
                return
            local_name = Path(remote_path).name
            saved, err = pull_file(remote_path, local_name)
            if saved:
                self._json({"ok": True, "saved": saved})
            else:
                self._json({"ok": False, "error": err})
        else:
            self._send(404, "text/plain", b"Not found")

    def _send(self, code, ct, body):
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data):
        self._send(200, "application/json", json.dumps(data).encode())

    def log_message(self, fmt, *args):
        code = args[1] if len(args) > 1 else "?"
        req  = args[0].split() if args else []
        if len(req) >= 2:
            print(f"  {req[0]} {req[1]}  [{code}]")


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    url = f"http://localhost:{PORT}"
    print("=" * 52)
    print("  QUEST GALLERY")
    print("=" * 52)
    print(f"  Saving downloads to: {SAVE_DIR.resolve()}")
    print(f"  Opening browser at:  {url}")
    print()
    print("  Make sure your Quest 3 is plugged in via USB")
    print("  and USB Debugging is enabled in Developer Mode.")
    print()
    print("  Press Ctrl+C to stop.")
    print("=" * 52)

    server = HTTPServer(("localhost", PORT), Handler)
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Server stopped.")
