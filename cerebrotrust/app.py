"""``cerebro app``: the viewer in its own desktop window, with no new dependencies.

It serves the viewer on a fixed loopback port and opens it in a Chromium-family
browser (Chrome, Edge, Chromium, Brave) in app mode: its own window and dock or
taskbar icon, no tabs or address bar. A dedicated browser profile keeps the
analyst's own cookies and extensions out of it and makes the window a separate
process, so closing it stops the server. With no Chromium-family browser it
opens the default browser instead.

``CEREBRO_BROWSER`` picks the browser binary and ``CEREBRO_BROWSER_ARGS`` adds
flags to it.

The viewer also serves a web app manifest and icons, so Chrome and Edge offer
"Install Cerebrotrust" and Safari offers "Add to Dock". Installed apps
remember the address, port included: keep the port fixed (default 8765).
"""

from __future__ import annotations

import os
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import zlib
from pathlib import Path
from typing import Any

MANIFEST = {
    "name": "Cerebrotrust", "short_name": "Cerebrotrust", "start_url": "/", "scope": "/",
    "display": "standalone", "background_color": "#f7f6f2", "theme_color": "#3d4fb8",
    "description": "Local traces, evals and reports for AI apps",
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png",
               "purpose": "any maskable"}],
}

_MAC = ["Google Chrome", "Microsoft Edge", "Chromium", "Brave Browser"]
_WIN = [r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe",
        r"BraveSoftware\Brave-Browser\Application\brave.exe"]
_LINUX = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
          "microsoft-edge", "microsoft-edge-stable", "brave-browser"]


def find_browser() -> str | None:
    """A Chromium-family browser binary, or None."""
    env = os.environ.get("CEREBRO_BROWSER")
    if env:
        return env
    if sys.platform == "darwin":
        for name in _MAC:
            for root in ("/Applications", str(Path.home() / "Applications")):
                p = Path(root) / f"{name}.app" / "Contents" / "MacOS" / name
                if p.exists():
                    return str(p)
        return None
    if sys.platform.startswith("win"):
        for base in filter(None, (os.environ.get("PROGRAMFILES"),
                                  os.environ.get("PROGRAMFILES(X86)"),
                                  os.environ.get("LOCALAPPDATA"))):
            for rel in _WIN:
                p = Path(base) / rel
                if p.exists():
                    return str(p)
        return None
    for name in _LINUX:
        found = shutil.which(name)
        if found:
            return found
    return None


def app_command(browser: str, url: str, profile: Path) -> list[str]:
    extra = shlex.split(os.environ.get("CEREBRO_BROWSER_ARGS", ""))
    return [browser, f"--app={url}", f"--user-data-dir={profile}", "--no-first-run",
            "--no-default-browser-check", "--window-size=1400,900", *extra]


def profile_dir() -> Path:
    return Path(os.environ.get("CEREBRO_HOME") or Path.home() / ".cerebrotrust") / "app-profile"


# ------------------------------------------------------------------ icons

def _png(size: int) -> bytes:
    """The icon: an indigo rounded square with a light ring and dot, drawn without Pillow."""
    bg, fg, clear = (0x3d, 0x4f, 0xb8, 255), (0xf7, 0xf6, 0xf2, 255), (0, 0, 0, 0)
    c = (size - 1) / 2
    r_corner = size * 0.22
    ring_out, ring_in, dot = size * 0.30, size * 0.21, size * 0.08
    rows = []
    for y in range(size):
        row = bytearray(b"\x00")
        for x in range(size):
            # rounded-square mask
            dx = max(abs(x - c) - (c - r_corner), 0)
            dy = max(abs(y - c) - (c - r_corner), 0)
            if dx * dx + dy * dy > r_corner * r_corner:
                row += bytes(clear)
                continue
            d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5
            row += bytes(fg if (ring_in <= d <= ring_out or d <= dot) else bg)
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


_ICONS: dict[int, bytes] = {}


def icon(size: int) -> bytes:
    if size not in _ICONS:
        _ICONS[size] = _png(size)
    return _ICONS[size]


# ------------------------------------------------------------------ run

def _already_serving(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "api/projects", timeout=2) as r:
            return r.status == 200 and r.headers.get("server", "").startswith("cerebro")
    except OSError:
        return False


def run(store: Any, port: int = 8765, browser: str | None = None,
        open_window: bool = True) -> int:
    from .server import serve
    url = f"http://127.0.0.1:{port}/"
    server = None
    if _already_serving(url):
        print(f"cerebro viewer already running on {url}; opening a window on it")
    else:
        try:
            server = serve(store, port, "127.0.0.1")
        except OSError as e:
            print(f"cerebro app: port {port} is taken by another program ({e}). Pick another "
                  "with --port; an installed app remembers the port it was installed from.",
                  file=sys.stderr)
            return 2
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"cerebro viewer on {url}  (store: {store.path})")
    if not open_window:
        return _wait(server)
    exe = browser or find_browser()
    if not exe:
        print("No Chrome, Edge, Chromium or Brave found; opening the default browser. "
              "In Safari use File > Add to Dock for an app window. Ctrl-C stops the server.")
        webbrowser.open(url)
        return _wait(server)
    profile = profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(app_command(exe, url, profile), stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError as e:
        print(f"Could not start {exe} ({e}); opening the default browser instead. "
              "Ctrl-C stops the server.", file=sys.stderr)
        webbrowser.open(url)
        return _wait(server)
    print("App window open. Closing it stops the server.")
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
    if server:
        server.shutdown()
    return 0


def _wait(server: Any) -> int:
    if server is None:
        return 0
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()
    return 0
