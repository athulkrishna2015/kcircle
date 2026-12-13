#!/usr/bin/env python3
"""
kcircle - Circle to Search for KDE Plasma (Wayland), overlay-only.

Trigger -> screen freezes -> draw a box -> results appear in a small
always-on-top panel. No browser is launched; Lens is queried over its
native Protobuf endpoint via chrome-lens-py.

  OCR text and translation render natively in the panel. "Visual matches"
  is the one thing that opens a browser, since Lens visual search is
  inherently a web product.
"""

import asyncio
import atexit
import itertools
import math
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from PyQt6.QtCore import (
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSharedMemory,
    Qt,
    QThread,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QDesktopServices,
    QFont,
    QGuiApplication,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QRegion,
    QShortcut,
)
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

try:
    from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    HAVE_WEBENGINE = True
except Exception:                                    # noqa: BLE001
    QWebEnginePage = None
    QWebEngineSettings = None
    QWebEngineView = None
    HAVE_WEBENGINE = False


# ----------------------------------------------------------------- config

PANEL_W, PANEL_H = 460, 520
MIN_PANEL_W, MIN_PANEL_H = 320, 260
MAX_PANEL_W, MAX_PANEL_H = 4000, 4000
DARK = "#1c1b22"
PANEL_BG = "#232228"
FG = "#e6e1e5"
ACCENT = "#d78ce0"
MUTED = "#9a96a0"

_tmpdir = None
_capture_seq = itertools.count(1)
_crop_seq = itertools.count(1)
_upload_seq = itertools.count(1)
_RELAUNCH_REQUESTS = queue.SimpleQueue()
# No /tmp fallback: with XDG_RUNTIME_DIR unset the predictable path in a
# world-writable sticky directory could be pre-planted by another user, and
# the launcher would happily hand its "new search" to their listener. The
# QLocalServer IPC path still works without the relay, so disable it instead.
_RELAY_SOCKET = (
    os.path.join(os.environ["XDG_RUNTIME_DIR"], f"kcircle-{os.getuid()}.sock")
    if os.environ.get("XDG_RUNTIME_DIR") else None
)
# Only the process that bound the relay socket may remove it. The atexit
# handler is registered at import time, so without this guard a second
# instance that merely hands off to the resident one (or a short-lived
# import, e.g. the test suite) deletes the live instance's socket file on
# exit and silently breaks the fast launcher path until the next restart.
_RELAY_OWNED = False
_RELAY_IDENTITY = None          # (st_dev, st_ino) of the file we bound


def _relay_ping(path) -> bool:
    """True when something is accepting connections on the relay socket."""
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.2)
        probe.connect(path)
        probe.close()
        return True
    except OSError:
        return False


def _start_relay_socket() -> None:
    """Accept fast relaunch requests without importing Qt in the client."""
    global _RELAY_OWNED
    if _RELAY_SOCKET is None:
        if logg:
            logg.debug("relay disabled: XDG_RUNTIME_DIR is not set")
        return
    if _relay_ping(_RELAY_SOCKET):
        # A live instance is serving it (startup race): leave its socket —
        # and its token check — alone rather than unlinking it from under it.
        if logg:
            logg.warning("relay socket already served; leaving it in place")
        return
    try:
        os.unlink(_RELAY_SOCKET)
    except FileNotFoundError:
        pass
    except OSError:
        return

    def serve():
        global _RELAY_OWNED, _RELAY_IDENTITY
        try:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            # Tighten umask around bind so the socket is never briefly
            # world-connectable between bind() and chmod().
            old_umask = os.umask(0o077)
            try:
                server.bind(_RELAY_SOCKET)
            finally:
                os.umask(old_umask)
            os.chmod(_RELAY_SOCKET, 0o600)
            server.listen(8)
            st = os.stat(_RELAY_SOCKET)
            _RELAY_IDENTITY = (st.st_dev, st.st_ino)
        except OSError as exc:
            if logg:
                logg.debug("relay socket unavailable: %s", exc)
            return
        _RELAY_OWNED = True
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            try:
                conn.settimeout(0.35)
                token = conn.recv(64)
            except OSError:
                token = b""
            conn.close()
            # Token check: pings and stray connections must not trigger a
            # capture; only the launcher's "new-search" does.
            if token.startswith(b"new-search"):
                _RELAUNCH_REQUESTS.put(True)

    threading.Thread(target=serve, name="kcircle-relay", daemon=True).start()


def _stop_relay_socket() -> None:
    if not _RELAY_OWNED or _RELAY_SOCKET is None:
        return
    if _RELAY_IDENTITY is not None:
        try:
            st = os.stat(_RELAY_SOCKET)
            if (st.st_dev, st.st_ino) != _RELAY_IDENTITY:
                return      # a replacement bound its own socket here since
        except OSError:
            return
    try:
        os.unlink(_RELAY_SOCKET)
    except FileNotFoundError:
        pass
    except OSError:
        pass


atexit.register(_stop_relay_socket)


def _config_dir() -> str:
    """$XDG_CONFIG_HOME/kcircle (default ~/.config/kcircle), created on
    demand with owner-only permissions. Single source of truth so the probe
    cache, settings, geometry and log never drift apart."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    d = os.path.join(base, "kcircle")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _remove_tmp_file(path) -> None:
    """Unlink one of this run's scratch files — and nothing else.

    The realpath containment check means a stale panel can never delete a
    path outside our own mkdtemp directory (e.g. a user's screenshot that
    merely shares a filename).
    """
    if not path or not _tmpdir:
        return
    try:
        root = os.path.realpath(_tmpdir)
        if os.path.commonpath([os.path.realpath(path), root]) != root:
            return
        os.unlink(path)
    except (OSError, ValueError):
        pass


def _cleanup_tmpdir() -> None:
    """Remove this run's scratch directory on exit.

    Captures and crops are only ever needed for the life of the process, and
    without this every launch would leave a kcircle-* directory in /tmp forever.
    """
    if _tmpdir:
        shutil.rmtree(_tmpdir, ignore_errors=True)


atexit.register(_cleanup_tmpdir)


def _webengine_signature() -> str:
    """Identify the Qt/PyQt6 combination in use.

    The probe verdict depends on these, so a change to any of them re-probes.
    """
    try:
        from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR
        qt, pyqt = QT_VERSION_STR, PYQT_VERSION_STR
    except Exception:                                # noqa: BLE001
        qt = pyqt = "?"
    return f"py{sys.version_info.major}.{sys.version_info.minor}|qt{qt}|pyqt{pyqt}"


def _probe_cache_path() -> str:
    return os.path.join(_config_dir(), "webengine.json")


def _cached_webengine_ok():
    """Previous verdict, or None if unknown or stale."""
    import json

    try:
        with open(_probe_cache_path()) as fh:
            data = json.load(fh)
        if data.get("sig") == _webengine_signature():
            return bool(data.get("ok"))
    except Exception:                                # noqa: BLE001
        pass
    return None


def _write_json_atomic(path: str, data) -> None:
    """Write JSON via a temp file + rename, so an interrupted write can never
    leave a half-written settings/geometry/probe file behind for the next
    launch to choke on (crash, SIGKILL, full disk)."""
    import json

    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cache_webengine(ok: bool) -> None:
    try:
        _write_json_atomic(_probe_cache_path(),
                           {"sig": _webengine_signature(), "ok": bool(ok)})
    except Exception:                                # noqa: BLE001
        pass


def webengine_is_healthy(force: bool = False) -> bool:
    """Probe WebEngine in a subprocess.

    Importing the bindings is not enough: constructing a QWebEngineView can
    hard-abort the process (seen with Arch's python-pyqt6 6.11.0 against
    qt6 6.11.2, where the bindings and the runtime are a patch apart). A
    SIGABRT cannot be caught, so the only safe check is to try it out of
    process and degrade to OCR-only if it dies.

    The verdict is cached against the Qt/PyQt6 versions. Booting QtWebEngine in
    a subprocess costs ~3s, and whether it loads is a property of the
    installed Qt rather than of this launch - so it is paid once, not every
    time. KCIRCLE_REPROBE=1 forces a fresh check.
    """
    if not HAVE_WEBENGINE:
        return False
    if not force and os.environ.get("KCIRCLE_REPROBE") != "1":
        cached = _cached_webengine_ok()
        if cached is not None:
            if logg:
                logg.debug("webengine probe: cached verdict %s", cached)
            return cached

    probe = (
        "import sys;"
        "from PyQt6.QtWidgets import QApplication;"
        "from PyQt6.QtCore import QTimer;"
        "from PyQt6.QtWebEngineWidgets import QWebEngineView;"
        "app=QApplication(sys.argv[:1]);v=QWebEngineView();v.resize(400,300);"
        "v.page().profile().setHttpUserAgent('probe');"
        "v.setHtml('<html><body>probe</body></html>');"
        "QTimer.singleShot(900, app.quit);app.exec()"
    )
    ok = False
    inconclusive = False
    try:
        # ~3 s is normal; 20 s is generous. This runs synchronously on the
        # GUI thread (from show_panel), so a 60 s hang froze the whole app.
        r = subprocess.run([sys.executable, "-c", probe],
                           capture_output=True, timeout=20, check=False)
        ok = r.returncode == 0
        if not ok and logg:
            err = (r.stderr or b"").decode(errors="replace").strip().splitlines()
            logg.debug("webengine probe failed rc=%s: %s", r.returncode,
                       err[-1] if err else "(no stderr)")
    except subprocess.TimeoutExpired:
        # A hang says nothing about whether WebEngine works — the machine
        # may simply have been busy. Report unhealthy for this launch but
        # do NOT cache it as a permanent verdict for this Qt signature.
        inconclusive = True
        if logg:
            logg.debug("webengine probe timed out; not caching the verdict")
    except Exception:                                # noqa: BLE001
        ok = False
    if not inconclusive:
        _cache_webengine(ok)
    return ok


# The probe above spawns Chromium in a subprocess and can take seconds on a
# cold cache. Running it synchronously inside show_panel froze the GUI
# thread for its whole duration (up to the 20 s timeout on a hang). It now
# runs on a background thread started at app startup / first capture, so by
# the time the user finishes drawing the verdict is normally already in.
# show_panel only waits for a probe that is still running (instant pick on
# a cold cache), which is strictly less blocking than before.
_WEBENGINE_VERDICT = None
_WEBENGINE_DONE = threading.Event()
_WEBENGINE_LOCK = threading.Lock()
_WEBENGINE_STARTED = False


def _start_webengine_probe() -> None:
    """Kick off the subprocess probe in the background, at most once."""
    global _WEBENGINE_STARTED, _WEBENGINE_VERDICT
    if not HAVE_WEBENGINE or os.environ.get("KCIRCLE_REPROBE") == "1":
        return
    with _WEBENGINE_LOCK:
        if _WEBENGINE_STARTED or _WEBENGINE_VERDICT is not None:
            return
        _WEBENGINE_STARTED = True

    def _run():
        global _WEBENGINE_VERDICT
        try:
            _WEBENGINE_VERDICT = webengine_is_healthy()
        except Exception:                            # noqa: BLE001
            _WEBENGINE_VERDICT = False
        _WEBENGINE_DONE.set()

    threading.Thread(target=_run, name="kcircle-webengine-probe",
                     daemon=True).start()


def _webengine_verdict(timeout=25.0):
    """True/False once known; None only if still unknown after `timeout`.

    KCIRCLE_REPROBE=1 bypasses the background verdict and probes
    synchronously, exactly as before.
    """
    if not HAVE_WEBENGINE:
        return False
    if os.environ.get("KCIRCLE_REPROBE") == "1":
        return webengine_is_healthy()
    if _WEBENGINE_VERDICT is not None:
        return _WEBENGINE_VERDICT
    _start_webengine_probe()
    _WEBENGINE_DONE.wait(timeout)
    return _WEBENGINE_VERDICT


def _log_path():
    return os.path.join(_config_dir(), "kcircle.log")


def _log_level_and_path(level="info"):
    """Resolve (level, path) from KCIRCLE_LOG.

    Accepts a level name ("debug", "info", ...), a numeric level, or a
    filesystem path (containing a separator or ending in .log), in which
    case the level falls back to the `level` argument. Anything else is
    treated as the default file at the requested level.
    """
    import logging

    raw = str(os.environ.get("KCIRCLE_LOG") or level)

    def as_level(value):
        value = str(value).upper()
        if value.isdigit():
            return int(value)
        got = getattr(logging, value, None)
        return got if isinstance(got, int) else None

    lvl = as_level(raw)
    if lvl is not None:
        return lvl, _log_path()
    if os.sep in raw or raw.endswith(".log"):
        lvl = as_level(level)
        return (lvl if lvl is not None else logging.INFO), \
            os.path.expanduser(raw)
    return logging.INFO, _log_path()


def setup_logging(level="info"):
    """File + stderr logging.

    KCIRCLE_LOG=debug turns on verbose tracing; KCIRCLE_LOG=<path> overrides
    the file (creating its parent directory if needed). The log is trimmed
    to 512 KB so it cannot grow without bound.
    """
    import logging
    from logging.handlers import RotatingFileHandler

    lvl, path = _log_level_and_path(level)
    root = logging.getLogger("kcircle")
    root.setLevel(lvl)
    # idempotent: calling setup_logging twice must not double every line.
    # Close removed file handlers so repeated calls do not leak descriptors.
    for h in list(root.handlers):
        root.removeHandler(h)
        if isinstance(h, logging.FileHandler):
            try:
                h.close()
            except Exception:                        # noqa: BLE001
                pass
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                            "%H:%M:%S")
    parent = os.path.dirname(path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            path = _log_path()       # blocked custom path: fall back, never crash
    try:
        # Rotation alone bounds the file. (A manual truncate here used to
        # wipe the resident instance's log whenever a second, handing-off
        # process ran setup_logging before its single-instance check.)
        fh = RotatingFileHandler(path, maxBytes=512 * 1024, backupCount=1)
        fh.setFormatter(fmt)
        root.addHandler(fh)
        try:
            os.chmod(path, 0o600)    # logs can contain OCR text/URLs
        except OSError:
            pass
    except Exception:                                # noqa: BLE001
        pass
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
    root.addHandler(sh)
    logg = logging.getLogger("kcircle")
    logg.debug("logging initialised -> %s (%s)", path, lvl)
    return logg


logg = None


# ----------------------------------------------------------------- capture

CAPTURE_SCOPES = ["select", "window", "screen"]


def _safe_int(value, default):
    """int(value), or `default` for anything unparseable (None, strings,
    NaN/inf, …). Hand-edited JSON must never crash startup."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def clamp_panel_size(w, h) -> tuple:
    """Clamp a restored panel size into a sane range.

    A corrupt or hand-edited geometry.json could otherwise resize the panel to
    an unusable (or off-screen) size.
    """
    return (max(MIN_PANEL_W,
                min(_safe_int(w, PANEL_W), MAX_PANEL_W)),
            max(MIN_PANEL_H,
                min(_safe_int(h, PANEL_H), MAX_PANEL_H)))


def _virtual_desktop() -> QRect:
    """Geometry covering every screen, matching a full-desktop capture."""
    screens = QGuiApplication.screens()
    if not screens:
        return QRect(0, 0, 1920, 1080)
    rect = QRect(screens[0].geometry())
    for s in screens[1:]:
        rect = rect.united(s.geometry())
    return rect


def _mixed_scale_reason(screens=None):
    """Why the single spanning overlay cannot map this layout, or None.

    One fullscreen window stretched over the united geometry with one
    affine normalised->device mapping is only correct when every output
    shares one scale factor and the outputs tile a rectangle. Mixed DPI
    (e.g. 1920@1.0 beside 2560@1.5) shifts every selection on the
    differently-scaled output by hundreds of device pixels, and an
    L-shaped layout invents gap rectangles that correspond to no pixels.
    Per-screen overlays (see _compute_screen_slices) handle both cases
    properly; this helper only explains the fallback when slice derivation
    fails validation, and the legacy single-overlay path under
    KCIRCLE_ALLOW_MIXED_DPI=1.
    """
    if screens is None:
        screens = QGuiApplication.screens()
    if len(screens) < 2:
        return None
    scales = sorted({round(float(s.devicePixelRatio()), 3) for s in screens})
    if len(scales) > 1:
        return f"outputs have different scale factors {scales}"
    rects = [QRect(s.geometry()) for s in screens]
    union = rects[0]
    total = 0
    for r in rects:
        union = union.united(r)
        total += r.width() * r.height()
    if total != union.width() * union.height():
        return "outputs do not tile a rectangle (gap/overlap regions exist)"
    return None


def _compute_screen_slices(screens, shot_w, shot_h):
    """Device-pixel rect of each output inside a full-desktop capture.

    Returns [(x, y, w, h), ...] aligned with `screens`, or None when the
    layout cannot be derived/validated (caller then fails loudly or uses
    the legacy single-overlay path under KCIRCLE_ALLOW_MIXED_DPI=1).

    Model: each output contributes logical-size * its own scale device
    pixels, packed edge-adjacent in device space wherever the logical
    layout is edge-adjacent (the KWin/spectacle stitching for ordinary
    side-by-side and stacked arrangements, including L-shapes and
    mirrored outputs). Positions are propagated over the adjacency graph
    from an anchor output, normalised to the origin, and finally
    VALIDATED against the actual capture size: a compositor that stitches
    differently yields a canvas mismatch and None, never a silent offset.
    """
    if not screens or shot_w <= 0 or shot_h <= 0:
        return None
    if len(screens) == 1:
        return [(0, 0, int(shot_w), int(shot_h))]

    infos = []
    for s in screens:
        g = QRect(s.geometry())
        dpr = float(s.devicePixelRatio()) or 1.0
        infos.append({
            "rect": g, "dpr": dpr,
            "dw": round(g.width() * dpr), "dh": round(g.height() * dpr),
            "pos": None,
        })

    def overlaps_y(a, b):
        return a.top() <= b.bottom() and b.top() <= a.bottom()

    def overlaps_x(a, b):
        return a.left() <= b.right() and b.left() <= a.right()

    anchor = min(range(len(infos)),
                 key=lambda i: (infos[i]["rect"].y(), infos[i]["rect"].x()))
    infos[anchor]["pos"] = (0.0, 0.0)

    for _ in range(len(infos) + 1):
        progressed = False
        for info in infos:
            if info["pos"] is None:
                continue
            gi, (ix, iy) = info["rect"], info["pos"]
            for other in infos:
                if other["pos"] is not None:
                    continue
                gj = other["rect"]
                dprj = other["dpr"]
                placed = None
                if gj == gi:                       # mirrored output
                    placed = (ix, iy)
                elif gj.left() == gi.right() + 1 and overlaps_y(gi, gj):
                    placed = (ix + info["dw"], iy + (gj.top() - gi.top()) * dprj)
                elif gi.left() == gj.right() + 1 and overlaps_y(gi, gj):
                    placed = (ix - other["dw"], iy + (gj.top() - gi.top()) * dprj)
                elif gj.top() == gi.bottom() + 1 and overlaps_x(gi, gj):
                    placed = (ix + (gj.left() - gi.left()) * dprj, iy + info["dh"])
                elif gi.top() == gj.bottom() + 1 and overlaps_x(gi, gj):
                    placed = (ix + (gj.left() - gi.left()) * dprj, iy - other["dh"])
                if placed is not None:
                    other["pos"] = placed
                    progressed = True
        if not progressed:
            break

    if any(info["pos"] is None for info in infos):
        return None
    min_x = min(info["pos"][0] for info in infos)
    min_y = min(info["pos"][1] for info in infos)
    rects = [(round(info["pos"][0] - min_x), round(info["pos"][1] - min_y),
              info["dw"], info["dh"]) for info in infos]
    canvas_w = max(x + w for x, _y, w, _h in rects)
    canvas_h = max(y + h for _x, y, _w, h in rects)
    if abs(canvas_w - shot_w) > 2 or abs(canvas_h - shot_h) > 2:
        return None
    return rects


def _capture_ratio(shot_path, desktop=None) -> float:
    """Capture pixels per logical (device-independent) screen pixel.

    This is the number that has to be right, and it must not be taken from Qt.

    On a scaled display Qt reports coordinates in device-independent units (a
    1920x1080 panel at 1.2x is 1600x900 as far as Qt is concerned) while
    spectacle captures real device pixels (1920x1080). Mixing the two offsets
    everything by exactly the scale factor, which is how the overlay ends up
    not quite covering the screen and leaves a live strip - with a second copy
    of the panel - showing underneath it.

    Deriving the ratio from the two things actually in hand, the captured image
    and the virtual geometry, avoids trusting Qt's reported devicePixelRatio,
    which is not reliable under Wayland/XWayland.
    """
    desktop = desktop or _virtual_desktop()
    try:
        from PIL import Image
        with Image.open(shot_path) as im:
            width = im.width
    except Exception:                                # noqa: BLE001
        return 1.0
    if not width or not desktop.width():
        return 1.0
    return float(width) / float(desktop.width())


def _spectacle_env() -> dict:
    """Environment for the spectacle child process.

    spectacle is its own Qt application. If the caller's environment pins a Qt
    platform (QT_QPA_PLATFORM=offscreen in tests, or a nested/minimal session),
    the child inherits it and silently captures nothing while still exiting 0.
    Strip the Qt platform selection so spectacle uses the real session.
    """
    # Exact name only: QT_QPA_PLATFORMTHEME / _PLUGIN_PATH are legitimate
    # settings a custom-Qt spectacle may need, and stripping the prefix
    # family broke those setups.
    return {k: v for k, v in os.environ.items()
            if k != "QT_QPA_PLATFORM"}


def _looks_like_png(path: str) -> bool:
    """True only for a structurally complete PNG.

    The 8-byte signature alone accepts a file spectacle was killed halfway
    through writing (header + partial IDAT), which then fails much later
    inside the overlay/crop with a misleading error. Pillow's verify()
    walks the chunk structure without decoding pixel data, so it stays
    cheap on a 4K frame.
    """
    try:
        with open(path, "rb") as fh:
            if fh.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
        from PIL import Image
        with Image.open(path) as im:
            if im.width <= 0 or im.height <= 0:
                return False
            im.verify()
        return True
    except Exception:                                # noqa: BLE001
        return False


def capture(scope: str = "select") -> str:
    """Grab the screen. Returns a PNG path.

    scope="select"  full screen; the user then draws the region
    scope="window"  the active window only
    scope="screen"  the whole screen, no selection step

    spectacle is used because it is KDE's own capture path and is already
    authorised in-session; the ScreenShot2 D-Bus route additionally needs a
    X-KDE-DBUS-Restricted-Interfaces .desktop entry and a compositor restart.
    """
    global _tmpdir
    if _tmpdir is None:
        _tmpdir = tempfile.mkdtemp(prefix="kcircle-")
    # A fresh path per capture: reusing one filename means a cancelled
    # re-capture silently overwrites the screenshot a restored panel still
    # points at.
    path = os.path.join(_tmpdir, f"screen-{next(_capture_seq)}.png")

    spectacle = shutil.which("spectacle")
    if not spectacle:
        raise RuntimeError("spectacle not found - cannot capture the screen")

    flag = {"select": "-f", "window": "-a", "screen": "-f"}.get(scope, "-f")
    env = _spectacle_env()
    last = "no output"
    # spectacle occasionally returns before the file is flushed, so verify and
    # try once more rather than surfacing a hard failure for a transient miss.
    for _ in range(2):
        # Never let a leftover partial file from a previous attempt (or a
        # recycled path) pass as this attempt's result.
        try:
            os.unlink(path)
        except OSError:
            pass
        try:
            r = subprocess.run(
                [spectacle, "-b", "-n", flag, "-o", path],
                check=False, capture_output=True, timeout=30, env=env,
            )
        except subprocess.TimeoutExpired as exc:
            last = f"spectacle timed out after {exc.timeout:g}s"
            continue
        if r.returncode != 0:
            last = (r.stderr or b"").decode(errors="replace").strip().splitlines()
            last = last[-1] if last else f"exit {r.returncode}"
        # Size alone is not proof: a spectacle killed mid-write leaves a
        # non-empty but truncated PNG that would fail later, far from the
        # cause. Require the PNG signature before accepting the capture.
        if (os.path.exists(path) and os.path.getsize(path) > 0
                and _looks_like_png(path)):
            if logg:
                logg.debug("captured scope=%s -> %s (%d bytes)",
                           scope, path, os.path.getsize(path))
            return path
        last = last if r.returncode != 0 else "spectacle produced no file"

    raise RuntimeError(f"capture failed for scope={scope}: {last}")


# ------------------------------------------------------------ object detection

# Object boxes are proposed locally, before the user moves the mouse, so that a
# single click lands on a thing instead of needing a careful drag. This is the
# desktop stand-in for the on-device pre-segmentation Circle to Search does
# while the screen is still freezing.
#
# Everything here is a heuristic on the frozen PNG. It has no model and no
# network: it finds visually coherent rectangles (cards, images, buttons, text
# blocks, icons) and hands them to the overlay as tap targets. When it finds
# nothing useful the overlay silently falls back to drag-only selection, so a
# bad guess can never block a selection the user is drawing by hand.

# Work at a fraction of the capture: detection only needs to place a box around
# a subject, and a 1080p pass costs far more time for no extra accuracy.
OBJ_WORK_W = 480

# An "object" has to be big enough to be worth searching and small enough not to
# be the whole desktop. Both bounds are fractions of the screen area.
OBJ_MIN_AREA = 0.0015          # 0.15% - a small icon
OBJ_MAX_AREA = 0.45            # 45% - a photo, but not the page

# Ignore regions thinner than this many pixels at work scale. UI hairlines and
# 1px dividers produce a huge number of degenerate boxes otherwise.
OBJ_MIN_SIDE = 14

# Edge threshold on the 0..255 FIND_EDGES output. Low enough to catch a glyph
# or a hairline border, high enough to ignore compression noise in flat areas.
OBJ_EDGE_T = 22

# Dilation radius in work pixels. Two is enough to weld the gaps between the
# strokes of a word or an icon into one blob.
OBJ_DILATE = 2

# A row or column counts as a gutter when its ink count is at or below this
# fraction of the region's own peak, with an absolute floor underneath.
#
# It has to be relative. One full-height divider or one full-width toolbar puts
# a little ink into every row or column of the other axis, so an absolute
# "empty" threshold never fires on a real desktop and nothing splits at all.
# Measuring against the peak calls a line quiet relative to the busiest line in
# this region, which is what a margin actually looks like.
OBJ_QUIET_RATIO = 0.03
OBJ_QUIET_FLOOR = 1

# A gutter also has to be reasonably wide, as a fraction of the region being
# cut. Without this, the small gaps between the lines of a paragraph read as row
# gutters and a block of text gets sliced into one target per line.
OBJ_MIN_GAP_RATIO = 0.025


# Recursion cap for the gutter split. Deep enough to separate a page into
# sidebar / body / cards, shallow enough to stay a few hundred operations.
OBJ_MAX_DEPTH = 7

# Hard cap on proposed regions. A pathological screen (dense collage, a
# terminal full of text) can otherwise split until the depth limit, and the
# caller only ever shows a handful of targets anyway.
OBJ_MAX_REGIONS = 64


# A leaf region has to actually contain edges. Very sparse leaves are just the
# background between elements that survived a cut.
OBJ_MIN_INK = 0.02

# Pad the detected box outward slightly. Object detectors report the visible
# extent; a search crop that clips the subject's shadow or outline reads worse
# than one that includes a little background.
OBJ_PAD = 0.004

# A press-and-release counts as a tap (rather than the start of a drag) below
# this many pixels of travel. Qt reports integer widget coords, so a few px of
# jitter is normal on a trackpad. Duration deliberately does not matter: a
# slow, careful click at one spot is still a tap, and timing it out would make
# long-presses silently do nothing.
TAP_SLOP = 8

# Free-form first: circling by hand is what Circle to Search is named for and
# it needs no modifier at all. Everything more precise is one keystroke away.
DEFAULT_MODE = "lasso"
SELECTION_MODES = ("lasso", "ellipse", "circle", "rect", "corner")

# How long the pointer stays hidden after the overlay opens. Long
# enough to cover the swap to the frozen frame, short enough that it is
# already back before the user starts aiming at something.
POINTER_REVEAL_MS = 250

# Scribble snapping. The object has to be at least this fraction inside what was
# drawn, and the drawn region has to be at least this much larger than the
# object. Both guards exist so that snapping never hijacks a deliberate lasso.
OBJ_SNAP_COVERAGE = 0.55
OBJ_SNAP_MAX_FILL = 0.92
# A stroke covering more of the screen than this is a deliberate
# selection, never a rough circle around one object.
OBJ_SNAP_MAX_DRAWN = 0.30

# A region this wide-and-flat, and no denser than this, reads as a run of text
# rather than a picture.
OBJ_TEXT_MIN_ASPECT = 2.2
OBJ_TEXT_MAX_INK = 0.75


class ObjectBox:
    """One proposed object, in normalised 0..1 screen coordinates."""

    __slots__ = ("rect", "score", "kind")

    def __init__(self, rect, score, kind):
        self.rect = rect                    # (x1, y1, x2, y2) normalised
        self.score = score                  # 0..1, higher is more confident
        self.kind = kind                    # "region" or "text"

    def contains(self, nx, ny, slack=0.0):
        x1, y1, x2, y2 = self.rect
        return (x1 - slack <= nx <= x2 + slack
                and y1 - slack <= ny <= y2 + slack)

    def area(self):
        x1, y1, x2, y2 = self.rect
        return max(0.0, x2 - x1) * max(0.0, y2 - y1)

    def iou(self, other):
        ax1, ay1, ax2, ay2 = self.rect
        bx1, by1, bx2, by2 = other.rect if isinstance(other, ObjectBox) else other
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        if ix2 <= ix1 or iy2 <= iy1:
            return 0.0
        inter = (ix2 - ix1) * (iy2 - iy1)
        union = self.area() + max(0.0, bx2 - bx1) * max(0.0, by2 - by1) - inter
        return inter / union if union > 0 else 0.0

    def __repr__(self):
        return f"ObjectBox({self.kind}, {self.rect}, {self.score:.2f})"


def _ink_map(shot_path):
    """Reduce a screenshot to a small 1-bit "ink" map of visual edges.

    Everything expensive runs inside Pillow's C code; Python never touches an
    individual pixel. Three choices carry the speed:

      * convert straight to "L" - we only need luma, never colour;
      * `reduce()` rather than a general resample - integer box averaging is
        several times cheaper than resizing 2076px down to 480px;
      * dilate with ImageChops.offset+lighter instead of MaxFilter. On a binary
        mask that is the same morphology at roughly a fortieth the cost
        (7ms -> 0.2ms per pass here).
    """
    from PIL import Image, ImageChops, ImageFilter

    with Image.open(shot_path) as im:
        gray = im.convert("L")
        full_w, full_h = gray.size

    factor = max(1, full_w // OBJ_WORK_W)
    if factor > 1:
        gray = gray.reduce(factor)
    if gray.size[0] > OBJ_WORK_W * 3 // 2:    # reduce() may overshoot
        gray = gray.resize((OBJ_WORK_W,
                            max(1, round(gray.size[1] * OBJ_WORK_W
                                         / float(gray.size[0])))),
                           Image.Resampling.BOX)

    edges = gray.filter(ImageFilter.FIND_EDGES)
    edges = edges.point(lambda v: 255 if v > OBJ_EDGE_T else 0, mode="L")

    # FIND_EDGES convolves against an assumed black border, so the outermost
    # rows and columns light up along their entire length. That one artifact
    # would put ink in every row and every column, defeating both the gutter
    # search and the tight-bbox pass. Clear it before dilating, or the
    # dilation smears it straight back inwards.
    w, h = edges.size
    for box in ((0, 0, w, 1), (0, h - 1, w, h),
                (0, 0, 1, h), (w - 1, 0, w, h)):
        edges.paste(0, box)

    for _ in range(OBJ_DILATE):
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, 1, 0))
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, -1, 0))
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, 0, 1))
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, 0, -1))

    # offset() wraps around, which would smear the screen's own edge pixels onto
    # the opposite border and hide a genuine gutter there.
    w, h = edges.size
    for box in ((0, 0, w, OBJ_DILATE), (0, h - OBJ_DILATE, w, h),
                (0, 0, OBJ_DILATE, h), (w - OBJ_DILATE, 0, w, h)):
        edges.paste(0, box)

    return edges, full_w, full_h


def _projection(mask, axis):
    """Count of ink pixels per column (axis=0) or per row (axis=1).

    Uses Pillow's BOX resample to collapse one axis, so the whole projection is
    a single C-level operation rather than a Python loop over pixels. The BOX
    resample yields a 0..255 average per remaining line, so scaling back by the
    collapsed axis length turns it into an integer ink-pixel count.
    """
    from PIL import Image

    # Chunked to <=128px blocks along the collapsed axis: a single BOX
    # average over a tall axis quantises 1 ink pixel in 800 rows to byte 0,
    # so sparse-but-real lines vanished and XY-cut could split through
    # them. Within a 128px block the error is under one pixel.
    w, h = mask.size
    if w <= 0 or h <= 0:
        return []
    block = 128
    if axis == 0:                                     # per column
        counts = [0] * w
        for y0 in range(0, h, block):
            bh = min(block, h - y0)
            raw = mask.crop((0, y0, w, y0 + bh)).resize(
                (w, 1), Image.Resampling.BOX).tobytes()
            for i, b in enumerate(raw):
                counts[i] += (b * bh + 128) // 255
        return counts
    counts = [0] * h                                  # per row
    for x0 in range(0, w, block):
        bw = min(block, w - x0)
        raw = mask.crop((x0, 0, x0 + bw, h)).resize(
            (1, h), Image.Resampling.BOX).tobytes()
        for i, b in enumerate(raw):
            counts[i] += (b * bw + 128) // 255
    return counts


def _split_region(prof, lo, hi, min_side):
    """The widest quiet band inside prof[lo:hi], as (start, end), or None.

    A "quiet" run is a stretch of rows/columns carrying almost no ink - a
    gutter between two cards, or the margin beside a paragraph. Splitting on
    gutters is the classic recursive projection layout analysis, and it finds
    the rectangular structure of a screen without Python ever looking at a
    single pixel.
    """
    peak = max(prof[lo:hi]) if hi > lo else 0
    quiet = max(OBJ_QUIET_FLOOR, int(peak * OBJ_QUIET_RATIO))
    min_run = max(3, int((hi - lo) * OBJ_MIN_GAP_RATIO))
    best = None
    i = lo
    while i < hi:
        if prof[i] > quiet:
            i += 1
            continue
        j = i
        while j < hi and prof[j] <= quiet:
            j += 1
        if (j - i) >= min_run and (i - lo) >= min_side and (hi - j) >= min_side:
            if best is None or (j - i) > (best[1] - best[0]):
                best = (i, j)
        i = j
    return best


def _xy_cut(mask, x0, y0, x1, y1, depth, out):
    """Recursively split on the widest ink-free gutter until regions stop.

    Projections are recomputed per region rather than reused from the whole
    screen: a column that is busy elsewhere is still a perfectly good gutter
    inside the block currently being cut.

    The axis matters. A screenshot almost always has full-width chrome (a
    toolbar, a dock), which makes every single column "busy" and no vertical
    gutter findable until that chrome has been cut away. So both axes are
    measured and the wider gutter wins, exactly as in classical XY-cut -
    cutting columns first unconditionally would never split a normal desktop.
    """
    if len(out) >= OBJ_MAX_REGIONS:
        return          # cap reached: prune, do not append another leaf
    w_region, h_region = x1 - x0, y1 - y0
    if (depth >= OBJ_MAX_DEPTH
            or w_region < OBJ_MIN_SIDE * 2 or h_region < OBJ_MIN_SIDE * 2):
        out.append((x0, y0, x1, y1))
        return

    sub = mask.crop((x0, y0, x1, y1))
    vrun = _split_region(_projection(sub, 0), 0, w_region, OBJ_MIN_SIDE)
    hrun = _split_region(_projection(sub, 1), 0, h_region, OBJ_MIN_SIDE)

    vw = 0 if vrun is None else vrun[1] - vrun[0]
    hw = 0 if hrun is None else hrun[1] - hrun[0]
    if vw == 0 and hw == 0:
        out.append((x0, y0, x1, y1))
        return

    if vw >= hw:
        cut = (vrun[0] + vrun[1]) // 2
        _xy_cut(mask, x0, y0, x0 + cut, y1, depth + 1, out)
        _xy_cut(mask, x0 + cut, y0, x1, y1, depth + 1, out)
    else:
        cut = (hrun[0] + hrun[1]) // 2
        _xy_cut(mask, x0, y0, x1, y0 + cut, depth + 1, out)
        _xy_cut(mask, x0, y0 + cut, x1, y1, depth + 1, out)


def _classify(bw, bh, ink):
    """Label a region "text" or "object", for display and snap preference.

    Text runs are wide, short and only moderately filled: the gaps between
    glyphs keep the ink density well below a solid photo or button. This is a
    shape heuristic only - the actual reading of the words is Google's job,
    done server-side by chrome-lens-py, so nothing here has to recognise a
    language, a font or a script.
    """
    wide = bw / float(max(1, bh))
    if wide >= OBJ_TEXT_MIN_ASPECT and ink < OBJ_TEXT_MAX_INK:
        return "text"
    return "object"


def _tighten(mask, box):
    """Shrink a region to the bounding box of its own ink.

    The gutter split cuts on empty space, so a leaf routinely carries a wide
    margin: a card sitting in the middle of a column is proposed as "the whole
    column". Measuring against the drawn area rather than the cut area is both
    more accurate and stops a generous margin from pushing a perfectly good
    object past the size limit.

    One getbbox() call does the whole job in C.
    """
    x0, y0, x1, y1 = box
    inner = mask.crop(box).getbbox()
    if not inner:
        return box
    return (x0 + inner[0], y0 + inner[1], x0 + inner[2], y0 + inner[3])


def _ink_fraction(mask, box):
    """How much of box is ink, 0..1, via a histogram rather than a pixel loop."""
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        return 0.0
    crop = mask.crop(box)
    hist = crop.histogram()
    ink = sum(hist[128:])
    return ink / float((x1 - x0) * (y1 - y0))


def _merge_overlapping(boxes, iou_limit=0.45):
    """Collapse near-duplicate proposals, keeping the larger/higher-scoring."""
    kept = []
    for box in boxes:
        merged = False
        for idx, other in enumerate(kept):
            if box.iou(other) >= iou_limit:
                # keep whichever covers more area; ties go to the better score
                if rect_area(box.rect) > rect_area(other.rect) or (
                        rect_area(box.rect) == rect_area(other.rect)
                        and box.score > other.score):
                    kept[idx] = box
                merged = True
                # No break: a replacement must still be checked against the
                # remaining kept boxes, or duplicates survive the merge.
        if not merged:
            kept.append(box)
    return kept


def rect_area(rect):
    return max(0.0, rect[2] - rect[0]) * max(0.0, rect[3] - rect[1])


def _ellipse_poly(norm, segments=64):
    """Normalised polygon approximating the ellipse inscribed in `norm`."""
    x1, y1, x2, y2 = norm
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    rx, ry = (x2 - x1) / 2.0, (y2 - y1) / 2.0
    return [(cx + rx * math.cos(2.0 * math.pi * i / segments),
             cy + ry * math.sin(2.0 * math.pi * i / segments))
            for i in range(segments)]


def _polygon_area(poly):
    """Enclosed area of a normalised polygon (shoelace), always >= 0."""
    total = 0.0
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def _point_in_polygon(nx, ny, poly):
    """Even-odd ray cast to +x. Boundary points are not special-cased."""
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > ny) != (y2 > ny):
            x_at = x1 + (ny - y1) * (x2 - x1) / (y2 - y1)
            if nx < x_at:
                inside = not inside
    return inside


def _mostly_inside(rect, poly):
    """True when at least 7 of a rect's 9 probe points lie inside `poly`.

    Probes are inset 10% from the corners (a loose loop around a card need
    not clear its exact corners) plus edge midpoints and the centre. An
    open arc or slash fails this even when its bounding box covers the rect.
    """
    x1, y1, x2, y2 = rect
    mx = (x1 + x2) / 2.0
    my = (y1 + y2) / 2.0
    ix = x1 + (x2 - x1) * 0.1
    iy = y1 + (y2 - y1) * 0.1
    jx = x2 - (x2 - x1) * 0.1
    jy = y2 - (y2 - y1) * 0.1
    probes = ((ix, iy), (mx, iy), (jx, iy),
              (ix, my), (mx, my), (jx, my),
              (ix, jy), (mx, jy), (jx, jy))
    inside = sum(1 for px, py in probes if _point_in_polygon(px, py, poly))
    return inside >= 7


def detect_objects(shot_path):
    """Propose tap targets for a frozen screenshot.

    Recursive projection (XY-cut) layout analysis on a heavily reduced edge map:
    split the screen on ink-free gutters until the regions stop dividing, then
    keep the leaves that look like real things on screen.

    The cost is bounded and small. The image is resized to 480px wide and every
    pixel-level operation runs inside Pillow's C code; Python only walks a few
    hundred projection entries. On a 1080p capture this is a handful of
    milliseconds, which is what lets it run while the overlay is still opening.

    Returns a list of ObjectBox, best first. An empty list means "nothing
    confident found", and the caller must fall back to manual selection rather
    than pretend a tap meant something.
    """
    try:
        mask, W, H = _ink_map(shot_path)
    except Exception as exc:                          # noqa: BLE001
        if logg:
            logg.debug("object detection could not read %s: %s", shot_path, exc)
        return []

    w, h = mask.size
    if w < 8 or h < 8:
        return []
    if max(_projection(mask, 0)) <= 0:
        return []                                     # blank screen

    regions = []
    _xy_cut(mask, 0, 0, w, h, 0, regions)

    proposals = []
    for (x0, y0, x1, y1) in regions:
        bw, bh = x1 - x0, y1 - y0
        if bw < OBJ_MIN_SIDE or bh < OBJ_MIN_SIDE:
            continue

        # Judge the object, not the gutter cell it arrived in.
        x0, y0, x1, y1 = _tighten(mask, (x0, y0, x1, y1))
        bw, bh = x1 - x0, y1 - y0
        if bw < OBJ_MIN_SIDE or bh < OBJ_MIN_SIDE:
            continue
        area = (bw * bh) / float(w * h)
        if area < OBJ_MIN_AREA or area > OBJ_MAX_AREA:
            continue

        ink = _ink_fraction(mask, (x0, y0, x1, y1))
        if ink < OBJ_MIN_INK:
            continue
        score = min(1.0, ink * 0.85 + 0.15)
        proposals.append(
            ObjectBox(_normalise(x0, y0, x1, y1, w, h), score, _classify(bw, bh, ink)))

    if not proposals:
        # Nothing structural. That is a legitimate answer - a gradient, a video
        # or a dense page of text has no clean object bounds - and the overlay
        # falls back to a small box around the tap point rather than guessing.
        return []

    proposals = _merge_overlapping(proposals)
    # Smaller, better-filled boxes are what a user most likely means to tap.
    proposals.sort(key=lambda b: (-b.score, rect_area(b.rect)))
    proposals = proposals[:OBJ_MAX_REGIONS]
    if logg:
        logg.debug("object detection: %d proposals from %dx%d in %d regions",
                   len(proposals), W, H, len(regions))
        for b in proposals[:6]:
            logg.debug("  %r", b)
    return proposals


def _normalise(x0, y0, x1, y1, w, h):
    """Work-pixel box -> padded normalised screen rect."""
    x1n, y1n = x0 / float(w), y0 / float(h)
    x2n, y2n = x1 / float(w), y1 / float(h)
    return (max(0.0, x1n - OBJ_PAD), max(0.0, y1n - OBJ_PAD),
            min(1.0, x2n + OBJ_PAD), min(1.0, y2n + OBJ_PAD))


class ObjectWorker(QThread):
    """Runs detect_objects off the GUI thread.

    The pass costs a few tens of milliseconds, most of it decoding the PNG.
    Doing that inline would delay the overlay's first paint and make the whole
    trigger feel laggy, which is exactly the latency this feature exists to
    remove. Running it here means the overlay appears immediately and the tap
    targets arrive a frame or two later - the same trick Circle to Search uses
    while the screen is still freezing.
    """

    found = pyqtSignal(list)

    def __init__(self, shot_path):
        super().__init__()
        self.shot_path = shot_path

    def run(self):
        boxes = []
        try:
            boxes = detect_objects(self.shot_path)
        except Exception:                            # noqa: BLE001
            if logg:
                logg.debug("object detection failed", exc_info=True)
        self.found.emit(boxes)


class CaptureWorker(QThread):
    """Capture off the GUI thread so the scan surface can appear immediately."""

    captured = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, scope):
        super().__init__()
        self.scope = scope

    def run(self):
        try:
            self.captured.emit(capture(self.scope))
        except Exception as exc:                    # noqa: BLE001
            self.failed.emit(str(exc))


# Threads are deliberately not parented to the overlay. A QThread owned by a
# widget dies with it, and destroying a running QThread aborts the process; the
# overlay can close long before a scan finishes. Holding them here keeps the
# Python wrapper alive until the scan is genuinely done.
_SCANNERS = set()


# ----------------------------------------------------------------- selection

class SelectionOverlay(QWidget):
    """Fullscreen, frameless. Shows the frozen screen; user drags a box."""

    picked = pyqtSignal(tuple)   # (x1, y1, x2, y2) normalised 0..1
    # Same payload as picked(), but the caller should put the text on the
    # clipboard and stop there - no panel is opened.
    copyOnly = pyqtSignal(tuple)
    cancelled = pyqtSignal()
    missed = pyqtSignal()         # a tap that matched no object

    def __init__(self, shot_path: str | None = None):
        super().__init__()
        # BypassWindowManagerHint by default. KWin keeps panels and docks on
        # their own top layer, which a plain always-on-top window cannot rise
        # above, so the real panel would show through the capture and the
        # frozen image would not line up with what is on screen. A bypass
        # surface is drawn above everything. Set KCIRCLE_NO_BYPASS_WM=1 to opt
        # out if it misbehaves on a given setup.
        flags = (Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.CustomizeWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint)
        # KWin keeps panels and docks on their own top layer, which a plain
        # always-on-top window cannot rise above on X11, so the real panel
        # would show through the capture and the frozen image would not line
        # up with what is on screen. BypassWindowManagerHint fixes that there.
        #
        # On Wayland the hint is ignored by the compositor, and worse, it can
        # stop Qt from presenting a normal fullscreen toplevel. That is
        # precisely the request KWin needs in order to tuck the panel away,
        # the way it does when a video player goes fullscreen. So on Wayland
        # we leave the flag off and rely on showFullScreen() alone.
        # Judge by the effective platform name only. WAYLAND_DISPLAY is also
        # present under XWayland (QT_QPA_PLATFORM=xcb), where the hint IS
        # needed to cover KWin's panels — treating that as Wayland dropped it.
        wayland = "wayland" in os.environ.get("QT_QPA_PLATFORM", "").lower()
        if os.environ.get("KCIRCLE_NO_BYPASS_WM") != "1" and not wayland:
            flags |= Qt.WindowType.BypassWindowManagerHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        # keyPressEvent only fires when the widget has focus, which a frameless
        # always-on-top window does not get for free on Wayland
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # The pointer is hidden only while the overlay is coming up, then
        # brought straight back.
        #
        # Hiding it for the whole session is the wrong trade: you cannot draw
        # around something you cannot see yourself pointing at. And on Plasma a
        # pointer sitting over the freshly-mapped overlay also drags the
        # start-up feedback icon along with it, which looks like a stray
        # artefact. So: blank during the swap to the frozen frame, crosshair
        # from the moment the user can actually see what they are aiming at.
        self.setCursor(Qt.CursorShape.BlankCursor)
        self.setMouseTracking(True)
        self._unblank = QTimer(self)
        self._unblank.setSingleShot(True)
        self._unblank.timeout.connect(self._show_pointer)

        self.shot_path = shot_path
        self.shot = QPixmap(shot_path) if shot_path else QPixmap()
        self.origin = None
        self.current = None
        self.path = []            # lasso points, in widget coords
        settings = load_settings()
        self.mode = settings.get("mode", DEFAULT_MODE)
        if self.mode not in SELECTION_MODES:
            # Corrupt/hand-edited settings must not silently turn the overlay
            # into a rectangle while the hint claims a lasso.
            self.mode = DEFAULT_MODE
        self._tmp_mode = None
        self._tmp_copy = False
        self._square = False
        self._circle = False
        self._last_mouse_pos = None     # last hover/drag position (widget px)
        self._scan_pending = False
        self._pending_tap = None        # (nx, ny, copy) awaiting scan results
        self._hover_size = None
        self._hint_token = 0
        # Which slice of the full capture this overlay displays, as
        # normalised capture fractions. (0,0)/(1,1) = the whole capture
        # (single-overlay path); per-screen overlays narrow these so every
        # emission still speaks in whole-capture coordinates.
        self._frac_origin = (0.0, 0.0)
        self._frac_extent = (1.0, 1.0)

        # Tap targets and scribble snapping. Both are heuristics over the
        # frozen screenshot, and both are strictly an accelerator: every one of
        # them degrades to plain drag selection, and none of them can block a
        # selection the user is making by hand.
        self.objects = []
        self.snap = bool(settings.get("snap", True))
        self._show_objects = bool(settings.get("hint", True))
        self._scanner = None
        if shot_path:
            self._start_object_scan(shot_path)

        # Cover the whole capture, not just the primary output. spectacle grabs the
        # entire virtual desktop, so an overlay sized to a single screen would
        # leave the rest of the capture unreachable and mis-map every
        # coordinate on a second monitor.
        desktop = _virtual_desktop()
        self.setGeometry(desktop)

        # Pinning the size is what actually makes the overlay cover the screen.
        # A window that is merely asked to be fullscreen can come back a few
        # pixels short on a scaled output, which leaves the live desktop (and
        # its panel) showing underneath - the "two taskbars" artefact. Fixing
        # min and max to the same size makes the compositor honour it.
        if os.environ.get("KCIRCLE_NO_SIZE_LOCK") != "1":
            self.setFixedSize(desktop.width(), desktop.height())

        if logg and shot_path:
            ratio = _capture_ratio(shot_path, desktop)
            logg.info("overlay %dx%d logical, capture ratio %.3f "
                      "(capture %dx%d device px)", desktop.width(),
                      desktop.height(), ratio,
                      int(desktop.width() * ratio),
                      int(desktop.height() * ratio))

        mode_label = {
            "rect": "rectangle",
            "corner": "corner to corner",
            "lasso": "free-form lasso",
            "ellipse": "ellipse",
            "circle": "circle",
        }.get(self.mode, "free-form lasso")

        # Parented to the overlay: a parentless QLabel is a top-level window and
        # would never be shown, so the hint silently never appeared before.
        # The Shift meaning and the tap affordance depend on mode/settings.
        shift_hint = ("hold Shift = square" if self.mode == "corner"
                      else "hold Shift = rectangle")
        tap_hint = "  ·  click an object" if self.snap else ""
        hint = QLabel(
            f"{mode_label}{tap_hint}  ·  {shift_hint}"
            "  ·  Ctrl = ellipse  ·  Alt = circle  ·  Super = copy text"
            "  ·  Esc / right-click to cancel",
            self,
        )
        self._hint_text = hint.text()
        hint.setStyleSheet("color:#ffffff; background:#000000aa; padding:6px 12px;")
        hint.setFont(QFont("", 11))
        # never let the hint eat the click that starts a selection
        hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        hint.adjustSize()
        hint.move(24, 24)
        hint.raise_()
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.glow = GlowTrail()
        self._glow_timer = QTimer(self)
        self._glow_timer.timeout.connect(self._glow_tick)
        # A second, identical trail rendered around whichever detected object
        # is under the cursor. Painted into the same QPainter rather than as a
        # child widget, so it sits on top without covering the screenshot.
        self.hover_glow = GlowTrail()
        self._hover = None
        self._hover_timer = QTimer(self)
        self._hover_timer.timeout.connect(self._hover_tick)
        self._hint = hint

    def set_shot(self, shot_path: str, scan: bool = True,
                 slice_dev=None) -> bool:
        """Install the frozen frame after the already-visible overlay opens.

        `slice_dev` (x, y, w, h in capture device pixels) restricts this
        overlay to one output's slice of a multi-output capture; emissions
        are still whole-capture normalised coordinates (see _frac_origin).

        Returns False when the capture cannot be mapped onto this overlay
        (undecodable, out-of-bounds slice, or aspect ratio disagreeing with
        the screen geometry — e.g. spectacle returned only the primary
        output while the overlay spans every output). Showing it anyway
        would silently stretch pixels and crop the wrong regions, so the
        caller aborts through the capture-failure path instead.
        """
        pix = QPixmap(shot_path)
        if pix.isNull() or pix.width() <= 0 or pix.height() <= 0:
            if logg:
                logg.error("capture %s could not be decoded as an image",
                           shot_path)
            return False
        w, h = max(1, self.width()), max(1, self.height())
        screen_aspect = w / float(h)
        if slice_dev is not None:
            sx, sy, sw, sh = (int(v) for v in slice_dev)
            if (sw <= 0 or sh <= 0 or sx < 0 or sy < 0
                    or sx + sw > pix.width() or sy + sh > pix.height()):
                if logg:
                    logg.error("capture slice %s outside capture %dx%d",
                               slice_dev, pix.width(), pix.height())
                return False
            shot_pix = pix.copy(sx, sy, sw, sh)
            if shot_pix.isNull():
                return False
            slice_aspect = sw / float(sh)
            if abs(slice_aspect - screen_aspect) / screen_aspect > 0.02:
                if logg:
                    logg.error("capture slice %dx%d aspect %.3f does not "
                               "match screen %dx%d aspect %.3f",
                               sw, sh, slice_aspect, w, h, screen_aspect)
                return False
            self._frac_origin = (sx / float(pix.width()),
                                  sy / float(pix.height()))
            self._frac_extent = (sw / float(pix.width()),
                                  sh / float(pix.height()))
            self.shot = shot_pix
        else:
            shot_aspect = pix.width() / float(pix.height())
            if abs(shot_aspect - screen_aspect) / screen_aspect > 0.02:
                if logg:
                    logg.error("capture %dx%d aspect %.3f does not match the "
                               "screen geometry %dx%d aspect %.3f; refusing "
                               "to stretch it across every output",
                               pix.width(), pix.height(), shot_aspect,
                               w, h, screen_aspect)
                return False
            self._frac_origin = (0.0, 0.0)
            self._frac_extent = (1.0, 1.0)
            self.shot = pix
        self.shot_path = shot_path
        if scan:
            self._start_object_scan(shot_path)
        self.update()
        return True

    # -- slice coordinate transforms (widget px <-> capture fractions) ----
    def _to_global_frac(self, lx, ly):
        (ox, oy), (ex, ey) = self._frac_origin, self._frac_extent
        return (ox + lx * ex, oy + ly * ey)

    def _to_local_frac(self, gx, gy):
        (ox, oy), (ex, ey) = self._frac_origin, self._frac_extent
        return (((gx - ox) / ex if ex else 0.0),
                ((gy - oy) / ey if ey else 0.0))

    def _global_from_point(self, pt):
        return self._to_global_frac(pt.x() / float(max(1, self.width())),
                                     pt.y() / float(max(1, self.height())))

    def _local_px_rect(self, grect):
        """A whole-capture normalised rect as widget-pixel QRectF."""
        lx1, ly1 = self._to_local_frac(grect[0], grect[1])
        lx2, ly2 = self._to_local_frac(grect[2], grect[3])
        w, h = max(1, self.width()), max(1, self.height())
        return QRectF(lx1 * w, ly1 * h, (lx2 - lx1) * w, (ly2 - ly1) * h)

    def _start_object_scan(self, shot_path: str):
        if os.environ.get("KCIRCLE_NO_SNAP") == "1":
            return
        if not (self.snap or self._show_objects):
            return                      # nothing will consume the results
        # Retire a previous scan's delivery: its late result must not
        # overwrite this scan's objects (the thread itself is left in
        # _SCANNERS until its finished signal fires).
        old = getattr(self, "_scanner", None)
        if old is not None:
            try:
                old.found.disconnect(self._on_objects)
            except (TypeError, RuntimeError):
                pass
        self._scanner = ObjectWorker(shot_path)
        _SCANNERS.add(self._scanner)
        self._scanner.finished.connect(
            lambda w=self._scanner: _SCANNERS.discard(w))
        self._scanner.found.connect(self._on_objects)
        self._scan_pending = True
        self._scanner.start()

    def _show_pointer(self):
        self.setCursor(Qt.CursorShape.CrossCursor)

    def showEvent(self, e):
        """Restore the pointer as soon as the overlay is actually up.

        Keyed off showEvent rather than the first mouse press: the pointer has
        to be visible *before* anything is pressed, because deciding where to
        draw is precisely what the user is doing at that moment.
        """
        super().showEvent(e)
        self._unblank.start(POINTER_REVEAL_MS)

    def _glow_tick(self):
        self.glow.t = (self.glow.t + 0.022) % 1.0
        self.update()

    def _hover_tick(self):
        self.hover_glow.t = (self.hover_glow.t + 0.022) % 1.0
        self.update()

    # hover -------------------------------------------------------------
    def _update_hover(self, pos):
        """Glow whichever detected object is under the cursor.

        Only meaningful before anything is drawn, when a click would select
        that object. The same GlowTrail as the stroke, so hovering and drawing
        read as one animation rather than two different highlights.
        """
        obj = None
        # `self.origin is None`, not truthiness: bool(QPoint(0, 0)) is False,
        # so a drag starting exactly at the top-left corner used to keep the
        # hover glow alive mid-stroke.
        if (self.origin is None and self._show_objects and self.snap
                and self.objects):
            gx, gy = self._global_from_point(pos)
            obj = self.object_at(gx, gy)
        self._set_hover(obj, pos)

    def _set_hover(self, obj, pos=None):
        if obj is None:
            if self._hover is None and not self.hover_glow.drawing:
                return                  # already clear; skip a full repaint
            self._hover = None
            self._hover_size = None
            self.hover_glow.drawing = False
            self._hover_timer.stop()
            self.update()
            return
        w, h = max(1, self.width()), max(1, self.height())
        if pos is not None:
            self.hover_glow.spark = QPointF(pos)
        if obj is self._hover and self._hover_size == (w, h):
            return                      # same outline at same size; spark moved
        self._hover = obj
        self._hover_size = (w, h)
        self.hover_glow.drawing = True
        local = self._local_px_rect(obj.rect)
        if pos is None:
            # No cursor position (resize rebuild): park the spark on the
            # object's centre rather than at the (0, 0) default.
            self.hover_glow.spark = local.center()
        path = QPainterPath()
        path.addRoundedRect(local, 4, 4)
        self.hover_glow.path = path
        self.update()
        if not self._hover_timer.isActive():
            self._hover_timer.start(16)   # ~60fps, same as the stroke glow

    # tap targets -------------------------------------------------------
    def _on_objects(self, boxes):
        self.objects = boxes
        self._scan_pending = False
        # A tap that beat the scan to the punch resolves now, against the
        # real objects, instead of having emitted the fallback box.
        if self._pending_tap is not None:
            nx, ny, copy = self._pending_tap
            self._pending_tap = None
            self._resolve_tap(nx, ny, copy)
            return
        # The cursor may already be resting on an object: glow it without
        # waiting for the next mouse move.
        if self.origin is None and self._last_mouse_pos is not None:
            self._update_hover(self._last_mouse_pos)
        self.update()

    def object_at(self, nx, ny):
        """The most specific detected object containing a normalised point.

        Preferring the smallest match matters: a tap inside an icon that sits
        in a card should select the icon, not the whole card.
        """
        best, best_area = None, None
        for box in self.objects:
            if not box.contains(nx, ny):
                continue
            area = box.area()
            if best_area is None or area < best_area:
                best, best_area = box, area
        return best

    def _tap_size(self):
        """Side of the box used when a tap lands on no detected object."""
        return max(48, int(min(self.width(), self.height()) * 0.08))

    def _tap_rect(self, nx, ny):
        # nx, ny are whole-capture fractions. The fallback box is a square of
        # _tap_size() widget pixels around the tap: compute half-extents in
        # local fractions (per-axis, so any aspect ratio stays square —
        # using the shorter side for both axes made it several times too
        # wide on widescreen), then map the corners to global fractions.
        lx, ly = self._to_local_frac(nx, ny)
        hlx = self._tap_size() / 2.0 / float(max(1, self.width()))
        hly = self._tap_size() / 2.0 / float(max(1, self.height()))
        gx1, gy1 = self._to_global_frac(max(0.0, lx - hlx), max(0.0, ly - hly))
        gx2, gy2 = self._to_global_frac(min(1.0, lx + hlx), min(1.0, ly + hly))
        return (min(1.0, max(0.0, gx1)), min(1.0, max(0.0, gy1)),
                min(1.0, max(0.0, gx2)), min(1.0, max(0.0, gy2)))

    def object_for_stroke(self, rect, poly=None):
        """Best object to snap a loose scribble onto.

        Scribble-to-search means "I drew roughly around one thing". Three
        conditions, all required:

          * the stroke covers less than a third of the screen - a loop that
            big is a deliberate selection, not a rough circle;
          * exactly one object is mostly inside it - two candidates means the
            user drew around a group and wants the group;
          * that object is clearly smaller than the stroke, so the scribble
            was slack rather than a tracing of the object's own edges.

        When the stroke polygon is available it is tested directly (its
        enclosed area, and whether the object's sampled corners/edges fall
        inside it): an open "C", an underline or a diagonal slash has a
        bounding box that covers a card without encircling anything, and
        must not snap. If any condition fails the lasso is honoured as drawn.
        """
        rx1, ry1, rx2, ry2 = rect
        drawn = max(1e-6, (rx2 - rx1) * (ry2 - ry1))
        if drawn > OBJ_SNAP_MAX_DRAWN:
            return None
        if poly:
            drawn = max(1e-6, _polygon_area(poly))
            if drawn > OBJ_SNAP_MAX_DRAWN:
                return None
        hits = []
        for box in self.objects:
            ix1, iy1 = max(box.rect[0], rx1), max(box.rect[1], ry1)
            ix2, iy2 = min(box.rect[2], rx2), min(box.rect[3], ry2)
            if ix2 <= ix1 or iy2 <= iy1:
                continue
            inter = (ix2 - ix1) * (iy2 - iy1)
            coverage = inter / max(1e-6, box.area())
            if coverage < OBJ_SNAP_COVERAGE:
                continue
            if poly and not _mostly_inside(box.rect, poly):
                continue
            hits.append(box)
        if len(hits) != 1:
            return None                        # nothing, or an ambiguous group
        box = hits[0]
        if box.area() > OBJ_SNAP_MAX_FILL * drawn:
            return None                        # the stroke was the point
        return box

    def resizeEvent(self, e):
        hint = getattr(self, "_hint", None)
        if hint is not None:
            hint.adjustSize()
        super().resizeEvent(e)
        # The hover outline is in widget pixels: rebuild it at the new size
        # instead of leaving it drawn at the old coordinates until the next
        # mouse move. Guarded: resize also fires during __init__.
        hover = getattr(self, "_hover", None)
        if hover is not None:
            self._set_hover(hover, getattr(self, "_last_mouse_pos", None))

    # painting ---------------------------------------------------------
    def _effective_mode(self, mods):
        """Resolve the selection shape for a given modifier state.

        With nothing held you get the saved shape, which defaults to a free-form
        lasso - the gesture Circle to Search is actually named for. Any modifier
        pressed *during* the drag overrides it, so you can start scribbling and
        tighten up to an exact shape without lifting the mouse.

        Re-evaluated on every mouse event rather than fixed at press, which is
        what makes switching mid-stroke work.
        """
        if mods & Qt.KeyboardModifier.AltModifier:
            return "circle"
        if mods & Qt.KeyboardModifier.ControlModifier:
            return "ellipse"
        if mods & Qt.KeyboardModifier.ShiftModifier:
            if self.mode == "corner":
                return "corner"           # Shift still means "square" here
            return "rect"
        return self.mode

    @staticmethod
    def _is_copy_only(mods) -> bool:
        """Super held: read the selection, copy it, and stop.

        Super is the one modifier the shape keys do not use - Shift, Ctrl and
        Alt already mean rectangle, ellipse and circle - so it combines with
        any of them without changing the shape. It changes what happens on
        release, not how the stroke is drawn.
        """
        return bool(mods & Qt.KeyboardModifier.MetaModifier)

    def _shape_rect(self):
        rect = QRect(self.origin, self.current).normalized()
        if self._square:
            side = max(rect.width(), rect.height())
            # grow a square outward from the corner the drag started at
            ax, ay = self.origin.x(), self.origin.y()
            left = ax if self.current.x() >= ax else ax - side
            top = ay if self.current.y() >= ay else ay - side
            rect = QRect(left, top, side, side)
        elif self._circle:
            # a true circle: force the shorter axis up to the longer one
            side = max(rect.width(), rect.height())
            cx, cy = rect.center().x(), rect.center().y()
            rect = QRect(cx - side // 2, cy - side // 2, side, side)
        # Square/circle expansion can run off the widget (centred growth near
        # an edge); intersect so neither the preview nor the emitted region
        # ever leaves the screen.
        return rect.intersected(self.rect())

    def _apply_modifiers(self, mods):
        """Re-resolve mode + constraints from a modifier state.

        _square means "Shift held in corner mode" specifically: corner mode
        itself is a plain corner-to-corner rectangle, and Shift constrains
        it to a square — the mode name alone must never force the constraint.
        """
        self._tmp_mode = self._effective_mode(mods)
        self._square = (self._tmp_mode == "corner"
                        and bool(mods & Qt.KeyboardModifier.ShiftModifier))
        self._circle = self._tmp_mode == "circle"

    def _clamp_point(self, pt):
        """Clamp a widget point into the widget (releases can land outside)."""
        return QPoint(min(max(pt.x(), 0), max(0, self.width() - 1)),
                      min(max(pt.y(), 0), max(0, self.height() - 1)))

    def _flash_hint(self, message):
        """Show a transient hint (e.g. why a tiny stroke was rejected)."""
        hint = getattr(self, "_hint", None)
        if hint is None:
            return
        self._hint_token += 1
        token = self._hint_token
        hint.setText(message)
        hint.adjustSize()

        def restore():
            if token == getattr(self, "_hint_token", None):
                hint.setText(self._hint_text)
                hint.adjustSize()
        QTimer.singleShot(1400, restore)

    def paintEvent(self, _):
        p = QPainter(self)
        p.drawPixmap(self.rect(), self.shot)
        p.fillRect(self.rect(), QColor(0, 0, 0, 110))

        shape = self._shape()

        if self._show_objects and self.objects and shape is None:
            # Faint outlines while nothing is being drawn: the visual cue that
            # a click will land on something, which is what makes tapping feel
            # deliberate rather than random.
            pen = QPen(QColor(255, 255, 255, 46))
            pen.setWidth(1)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for box in self.objects:
                if box is self._hover:
                    continue                     # the glow stands in for it
                p.drawRoundedRect(self._local_px_rect(box.rect), 4, 4)

        if shape is not None:
            p.save()
            p.setClipPath(shape, Qt.ClipOperation.IntersectClip)
            p.drawPixmap(self.rect(), self.shot)
            p.restore()

        self.glow.paint(p)
        if self._hover is not None and self.hover_glow.drawing:
            self.hover_glow.paint(p)
        p.end()

    def _shape(self):
        """Current selection as a QPainterPath, or None if nothing drawn.

        Uses the effective (modifier-aware) mode so an Alt-held override of a
        saved lasso previews as an ellipse while the drag is in progress.
        """
        mode = self._tmp_mode or self.mode
        if mode == "lasso":
            if len(self.path) < 3:
                return None
            path = QPainterPath(QPointF(self.path[0]))
            for pt in self.path[1:]:
                path.lineTo(QPointF(pt))
            path.closeSubpath()
            return path

        if self.origin is None or self.current is None:
            return None

        rect = QRectF(self._shape_rect())
        path = QPainterPath()
        if mode in ("ellipse", "circle"):
            path.addEllipse(rect)
        else:
            path.addRect(rect)
        return path

    # input ------------------------------------------------------------
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.RightButton:
            if self.origin is None:
                self.cancelled.emit()
            # A right press *during* a left-drag (button chord) is ignored:
            # cancelling mid-stroke on an accidental chord loses the draw.
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return                      # middle/other buttons never draw
        if self.origin is not None:
            return                      # a stroke is already active
        pos = self._clamp_point(e.position().toPoint())
        self._apply_modifiers(e.modifiers())
        self._tmp_copy = self._is_copy_only(e.modifiers())
        self._set_hover(None)           # no stale glow under the new stroke
        self._last_move_mode = None
        # Recorded in every mode (decimated on move) so switching away to a
        # shape modifier and back restores the freehand points instead of
        # losing them to a chord from the press point.
        self.path = [pos]
        self.origin = pos
        self.current = pos
        self._last_mouse_pos = pos
        self.glow.begin(QPointF(pos))
        self._glow_timer.start(16)          # ~60fps
        self.update()

    def mouseMoveEvent(self, e):
        pos = self._clamp_point(e.position().toPoint())
        self._last_mouse_pos = pos
        if (self.origin is not None
                and not (e.buttons() & Qt.MouseButton.LeftButton)):
            # The release was missed (focus loss, synthetic events): reset
            # instead of letting mere hovering extend a stale stroke.
            self._reset()
        if self.origin is None:
            self._update_hover(pos)
            return
        # Re-resolve the mode on every move: the README promises Shift/Alt
        # overrides mid-drag, and _tmp_mode was previously frozen at press.
        self._apply_modifiers(e.modifiers())
        # Live too: you can start scribbling and press Super a moment later.
        if self._is_copy_only(e.modifiers()):
            self._tmp_copy = True
        self.current = pos
        self.glow.spark = QPointF(pos)
        # Decimate: keep points >=2px apart. Undecimated, a slow stroke from
        # a 500 Hz mouse grows without bound and every repaint walks all of
        # it, so the drag lags more the longer it gets.
        appended = False
        if not self.path:
            self.path = [self.origin]
            appended = True
        elif (pos - self.path[-1]).manhattanLength() >= 2:
            self.path.append(pos)
            appended = True
        if self._tmp_mode == "lasso":
            if getattr(self, "_last_move_mode", None) != "lasso":
                # (Re)entering lasso: rebuild the glow path from the kept
                # points (it held a shape outline while constrained).
                self.glow.path = QPainterPath(QPointF(self.path[0]))
                for pt in self.path[1:]:
                    self.glow.path.lineTo(QPointF(pt))
            elif appended:
                self.glow.path.lineTo(QPointF(pos))
        else:
            self.glow.path = self._shape() or QPainterPath()
        self._last_move_mode = self._tmp_mode
        self.update()

    def leaveEvent(self, e):
        self._set_hover(None)
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return                      # only the drawing button ends a stroke
        if self.origin is None:
            return
        if self.width() <= 0 or self.height() <= 0:
            self._reset()
            return
        self.current = self._clamp_point(e.position().toPoint())
        # The release event's modifiers are authoritative for the shape: a
        # modifier pressed/released since the last move (no move event in
        # between) must not leave a stale preview shape to be emitted.
        self._apply_modifiers(e.modifiers())
        mode = self._tmp_mode or self.mode
        # Super can be released just before the mouse, so fold in whatever the
        # release event itself says.
        copy_only = self._tmp_copy or self._is_copy_only(e.modifiers())
        self._tmp_mode = None
        self._tmp_copy = False
        self._glow_timer.stop()
        w = max(1, self.width())
        h = max(1, self.height())

        # A press and release that barely moved is a tap, not a drag. Handle it
        # before any shape logic, in every mode: on Android you tap whatever
        # shape the tool happens to be in and still get the object.
        if self._is_tap(e):
            self._handle_tap(copy_only)
            return

        if mode == "lasso":
            if not self.path:
                self.path = [self.origin]
            if self.path[-1] != self.current:
                self.path.append(self.current)
            if len(self.path) < 4:
                self._reset()
                self._flash_hint("Selection too small — draw a larger area")
                return
            # close the loop explicitly so the mask is a filled shape even
            # when the stroke never returns to where it started
            if self.path[0] != self.path[-1]:
                self.path.append(self.path[0])

            xs = [pt.x() for pt in self.path]
            ys = [pt.y() for pt in self.path]
            if max(xs) - min(xs) < 12 or max(ys) - min(ys) < 12:
                self._reset()
                self._flash_hint("Selection too small — draw a larger area")
                return
            poly = [self._global_from_point(pt) for pt in self.path]
            _gx1, _gy1 = self._to_global_frac(min(xs) / w, min(ys) / h)
            _gx2, _gy2 = self._to_global_frac(max(xs) / w, max(ys) / h)
            rect = (_gx1, _gy1, _gx2, _gy2)
            if logg:
                logg.info("lasso: %d points, bbox %.3f,%.3f-%.3f,%.3f",
                          len(poly), *rect)

            # Scribble to search: a loose stroke drawn around one thing snaps
            # to that thing. Only when the match is unambiguous - see
            # object_for_stroke.
            if self.snap and self.objects:
                snapped = self.object_for_stroke(rect, poly)
                if snapped is not None:
                    if logg:
                        logg.info("scribble snapped to object %s", snapped.rect)
                    self._reset()
                    self._emit((snapped.rect, None), copy_only)
                    return

            self._reset()
            self._emit((rect, poly), copy_only)
            return

        rect = self._shape_rect()
        if rect.width() < 12 or rect.height() < 12:
            self._reset()
            self._flash_hint("Selection too small — draw a larger area")
            return
        # QRect right()/bottom() are inclusive: +1 so the emitted region
        # covers the last row/column the user actually dragged over. Local
        # fractions are mapped into whole-capture fractions for slices.
        _gx1, _gy1 = self._to_global_frac(rect.left() / w, rect.top() / h)
        _gx2, _gy2 = self._to_global_frac((rect.right() + 1) / w,
                                          (rect.bottom() + 1) / h)
        norm = (min(1.0, max(0.0, _gx1)), min(1.0, max(0.0, _gy1)),
                min(1.0, max(0.0, _gx2)), min(1.0, max(0.0, _gy2)))
        poly = None
        if mode in ("ellipse", "circle"):
            # Send the shape that was previewed, not its bounding box: the
            # corners would otherwise be uploaded/searched too.
            poly = _ellipse_poly(norm)
        self._reset()
        self._emit((norm, poly), copy_only)

    def _is_tap(self, e):
        mods = e.modifiers()
        if mods & (Qt.KeyboardModifier.ShiftModifier
                   | Qt.KeyboardModifier.ControlModifier
                   | Qt.KeyboardModifier.AltModifier):
            return False          # a modifier is an explicit shape override
        if self.origin is None or self.current is None:
            return False
        # Travel only: a press held still for any length of time and then
        # released is still a tap. Timing it out made slow/careful clicks
        # silently do nothing, and guarding on _press_t could raise if a
        # release somehow arrived without a recorded press.
        moved = (self.current - self.origin).manhattanLength()
        return moved <= TAP_SLOP

    def _emit(self, payload, copy=None):
        """Deliver a finished selection, as a copy or as a search."""
        if copy if copy is not None else getattr(self, "_tmp_copy", False):
            self.copyOnly.emit(payload)
        else:
            self.picked.emit(payload)

    def _handle_tap(self, copy=False):
        """Turn a tap into a selection of whatever object it landed on."""
        nx, ny = self._global_from_point(self.current)
        if self._scan_pending and self.snap:
            # The detector has not answered yet. A muscle-memory click in
            # the first few hundred ms would otherwise select the small
            # fallback box; defer until _on_objects delivers the real ones.
            self._pending_tap = (nx, ny, copy)
            self._reset()
            return
        self._resolve_tap(nx, ny, copy)

    def _resolve_tap(self, nx, ny, copy=False):
        # Tap-to-object is the snap feature: with snap off a click is a
        # plain small-box selection, exactly like a drag of that size.
        box = self.object_at(nx, ny) if self.snap else None
        self._reset()
        if box is not None:
            if logg:
                logg.info("tap selected object %s (score %.2f)", box.rect,
                          box.score)
            self._emit((box.rect, None), copy)
            return
        # No object under the finger. Rather than refuse the gesture, fall back
        # to a small box around the tap: on a dense page the detector has
        # nothing to offer, and a tight crop is still a useful search.
        if logg:
            logg.info("tap hit no object; using a small box at %.3f,%.3f",
                      nx, ny)
        self.missed.emit()
        self._emit((self._tap_rect(nx, ny), None), copy)

    def _reset(self):
        self.origin = self.current = None
        self._last_move_mode = None
        self.path = []
        self._square = False
        self._circle = False
        self._tmp_mode = None
        self._tmp_copy = False
        self._glow_timer.stop()
        self.glow.clear()
        self.update()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            if not e.isAutoRepeat():
                self.cancelled.emit()
            e.accept()
            return
        if (self.origin is not None and not e.isAutoRepeat()
                and e.key() in (Qt.Key.Key_Shift, Qt.Key.Key_Control,
                                Qt.Key.Key_Alt, Qt.Key.Key_Meta)):
            # Modifier pressed mid-drag without the mouse moving: update the
            # preview now instead of at the next move event.
            self._apply_modifiers(e.modifiers())
            if self._is_copy_only(e.modifiers()):
                self._tmp_copy = True
            self.update()
            return
        super().keyPressEvent(e)

    def closeEvent(self, e):
        # The scan thread is *not* parented to this widget; _SCANNERS holds
        # it until its finished signal fires. Never wait for it here:
        # wait(3000) froze the GUI on Esc, and on timeout the old code then
        # discarded a still-running QThread — the exact abort _SCANNERS
        # exists to prevent ("QThread: Destroyed while thread is running").
        # Disconnecting first means a late result cannot touch this widget.
        self._pending_tap = None
        scanner = getattr(self, "_scanner", None)
        if scanner is not None:
            try:
                scanner.found.disconnect(self._on_objects)
            except (TypeError, RuntimeError):
                pass
            self._scanner = None
        self.objects = []
        super().closeEvent(e)


# ----------------------------------------------------------------- lens work

def crop_region(shot_path: str, region: tuple, poly: list | None = None) -> str:
    """Cut the selection out of the full screenshot.

    A lasso also gets a soft alpha mask, so what Lens sees is the circled
    subject rather than the whole bounding box.

    We crop locally rather than leaning on Lens' own region parameter so the
    same request can carry a translation target, and so nothing outside the
    user's selection is ever transmitted.
    """
    global _tmpdir
    if _tmpdir is None:
        _tmpdir = tempfile.mkdtemp(prefix="kcircle-")
    out = os.path.join(_tmpdir, f"crop-{next(_crop_seq)}.png")

    try:
        from PIL import Image, ImageDraw, ImageFilter
    except Exception as exc:                         # noqa: BLE001
        raise RuntimeError("Pillow is required to crop the selection") from exc

    with Image.open(shot_path) as im:
        img = im.convert("RGBA")
    W, H = img.size

    # Region geometry is untrusted input (synthetic events, hand-built
    # calls): reject non-finite values and sort inverted corners instead of
    # trusting them. floor/ceil (not int truncation) so the crop covers the
    # exact pixels the normalised region spans, last column included.
    try:
        rx1, ry1, rx2, ry2 = (float(v) for v in region)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("selection is empty") from exc
    if not all(math.isfinite(v) for v in (rx1, ry1, rx2, ry2)):
        raise RuntimeError("selection is empty")
    x1, x2 = sorted((rx1, rx2))
    y1, y2 = sorted((ry1, ry2))
    box = (max(0, math.floor(x1 * W)), max(0, math.floor(y1 * H)),
           min(W, math.ceil(x2 * W)), min(H, math.ceil(y2 * H)))
    if box[2] - box[0] < 1 or box[3] - box[1] < 1:
        raise RuntimeError("selection is empty")
    cut = img.crop(box)

    L = logg.debug if logg else (lambda *a, **k: None)
    L("crop: screen=%dx%d region=%.3f,%.3f-%.3f,%.3f -> box=%s size=%dx%d "
      "(%.0f%% of screen)", W, H, x1, y1, x2, y2, box,
      box[2] - box[0], box[3] - box[1],
      100.0 * (box[2] - box[0]) * (box[3] - box[1]) / float(W * H))

    masked = False
    if poly and len(poly) >= 3:
        pts = [(int(nx * W) - box[0], int(ny * H) - box[1]) for nx, ny in poly]
        raw_mask = Image.new("L", cut.size, 0)
        ImageDraw.Draw(raw_mask).polygon(pts, fill=255)
        mask = raw_mask.filter(ImageFilter.GaussianBlur(1.2))

        # Trim to what the lasso actually covered, so the upload is tight
        # around the subject instead of its whole bounding box.
        bbox = mask.getbbox()
        if bbox and bbox[2] - bbox[0] > 8 and bbox[3] - bbox[1] > 8:
            cut = cut.crop(bbox)
            mask = mask.crop(bbox)
            raw_mask = raw_mask.crop(bbox)
            L("mask: %d points, trimmed to drawn area %s", len(pts), bbox)

        total = cut.size[0] * cut.size[1]
        # Coverage of the *unblurred* polygon: a collapsed/sliver stroke
        # (diagonal line, open arc closed into a sliver) blurs to near-zero
        # alpha and would upload an effectively blank image — logged before,
        # shipped anyway. Fall back to the plain rectangle the user circled.
        raw_covered = sum(raw_mask.histogram()[1:])
        if total and raw_covered < total * 0.02:
            L("mask covers %.1f%% - degenerate lasso; falling back to the "
              "unmasked rectangle crop", 100.0 * raw_covered / total)
        else:
            # histogram()[i] is the count of pixels with value i; summing
            # 129..255 counts "inside the lasso" in C instead of a Python
            # loop over every pixel of a possibly multi-megapixel crop.
            covered = sum(mask.histogram()[129:])
            L("mask: %d/%d px inside (%.0f%% of the upload)", covered, total,
              100.0 * covered / float(total or 1))
            if covered < total * 0.10:
                L("mask covers almost nothing - the lasso is tiny or "
                  "degenerate")
            elif covered > total * 0.97:
                L("mask covers everything - this will read as a plain "
                  "rectangle")

            # Keep real transparency by default: everything outside the
            # stroke is left see-through rather than filled with an opaque
            # colour. KCIRCLE_CROP_BG=white flattens onto white if a solid
            # background is ever needed. (The Visual-tab upload composites
            # onto white itself; see _upload_page.)
            bg = (os.environ.get("KCIRCLE_CROP_BG") or "transparent").lower()
            cut.putalpha(mask)
            masked = True
            if bg in ("white", "#fff", "solid"):
                base = Image.new("RGBA", cut.size, (255, 255, 255, 255))
                cut = Image.alpha_composite(base, cut).convert("RGB")
                L("crop: flattened onto opaque white (KCIRCLE_CROP_BG=white)")
            else:
                L("crop: transparent outside the lasso")
    elif poly is not None:
        L("mask: skipped, polygon had %d points (need 3+)", len(poly))

    if not masked and cut.mode != "RGB":
        # No mask to preserve: ship a plain RGB crop, compositing any source
        # transparency instead of dropping alpha (which would leak the
        # hidden RGB of a transparent capture).
        cut = _composite_on(cut, (0, 0, 0))

    cut.save(out, "PNG")
    L("crop saved: %s (%dx%d %s)", out, cut.size[0], cut.size[1], cut.mode)
    return out


# QThread objects that are still running. A QThread whose Python wrapper is
# collected while its thread is alive aborts the process ("QThread: Destroyed
# while thread is still running"), so keep a reference until finished fires.
_ACTIVE_WORKERS = set()


def decode_barcodes(crop_path):
    """Decode QR codes / barcodes in a crop, if a decoder is installed.

    Deliberately optional. zxing-cpp is a small self-contained wheel, but it is
    not needed for anything else kcircle does, so it is an extra rather than a
    requirement - install it with `uv pip install zxing-cpp` (or the `qr` extra)
    and QR/barcode searching starts working.

    Without it this returns an empty list and the crop is searched as an image,
    exactly as before. Nothing here runs unless the module is importable.
    """
    try:
        import zxingcpp
    except Exception:                                # noqa: BLE001
        return []
    try:
        from PIL import Image
        with Image.open(crop_path) as im:
            # Composite onto white instead of convert("RGB"): dropping the
            # alpha channel keeps the hidden RGB of a lasso-masked crop, so
            # a QR code *outside* the user's stroke (but inside its bounding
            # box) would be decoded, displayed and auto-copied. Compositing
            # by alpha makes everything outside the selection plain white.
            rgb = _composite_on(im, (255, 255, 255))
            found = zxingcpp.read_barcodes(rgb)
    except Exception as exc:                         # noqa: BLE001
        if logg:
            logg.debug("barcode decode failed: %s", exc)
        return []

    out = []
    seen = set()
    for item in found or []:
        # Per-item guard: one malformed/duplicate detection must never kill
        # the (purely additive) decode stage before the network call.
        try:
            text = getattr(item, "text", "") or ""
            if not text:
                continue
            fmt = str(getattr(item, "format", "") or "")
        except Exception:                            # noqa: BLE001
            continue
        if (fmt, text) in seen:
            continue
        seen.add((fmt, text))
        out.append((fmt, text))
        if logg:
            logg.info("barcode: %s (%d chars)", fmt, len(text))
    return out


def _as_text(value) -> str:
    """Coerce a Lens result field to text without raising.

    The library contract is str, but a version drift returning bytes (or a
    list of fragments) must degrade to something displayable instead of
    raising AttributeError on a GUI-thread slot.
    """
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        return "\n".join(_as_text(v) for v in value)
    return str(value)


def _result_payload(barcodes, ocr, translated, labelled=True, sep="\n\n"):
    """The one clipboard payload shape: codes, then OCR, then translation.

    Panel Copy/auto-copy pass labelled=False (bare code values); the Super
    copy-only path passes labelled=True. All three surfaces previously
    disagreed — the panel dropped the translation that was on screen.
    """
    ocr = _as_text(ocr).strip()
    tr = _as_text(translated).strip()
    if tr and tr.casefold() == ocr.casefold():
        tr = ""
    lines = []
    for fmt, value in barcodes or []:
        value = _as_text(value)
        if not value:
            continue
        if labelled:
            label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
            lines.append(f"[{label}]  {value}")
        else:
            lines.append(value)
    parts = []
    if lines:
        parts.append("\n".join(lines))
    if ocr:
        parts.append(ocr)
    if tr:
        parts.append(f"— translated —\n{tr}")
    return sep.join(parts)


def _composite_on(im, background=(255, 255, 255)):
    """An RGB copy of `im` with any transparency composited onto `background`.

    Opaque images (the common case) come back as a plain convert("RGB").
    """
    from PIL import Image

    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        base = Image.new("RGBA", rgba.size, background + (255,))
        return Image.alpha_composite(base, rgba).convert("RGB")
    return im.convert("RGB")


class LensWorker(QThread):
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)
    # Local, network-free progress: {"_crop": path, "_barcodes": [...]} as
    # soon as the crop exists, plus "_error" if the request then fails. A
    # decoded QR code needs no network, so it must survive one failing.
    partial = pyqtSignal(dict)

    def __init__(self, shot_path: str, region: tuple, translate_to: str | None,
                 poly: list | None = None):
        super().__init__()
        self.shot_path = shot_path
        self.region = region
        self.translate_to = translate_to
        self.poly = poly
        self._crop_path = None

    def run(self):
        crop = None
        barcodes = []
        try:
            from chrome_lens_py import LensAPI

            crop = crop_region(self.shot_path, self.region, self.poly)
            self._crop_path = crop

            # Decode locally and instantly: a QR code on screen should turn
            # into its URL straight away rather than after a round trip.
            # Emitting the crop now also lets the Visual tab start its upload
            # without waiting for the OCR round trip.
            barcodes = decode_barcodes(crop)
            self.partial.emit({"_crop": crop, "_barcodes": barcodes})

            async def go():
                # Explicit timeouts, pinned by the pyproject version range:
                # never rely on library defaults changing under us.
                api = LensAPI(timeout=60, max_retries=2)
                try:
                    # Bound the whole request: an endpoint that accepts the
                    # connection but never answers would otherwise leave the
                    # panel shimmering forever and pin the worker thread.
                    return await asyncio.wait_for(
                        api.process_image(
                            crop,
                            target_translation_language=self.translate_to,
                            output_format="full_text",
                        ), timeout=120)
                finally:
                    # A close failure must never mask the real error.
                    try:
                        await asyncio.wait_for(api.aclose(), timeout=5)
                    except Exception:                # noqa: BLE001
                        pass

            r = asyncio.run(go())
            r["_crop"] = crop
            r["_barcodes"] = barcodes
            self.done.emit(r)
        except Exception as exc:                     # noqa: BLE001
            msg = f"{type(exc).__name__}: {exc}"
            if crop:
                self.partial.emit({"_crop": crop, "_barcodes": barcodes,
                                   "_error": msg})
            self.failed.emit(msg)


def _upload_page(crop_path: str) -> str:
    """Write a self-contained page that POSTs the crop to Lens, and return its
    path. Same trick Chromium itself uses, so it runs in our embedded view
    instead of spawning a browser.

    The page is written to a file and loaded by URL rather than handed to
    setHtml(). QtWebEngine cannot display setHtml() content larger than 2 MB,
    and a full-screen crop base64-encodes well past that, which silently left
    the Visual matches tab blank. A local file has no such limit.
    """
    import base64
    import io

    from PIL import Image

    try:
        with Image.open(crop_path) as im:
            # One bounded, opaque derivative for the web upload: composite
            # any transparency onto white (the raw RGBA file's hidden RGB
            # outside a lasso would otherwise be composited server-side onto
            # an arbitrary background — dark text on transparent can vanish
            # on black), and cap the long edge so a 4K crop is not base64-
            # inflated whole into an HTML file. Raises on an unreadable crop
            # instead of silently uploading with empty dimensions.
            img = _composite_on(im, (255, 255, 255))
            longest = max(img.size)
            if longest > 2048:
                scale = 2048 / float(longest)
                img = img.resize(
                    (max(1, round(img.width * scale)),
                     max(1, round(img.height * scale))),
                    Image.Resampling.LANCZOS)
            dims = f"{img.width}x{img.height}"
            buf = io.BytesIO()
            img.save(buf, "PNG")
            raw = buf.getvalue()
    except Exception as exc:                         # noqa: BLE001
        raise RuntimeError(f"could not prepare crop for upload: {exc}") from exc
    b64 = base64.b64encode(raw).decode()

    page = f"""<!doctype html><meta charset=utf-8>
<body style="background:#202124;color:#9aa0a6;font:13px sans-serif;
             display:flex;align-items:center;justify-content:center;height:100vh">
<div>Uploading selection to Google Lens…</div>
<form id=f method=POST enctype="multipart/form-data"
      action="https://lens.google.com/v3/upload">
  <input name=processed_image_dimensions value="{dims}">
</form>
<script>
(function(){{
  var bin = atob("{b64}");
  var arr = new Uint8Array(bin.length);
  for (var i=0;i<bin.length;i++) arr[i]=bin.charCodeAt(i);
  // The real pixel dimensions matter to Lens; byte length does not.
  var file = new File([arr], "selection.png", {{type:"image/png"}});
  var f = document.getElementById('f');
  var fi = document.createElement('input');
  fi.type='file'; fi.name='encoded_image';
  var dt = new DataTransfer(); dt.items.add(file); fi.files = dt.files;
  f.appendChild(fi);
  HTMLFormElement.prototype.submit.call(f);
}})();
</script>"""

    base, _ = os.path.splitext(crop_path)
    # Unique per attempt: a force-reload must never truncate the very file
    # the engine may still be reading for the in-flight upload.
    out = f"{base}.{next(_upload_seq)}.upload.html"
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    return out


def _allow_local_lens_upload(page) -> None:
    """Allow the local upload document to POST to Lens.

    Chromium blocks local-origin documents from accessing remote URLs by
    default. The Visual tab is intentionally a file:// form that submits the
    selected image to lens.google.com, so enable this narrowly on that page
    rather than on the whole WebEngine profile. Do not enable local file URL
    access: the upload document embeds its crop and needs no other local files.
    """
    settings = page.settings()
    settings.setAttribute(
        QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True
    )
    settings.setAttribute(
        QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, False
    )


class _ExternalPage(QWebEnginePage):
    """Page that routes new-window/popup requests to the user's real browser.

    Without this, "Open link in new tab/window" either no-ops or spawns a
    bare, unmanaged top-level webview with no panel lifecycle. The child
    page's first committed http(s) navigation is handed to the desktop and
    the child discarded; non-http(s) schemes (file:, javascript:) are denied.
    """

    def createWindow(self, window_type):
        child = _ExternalPage(self.profile())

        def _route(url, child=child):
            child.urlChanged.disconnect(_route)
            if url.scheme() in ("http", "https"):
                QDesktopServices.openUrl(url)
            child.deleteLater()

        child.urlChanged.connect(_route)
        return child

# Kept deliberately tiny.
#
# This used to be ~70 lines of !important overrides forcing Google's desktop
# results into a narrow panel: fixed-width flattening, grid-template rewrites,
# flex-direction column on every [style*=flex], and word-break on every
# element. All of it fought Google's own layout while the page was still
# hydrating, and results would appear and then vanish seconds later.
#
# What is left only removes page furniture that is never a result - the
# header and the search box. Results are not restyled or re-wrapped at all;
# they lay out as Google intends at whatever width the panel is. Widen the
# panel if desktop results look cramped.
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Mobile Safari/537.36"
)

DESKTOP_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)

UA_PRESETS = {"mobile": MOBILE_UA, "desktop": DESKTOP_UA}

# Google lays desktop results out in a fixed-width column of roughly this
# width. The panel is usually narrower, so the page is scaled down to fit and
# Chromium does the wrapping natively, instead of us overriding its CSS.


def _settings_path() -> str:
    return os.path.join(_config_dir(), "settings.json")


def load_settings() -> dict:
    """Settings dict, normalised so a corrupt or hand-edited file can never
    crash startup: non-dict JSON becomes {}, an unknown `ua` becomes
    "desktop", and boolean keys are true only when literally `true`
    (bool("false") is True — a string "false" must not enable a feature).
    """
    import json
    try:
        with open(_settings_path()) as fh:
            data = json.load(fh)
    except Exception:                                # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    ua = data.get("ua")
    if not isinstance(ua, str) or ua not in UA_PRESETS:
        data["ua"] = "desktop"
    for key in ("snap", "hint", "autocopy"):
        if key in data:
            data[key] = data[key] is True
    return data


def save_settings(s: dict) -> None:
    try:
        _write_json_atomic(_settings_path(), s)
    except Exception as exc:                         # noqa: BLE001
        if logg:
            logg.warning("could not save settings: %s", exc)


def _update_settings(key, value) -> dict:
    """Merge one setting into a freshly read dict and save it.

    Panel toggles previously wrote back a whole snapshot taken when the
    panel opened, silently discarding any on-disk changes made since.
    """
    data = load_settings()
    data[key] = value
    save_settings(data)
    return data


# ----------------------------------------------------------------- results

def rounded_mask(w: int, h: int, radius: int) -> "QRegion":
    """Clip a frameless window to rounded corners.

    On Wayland the compositor gives no titlebar, so the only way to get soft
    corners is to mask the surface ourselves.
    """
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w, h), radius, radius)
    return QRegion(path.toFillPolygon().toPolygon())


class GlowTrail:
    """The travelling light trail behind a Circle-to-Search stroke.

    A wide soft halo, a tighter mid glow, a bright core, and a spark that rides
    the cursor - the same read as Google's gesture.

    This paints into a QPainter the caller already owns. It is deliberately
    NOT a child widget: a full-size child would paint over the screenshot the
    overlay is showing.
    """

    def __init__(self):
        self.path = QPainterPath()
        self.spark = QPointF()
        self.t = 0.0
        # QPainterPath.isEmpty() is True for a path holding only a moveTo,
        # so a press with no motion yet would paint nothing. Track it.
        self.drawing = False

    def begin(self, at: QPointF):
        self.drawing = True
        self.t = 0.0                # comet restarts at the tail every stroke
        self.spark = at
        self.path = QPainterPath(at)

    def clear(self):
        self.path = QPainterPath()
        self.t = 0.0
        self.drawing = False

    @property
    def active(self):
        return self.drawing

    def paint(self, p):
        if not self.drawing:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        length = self.path.length()
        if length <= 0:
            # pressed but not moved: just the spark
            self._paint_spark(p)
            p.restore()
            return
        head = min(length, self.t * length)

        # 1. soft halo
        for width, alpha, colour in ((26, 26, (150, 190, 255)),
                                     (14, 55, (120, 180, 255)),
                                     (7, 110, (90, 160, 255))):
            pen = QPen(QColor(*colour, alpha))
            pen.setWidth(width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(self.path)

        # 2. bright core
        pen = QPen(QColor(255, 255, 255, 225))
        pen.setWidth(3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawPath(self.path)

        # 3. comet tail: a short bright segment chasing the cursor
        tail = QPainterPath()
        tail_start = max(0.0, head - 110.0)
        for i in range(41):
            d = tail_start + (head - tail_start) * i / 40.0
            pt = self.path.pointAtPercent(min(1.0, d / length))
            if i == 0:
                tail.moveTo(pt)
            else:
                tail.lineTo(pt)
        grad = QLinearGradient(self.path.pointAtPercent(
            tail_start / length), self.path.pointAtPercent(min(1.0, head / length)))
        grad.setColorAt(0.0, QColor(255, 255, 255, 0))
        grad.setColorAt(1.0, QColor(255, 255, 255, 255))
        pen2 = QPen(grad, 5)
        pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen2)
        p.drawPath(tail)

        # 4. spark at the leading edge
        self._paint_spark(p)
        p.restore()

    def _paint_spark(self, p):
        halo = QRadialGradient(self.spark, 22)
        halo.setColorAt(0.0, QColor(255, 255, 255, 190))
        halo.setColorAt(0.35, QColor(140, 190, 255, 120))
        halo.setColorAt(1.0, QColor(120, 170, 255, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(halo))
        p.drawEllipse(self.spark, 22, 22)

        core = QRadialGradient(self.spark, 8)
        core.setColorAt(0.0, QColor(255, 255, 255, 255))
        core.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(core))
        p.drawEllipse(self.spark, 8, 8)


class Shimmer(QWidget):
    """Placeholder sweep shown while the Lens request is in flight."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.pos = -1.0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(28)

    def stop(self):
        self._timer.stop()

    def _tick(self):
        self.pos += 0.035
        if self.pos > 1.4:
            self.pos = -0.4
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = self.rect()

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 16))
        p.drawRoundedRect(QRectF(0, 8, r.width(), 14), 7, 7)
        p.drawRoundedRect(QRectF(0, 30, r.width(), 46), 8, 8)
        p.drawRoundedRect(QRectF(0, 84, int(r.width() * 0.7), 14), 7, 7)
        p.drawRoundedRect(QRectF(0, 106, int(r.width() * 0.45), 14), 7, 7)

        # sweeping highlight
        x = int(self.pos * r.width())
        grad = QLinearGradient(x - 90, 0, x + 90, 0)
        grad.setColorAt(0.0, QColor(255, 255, 255, 0))
        grad.setColorAt(0.5, QColor(215, 230, 255, 55))
        grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(grad))
        p.drawRoundedRect(QRectF(0, 8, r.width(), 112), 8, 8)
        p.end()


class DragBar(QLabel):
    """Header strip that drags the frameless panel around.

    On Wayland a client cannot set its own toplevel position - QWidget.move()
    is ignored by the compositor. The supported route is startSystemMove(),
    which hands the drag to KWin so the pointer drives the window natively.
    """

    def __init__(self, text: str):
        super().__init__(text)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._off = None

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        win = self.window()
        handle = win.windowHandle()
        if handle is not None and handle.startSystemMove():
            return                      # compositor owns the drag now

        # fallback for compositors without the protocol
        self._off = (e.globalPosition().toPoint()
                     - win.frameGeometry().topLeft())
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        if self._off is not None:
            self.window().move(e.globalPosition().toPoint() - self._off)

    def mouseReleaseEvent(self, _):
        self._off = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)


class ResizeGrip(QWidget):
    """Bottom-right corner handle. Frameless windows get no WM resize."""

    def __init__(self, panel: QWidget):
        super().__init__(panel)
        self.panel = panel
        self.setFixedSize(20, 20)
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self._pos = None
        self._size = None

    def paintEvent(self, _):
        p = QPainter(self)
        pen = QPen(QColor(MUTED))
        pen.setWidth(1)
        p.setPen(pen)
        w, h = self.width(), self.height()
        for i in range(1, 4):
            p.drawLine(w - i * 5, h - 2, w - 2, h - i * 5)
        p.end()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._pos = e.globalPosition().toPoint()
            self._size = self.panel.size()

    def mouseMoveEvent(self, e):
        if self._pos and self._size:
            d = e.globalPosition().toPoint() - self._pos
            w, h = clamp_panel_size(self._size.width() + d.x(),
                                    self._size.height() + d.y())
            self.panel.resize(w, h)

    def mouseReleaseEvent(self, _):
        self._pos = self._size = None


class ResultsPanel(QWidget):
    """Small always-on-top card that minimizes to the tray instead of closing."""

    finished = pyqtSignal()
    newCapture = pyqtSignal()
    minimized = pyqtSignal()

    def __init__(self, shot_path: str, region: tuple, translate_to: str | None,
                 poly: list | None = None):
        super().__init__()
        # see SelectionOverlay: no Qt.Tool, or the panel hides behind others
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # Esc needs focus to reach keyPressEvent
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setStyleSheet(f"background:{PANEL_BG}; color:{FG};")
        self.setMinimumSize(MIN_PANEL_W, MIN_PANEL_H)
        self.resize(PANEL_W, PANEL_H)
        self._restore_geometry()
        # Geometry used to be written only from closeEvent, so a resize was
        # lost whenever the app was killed, crashed, or closed from the tray
        # instead of by closing the panel. Saving on a debounce keeps the file
        # current at all times and costs one write per drag, not per pixel.
        self._geom_timer = QTimer(self)
        self._geom_timer.setSingleShot(True)
        self._geom_timer.setInterval(400)
        self._geom_timer.timeout.connect(self._save_geometry)
        self._apply_mask()

        self.shot_path = shot_path
        self.region = region
        self._crop = shot_path
        self._poly = poly
        self._translate_to = translate_to
        self._started = False
        self._closing = False
        self.worker = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 6)
        outer.setSpacing(6)

        # Two rows, because one could not hold everything.
        #
        # Row 1: window controls and page navigation. Row 2: the results tabs
        # and the URL bar. They used to share a single row, which needed about
        # 610px against a 320px minimum - so the URL bar was squeezed out of
        # existence at any realistic panel size. Splitting it gives both room.
        head_row = QHBoxLayout()
        head_row.setSpacing(3)
        self.new_btn = QPushButton("+")
        self.new_btn.setToolTip("Start a new capture")
        # Minimize keeps the app alive so the result stays loaded and can be
        # brought straight back - closing quits, which is not the same thing.
        self.min_btn = QPushButton("\u2013")
        self.min_btn.setToolTip("Minimize to the tray")
        self.min_btn.clicked.connect(self.minimize)
        self.close_btn = QPushButton("\u00d7")
        self.close_btn.setToolTip("Minimize to the tray (Esc)")
        self.close_btn.clicked.connect(self.minimize)
        for b in (self.new_btn, self.min_btn, self.close_btn):
            b.setFixedWidth(28)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(
                "QPushButton{background:#34313d; color:#e6e1e5;"
                "border:none; border-radius:5px; font-size:15px; padding:1px;}"
                "QPushButton:hover{background:#4a4557;}"
            )
        self.new_btn.clicked.connect(self.newCapture.emit)
        head_row.addWidget(self.new_btn)

        # --- page navigation -------------------------------------------
        # Deliberately plain glyphs: no icon theme dependency, and they line
        # up with each other without shipping assets.
        nav_qss = (
            "QPushButton{background:#2b2932; color:#cfccd4;"
            "border:none; border-radius:5px; font-size:14px; padding:2px 8px;}"
            "QPushButton:hover{background:#38343f;}"
            "QPushButton:disabled{color:#5c5866; background:#232128;}"
            "QToolButton{background:#2b2932; color:#cfccd4;"
            "border:none; border-radius:5px; font-size:14px; padding:2px 7px;}"
            "QToolButton:hover{background:#38343f;}"
        )
        self.back_btn = QPushButton("\u2190")
        self.back_btn.setToolTip("Back")
        self.back_btn.clicked.connect(lambda: self._nav("back"))
        self.fwd_btn = QPushButton("\u2192")
        self.fwd_btn.setToolTip("Forward")
        self.fwd_btn.clicked.connect(lambda: self._nav("forward"))
        self.home_btn = QPushButton("\u2302")
        self.home_btn.setToolTip("Home - back to the Lens results")
        self.home_btn.clicked.connect(lambda: self._nav("home"))
        self.hist_btn = QToolButton()
        self.hist_btn.setText("\u22ee")
        self.hist_btn.setToolTip("History")
        self.hist_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.hist_btn.setStyleSheet(nav_qss)
        self.reload_btn = QPushButton("\u21bb")
        self.reload_btn.setToolTip("Reload")
        self.reload_btn.clicked.connect(lambda: self._nav("reload"))
        for b in (self.back_btn, self.fwd_btn, self.home_btn,
                  self.reload_btn, self.hist_btn):
            b.setStyleSheet(nav_qss)
            b.setFixedWidth(30)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setEnabled(False)          # until there is somewhere to go
        for b in (self.back_btn, self.fwd_btn, self.home_btn, self.hist_btn,
                  self.reload_btn):
            head_row.addWidget(b)

        # The current Lens result URL, beside the navigation it belongs to.
        # Lens lands on a google.com/search page with a long ?vsrid= token -
        # worth showing so it can be copied, edited, or opened elsewhere.
        self.url_bar = QLineEdit()
        self.url_bar.setPlaceholderText("results URL")
        self.url_bar.setClearButtonEnabled(True)
        self.url_bar.setFixedHeight(24)
        self.url_bar.setMinimumWidth(46)
        self.url_bar.setStyleSheet(
            f"QLineEdit{{background:#1b1a20; color:{MUTED};"
            "border:1px solid #34313d; border-radius:5px;"
            "padding:0 6px; font-size:11px;}"
            f"QLineEdit:focus{{color:{FG}; border-color:#5a5470;}}"
        )
        self.url_bar.returnPressed.connect(self._url_go)
        self.url_bar.editingFinished.connect(self._url_revert)
        head_row.addWidget(self.url_bar, 1)

        # Small on purpose: the title is a drag handle, not a heading, and it
        # was competing with the buttons for a single row of space.
        self._title_text = "Circle to Search"
        title = DragBar(self._title_text)
        title.setStyleSheet(
            f"color:{ACCENT}; font-size:11px; font-weight:600; padding:0 4px;")
        title.setFixedHeight(18)
        # Small on purpose, and allowed to shrink to a bare strip: it is a
        # drag handle first. At the minimum panel width the eight header
        # buttons plus the URL bar leave about 60px, which is not enough to
        # spell out the name - so the text is dropped and the empty label
        # stays draggable. _fit_header decides when.
        self.title = title
        title.setMinimumWidth(16)
        head_row.addWidget(title)
        head_row.addWidget(self.min_btn)
        head_row.addWidget(self.close_btn)
        outer.addLayout(head_row)

        self.stack = QStackedWidget()
        self.stack.setStyleSheet(
            "QStackedWidget{border:1px solid #34313d;border-radius:6px;}")
        outer.addWidget(self.stack, 1)

        # ---- tab 1: native text (fast, no browser engine involved)
        text_page = QWidget()
        tp = QVBoxLayout(text_page)
        tp.setContentsMargins(12, 10, 12, 10)
        tp.setSpacing(8)

        self.status = QLabel("Working...")
        self.status.setStyleSheet(f"color:{MUTED};")
        tp.addWidget(self.status)

        self.preview = QLabel()
        self.preview.setFixedHeight(96)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setStyleSheet(
            f"background:{DARK}; border:1px solid #3a3742; border-radius:6px;")
        tp.addWidget(self.preview)

        self.text = QLabel()
        # PlainText: OCR/barcode output is literal text. AutoText would
        # interpret (and strip) any <…> markup or entities in recognised
        # code/URLs, so what was displayed would differ from what Copy puts
        # on the clipboard.
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.text.setStyleSheet("font-size:13px;")
        tp.addWidget(self.text, 1)

        # Built here but placed in the panel's single bottom toolbar below, so
        # they stay reachable from the Visual matches tab too - previously they
        # lived inside this page and vanished with it.
        self.copy_btn = QPushButton("Copy text")
        self.copy_btn.setEnabled(False)   # nothing to copy until a result lands
        self.copy_btn.clicked.connect(self.copy_text)
        self.mode_btn = QPushButton()
        self.mode_btn.clicked.connect(self.cycle_mode)
        self.mode_btn.setToolTip(
            "Selection style for the next search.\n\n"
            "corner - drag corner to corner; hold Shift for a square\n"
            "rect   - plain drag\n"
            "lasso  - draw around a subject, like Android Circle to Search\n"
            "ellipse- drag an ellipse\n\n"
            "Hold Shift for lasso and Alt for ellipse mid-drag\n"
            "(in corner mode Shift means square instead)."
        )
        self._settings0 = load_settings()
        self._mode = self._settings0.get("mode", DEFAULT_MODE)
        if self._mode not in SELECTION_MODES:
            self._mode = DEFAULT_MODE
        self._snap = bool(self._settings0.get("snap", True))
        # Opt-in: overwriting the clipboard unasked can lose work.
        self._autocopy = bool(self._settings0.get("autocopy", False))
        self._ua_mode = self._settings0.get("ua", "desktop")
        self._scope = self._settings0.get("scope", "select")
        self._tab = self._settings0.get("tab", 1 if HAVE_WEBENGINE else 0)
        if self._tab not in (0, 1) or (self._tab == 1 and not HAVE_WEBENGINE):
            self._tab = 1 if HAVE_WEBENGINE else 0
        if self._scope not in CAPTURE_SCOPES:
            self._scope = "select"
        self.scope_btn = QPushButton()
        self.scope_btn.clicked.connect(self.cycle_scope)
        self.scope_btn.setToolTip(
            "What gets captured on the next search.\n\n"
            "select - freeze the screen, then draw a region\n"
            "window - the active window, no drawing\n"
            "screen - the whole screen, no drawing"
        )
        self._refresh_scope_btn()
        self.snap_btn = QPushButton()
        self.snap_btn.clicked.connect(self.toggle_snap)
        self.snap_btn.setToolTip(
            "Tap and scribble assist.\n\n"
            "When on, the screen is scanned while the overlay opens and objects "
            "are outlined:\n"
            "  - a click selects the object under it\n"
            "  - a loose scribble snaps to the object it encircles\n\n"
            "Dragging still works exactly as before; this only changes what a "
            "click or a sloppy loop means."
        )
        self._refresh_snap_btn()
        self.autocopy_btn = QPushButton()
        self.autocopy_btn.clicked.connect(self.toggle_autocopy)
        self.autocopy_btn.setToolTip(
            "Copy the result as soon as it arrives.\n\n"
            "Decoded QR/barcode values first, then any text read out of the "
            "selection.\n\n"
            "Off by default: it replaces whatever was already on the "
            "clipboard. The Copy button always works regardless."
        )
        self._refresh_autocopy_btn()
        self.ua_btn = QPushButton(f"UA: {self._ua_mode}")
        self.ua_btn.clicked.connect(self.toggle_ua)
        self.ua_btn.setToolTip(
            "Which Google layout the results use.\n\n"
            "mobile  - reflows to the panel width\n"
            "desktop - richer result set, restyled to fit\n\n"
            "Applies to the Visual matches tab."
        )
        for b in (self.copy_btn, self.mode_btn, self.ua_btn, self.scope_btn,
                  self.snap_btn, self.autocopy_btn):
            b.setStyleSheet(
                "QPushButton{background:#34313d; color:#e6e1e5;"
                "border:none; border-radius:5px; padding:7px 11px;}"
                "QPushButton:hover{background:#413d4d;}"
            )
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_mode_btn()
        self.stack.addWidget(text_page)

        # ---- tab 2: real Google Lens results (embedded, not a browser)
        self.web = None
        if HAVE_WEBENGINE:
            web_page = QWidget()
            wp = QVBoxLayout(web_page)
            wp.setContentsMargins(0, 0, 0, 0)
            self.web = QWebEngineView()
            self.web.setPage(_ExternalPage(self.web.page().profile()))
            # The initial Lens upload page is file:// and must POST remotely.
            # Keep this permission page-scoped; disabling local-file access
            # prevents it from reading any other local URLs.
            _allow_local_lens_upload(self.web.page())
            self.web.page().profile().setHttpUserAgent(
                UA_PRESETS.get(self._ua_mode, MOBILE_UA))
            self.web.loadFinished.connect(self._on_web_loaded)
            self.web.urlChanged.connect(self._sync_url)
            # Use Chromium's own menu (Reload, Open link in new tab/window,
            # Save page, Save link, Copy link address) rather than leaving it
            # to the default, which is not reliably raised on this widget.
            self.web.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu)
            self.web.customContextMenuRequested.connect(self._web_menu)
            wp.addWidget(self.web, 1)
            # status floats over the view instead of stealing a layout row
            self.web_status = QLabel("Loading Google Lens results...", self.web)
            self.web_status.setStyleSheet(
                f"color:{MUTED}; background:#232228cc; padding:3px 7px;"
                "border-radius:4px; font-size:11px;")
            self.web_status.move(6, 6)
            self.web_status.raise_()
            self.stack.addWidget(web_page)
        else:
            self.stack.addWidget(QLabel("PyQt6-WebEngine not installed"))

        # --- the one bottom bar -----------------------------------------
        # Tabs, the result URL and the capture controls share one row under
        # the results. At the full panel width everything fits; narrower, the
        # controls nearest the right edge move into a "»" menu rather than
        # being squeezed. QToolBar was tried first and refused: it clips a
        # button to a few pixels instead of overflowing it, which turned
        # "Shape: lasso" into a single letter and stranded the rest.
        self.bottom = QWidget()
        brow = QHBoxLayout(self.bottom)
        brow.setContentsMargins(0, 0, 0, 0)
        brow.setSpacing(4)

        tab_qss = (
            "QPushButton{background:#26242c; color:#9a96a0;"
            "border:none; border-radius:5px; padding:5px 11px; font-size:13px;}"
            "QPushButton:checked{background:#3a3742; color:#e6e1e5;}"
            "QPushButton:hover{background:#332f3c;}"
        )
        self.tab_text = QPushButton("Text")
        self.tab_visual = QPushButton("Visual matches")
        for b in (self.tab_text, self.tab_visual):
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(tab_qss)
            b.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            brow.addWidget(b)

        # A stretch keeps the tabs left and the overflow button right without
        # pinning either to an edge.
        brow.addStretch(1)

        self._controls = [self.copy_btn, self.mode_btn, self.ua_btn,
                          self.scope_btn, self.snap_btn, self.autocopy_btn]
        for b in self._controls:
            b.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            brow.addWidget(b)

        # Only shown when something has been pushed into it.
        self._overflow = QToolButton()
        self._overflow.setText("\u00bb")
        self._overflow.setToolTip("More controls")
        self._overflow.setPopupMode(
            QToolButton.ToolButtonPopupMode.InstantPopup)
        self._overflow.setFixedWidth(28)
        self._overflow.setCursor(Qt.CursorShape.PointingHandCursor)
        self._overflow.setStyleSheet(
            "QToolButton{background:#34313d; color:#e6e1e5;"
            "border:none; border-radius:5px; font-size:13px; padding:4px;}"
            "QToolButton:hover{background:#413d4d;}"
        )
        self._overflow.setVisible(False)
        self._overflow_sig = None       # signature of the overflow menu contents
        brow.addWidget(self._overflow)
        outer.addWidget(self.bottom)

        self.tab_text.setChecked(self._tab == 0)
        self.tab_visual.setChecked(self._tab == 1)
        self.tab_text.clicked.connect(lambda: self._set_tab(0))
        self.tab_visual.clicked.connect(lambda: self._set_tab(1))

        # Image search is the main event - open on it.
        if self._tab == 1:
            self._select_visual()
        else:
            self.stack.setCurrentIndex(0)

        self._footer_default = "Esc minimize · drag title · corner resize"
        self.footer = QLabel(self._footer_default)
        self.footer.setStyleSheet(f"color:{MUTED}; font-size:11px; padding:0 2px;")
        self.footer.setFixedHeight(16)
        outer.addWidget(self.footer)

        self.grip = ResizeGrip(self)
        self.grip.raise_()

        self.shimmer = Shimmer(self)
        self._place_shimmer()
        self.shimmer.show()

        self._ocr = ""
        self._translated = ""
        self._barcodes = []

        self.place_near_cursor()

        # Esc dismisses the panel without ending the resident app. Scoped to
        # this window (not app-wide): an ApplicationShortcut intercepted Esc
        # even while typing in the URL bar, where Esc should just cancel the
        # edit.
        self._esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc.activated.connect(self._esc_pressed)

    def _esc_pressed(self):
        from PyQt6.QtWidgets import QApplication

        if QApplication.focusWidget() is getattr(self, "url_bar", None):
            # Esc while editing the URL cancels the edit, not the panel.
            self.url_bar.clearFocus()
            self._url_revert()
            return
        self.minimize()

    def show_results(self):
        """Kick off the Lens request and make the panel visible."""
        if getattr(self, "_started", False):
            return
        self._started = True
        self.worker = LensWorker(self.shot_path, self.region,
                                 self._translate_to, self._poly)
        self.worker.done.connect(self.on_result)
        self.worker.failed.connect(self.on_error)
        self.worker.partial.connect(self._on_partial)
        # Hold the thread until it finishes, even if this panel is destroyed
        # first, so it can never be garbage-collected mid-run. The worker is
        # default-captured: closeEvent sets self.worker to None, and a
        # late-bound lambda would then discard None and leak the real worker
        # in _ACTIVE_WORKERS forever.
        _ACTIVE_WORKERS.add(self.worker)
        self.worker.finished.connect(
            lambda w=self.worker: _ACTIVE_WORKERS.discard(w))
        self.worker.start()
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def minimize(self):
        """Get the panel out of the way without discarding the result.

        Deliberately not showMinimized(): this is a frameless always-on-top
        tool window with no taskbar entry, so there would be nothing to click
        to get it back. Instead it just hides, and the app stays running with
        the result loaded.
        """
        if getattr(self, "_closing", False) or not self.isVisible():
            # Esc can be delivered by both the shortcut and keyPressEvent;
            # a second minimize must not re-emit (which re-posts the tray
            # notification) for a panel that is already gone.
            return
        if getattr(self, "_tray_available", True) is False:
            # No system tray: hiding would strand this frameless window with
            # no way back. Close-and-destroy instead (the × becomes a real
            # close on such desktops).
            self._destroying = True
            self.close()
            return
        self._save_geometry()
        self.hide()
        self.minimized.emit()
        if logg:
            logg.info("panel minimized")

    def restore(self):
        """Bring a minimized panel back, anchored where it was left."""
        if self._closing:
            return
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _apply_mask(self):
        self.setMask(rounded_mask(self.width(), self.height(), 14))

    def _cfg_path(self):
        return os.path.join(_config_dir(), "geometry.json")

    def _restore_geometry(self):
        import json
        try:
            with open(self._cfg_path()) as fh:
                g = json.load(fh)
        except Exception:                            # noqa: BLE001
            return
        if not isinstance(g, dict):
            return
        # Clamp: a corrupt or stale file must not resize us off-screen.
        # Size and position are parsed independently, so a bad "x" cannot
        # throw away a good saved size (the old single try/except did).
        w, h = clamp_panel_size(g.get("w", PANEL_W), g.get("h", PANEL_H))
        self.resize(w, h)
        x = _safe_int(g.get("x"), None)
        y = _safe_int(g.get("y"), None)
        if x is not None and y is not None:
            self.move(x, y)
            self._restored_pos = True

    def _save_geometry(self):
        try:
            _write_json_atomic(self._cfg_path(),
                               {"w": self.width(), "h": self.height(),
                                "x": self.x(), "y": self.y()})
        except Exception:                            # noqa: BLE001
            pass

    def _place_shimmer(self):
        """Keep the loading placeholder inside the panel at any size."""
        sh = getattr(self, "shimmer", None)
        if sh is None:
            return
        w = max(160, min(self.width() - 40, 300))
        h = max(96, min(self.height() - 200, 132))
        sh.setGeometry(20, 60, w, h)

    def resizeEvent(self, e):
        # resize() is called during __init__, before the grip/shimmer exist
        grip = getattr(self, "grip", None)
        if grip is not None:
            grip.move(self.width() - grip.width() - 4,
                      self.height() - grip.height() - 4)
            grip.raise_()
        self._place_shimmer()
        self._apply_mask()
        self._fit_bottom_bar()
        self._fit_header()
        # not during __init__, before the timer exists
        timer = getattr(self, "_geom_timer", None)
        if timer is not None:
            timer.start()
        super().resizeEvent(e)

    def _fit_header(self):
        """Drop the title text before the header runs out of room.

        The title is a label with a fixed pixel width; the eight buttons and
        the URL bar are not. Rather than let the layout clip whichever it
        likes, the name is hidden when there is not enough space to spell it
        and the label is left as a small empty strip to drag the window by.
        """
        title = getattr(self, "title", None)
        if title is None:
            return
        row = title.parentWidget()
        if row is None or not row.layout():
            return
        gap = row.layout().spacing()
        glyphs = (self.new_btn, self.back_btn, self.fwd_btn, self.home_btn,
                  self.hist_btn, self.reload_btn, self.min_btn, self.close_btn)
        fixed = sum(g.maximumWidth() for g in glyphs)
        slack = (self.width() - fixed - gap * len(glyphs)
                 - self.url_bar.minimumWidth() - title.minimumWidth())
        needed = title.fontMetrics().horizontalAdvance(self._title_text) + 8
        want = self._title_text if slack >= needed else ""
        if title.text() != want:
            title.setText(want)
            title.setToolTip(self._title_text if not want else "")

    def _fit_bottom_bar(self):
        """Move capture controls into the "»" menu until the bar fits.

        Everything is tried visible first. If the row is wider than the panel,
        the control nearest the right edge is hidden into the overflow menu and
        the measurement is repeated. The tabs and the URL bar are never hidden:
        they are the two things that must stay reachable at any width.

        Called from resizeEvent, so dragging a corner smaller is enough to
        trigger it - there is no separate breakpoint to keep in step.
        """
        if not hasattr(self, "_controls"):
            return                      # still in __init__

        # Count everything the row holds, not just the controls: forgetting the
        # tabs and the inter-item spacing made the first attempt look as though
        # everything fitted, and the layout then compressed the buttons instead.
        layout = self.bottom.layout()
        gap = layout.spacing()

        def needed():
            items = 2                                  # the two tabs
            total = (self.tab_text.sizeHint().width()
                     + self.tab_visual.sizeHint().width())
            for b in self._controls:
                if b.isVisible():
                    items += 1
                    total += b.sizeHint().width()
            if hidden:
                items += 1
                total += self._overflow.sizeHint().width()
            return total + gap * max(0, items - 1)

        hidden = []
        for b in self._controls:
            b.setVisible(True)
        self._overflow.setVisible(False)

        avail = self.bottom.width()
        while needed() > avail and any(b.isVisible() for b in self._controls):
            for b in reversed(self._controls):
                if b.isVisible():
                    b.setVisible(False)
                    hidden.insert(0, b)
                    break

        # Rebuild the overflow menu only when its contents actually change.
        # _fit_bottom_bar runs from resizeEvent, so during a corner drag it
        # fires per pixel; clearing and re-adding actions (and reconnecting
        # signals) every time was pure churn. Button texts are part of the
        # signature because cycling a setting renames its button while it
        # sits in the overflow.
        sig = tuple((b, b.text()) for b in hidden)
        if sig == getattr(self, "_overflow_sig", None):
            self._overflow.setVisible(bool(hidden))
            return
        self._overflow_sig = sig

        menu = self._overflow.menu()
        if menu is None:
            menu = QMenu(self._overflow)
            self._overflow.setMenu(menu)
            menu.aboutToShow.connect(self._overflow_about_to_show)
        menu.clear()

        if hidden:
            self._overflow.setVisible(True)
            for b in hidden:
                action = menu.addAction(b.text())
                action.triggered.connect(b.click)

    def _overflow_about_to_show(self):
        """Relabel overflow actions whose buttons were renamed while hidden.

        _fit_bottom_bar only rebuilds on resize; cycling a setting at a
        narrow width renames its button without any resize, so the menu
        would show the stale label until the panel next changed size.
        """
        if not hasattr(self, "_controls"):
            return
        hidden = [b for b in self._controls if not b.isVisible()]
        sig = tuple((b, b.text()) for b in hidden)
        if sig == getattr(self, "_overflow_sig", None):
            return
        self._overflow_sig = sig
        menu = self._overflow.menu()
        if menu is None:
            return
        menu.clear()
        for b in hidden:
            action = menu.addAction(b.text())
            action.triggered.connect(b.click)

    def place_near_cursor(self):
        """Honour a saved position; only auto-place on the first ever run."""
        # Clamp against the union of every screen's work area, not just the
        # primary: a panel saved on a secondary monitor used to be dragged
        # onto the primary screen on the next launch. When the panel is
        # larger than the work area it anchors to the top-left instead of
        # landing off-screen.
        screens = QGuiApplication.screens()
        if screens:
            g = QRect(screens[0].availableGeometry())
            for scr in screens[1:]:
                g = g.united(scr.availableGeometry())
        else:
            g = _virtual_desktop()

        def clamp_axis(v, lo, hi):
            return max(lo, min(v, max(lo, hi)))

        if getattr(self, "_restored_pos", False):
            x = clamp_axis(self.x(), g.left() + 8,
                           g.right() - self.width() - 8)
            y = clamp_axis(self.y(), g.top() + 8,
                           g.bottom() - self.height() - 8)
            self.move(x, y)
        else:
            x = min(g.right() - self.width() - 24, g.left() + g.width() // 2)
            y = min(g.bottom() - self.height() - 24, g.top() + g.height() // 3)
            self.move(max(g.left() + 24, x), max(g.top() + 24, y))

        self.show()
        self.raise_()

    @staticmethod
    def _load_preview(crop, pw, ph):
        """Decode the preview at (roughly) display size, not full capture res.

        A 4K crop otherwise allocates a ~100 MB QImage on the GUI thread only
        to be scaled down to a 400 px label. QImageReader.setScaledSize lets
        Qt decode at the target size directly.
        """
        try:
            from PyQt6.QtGui import QImageReader

            reader = QImageReader(crop)
            if reader.canRead():
                size = reader.size()
                if size.isValid():
                    fit = size.scaled(pw * 2, ph * 2,
                                      Qt.AspectRatioMode.KeepAspectRatio)
                    reader.setScaledSize(fit)
                return reader.read()
        except Exception:                            # noqa: BLE001
            pass
        return QImage(crop)

    def _on_partial(self, r):
        """Local progress from the worker: the crop exists, QR codes decoded.

        Runs before the network result. Showing decoded codes immediately
        means a QR code is useful even if Lens then times out, and having
        the crop lets the Visual tab upload without waiting for OCR.
        """
        if getattr(self, "_closing", False):
            return
        crop = r.get("_crop")
        if crop:
            self._crop = crop
        barcodes = r.get("_barcodes") or []
        if barcodes:
            self._barcodes = barcodes
        if r.get("_error"):
            # on_error (via failed) renders the failure; keep any decoded
            # codes visible above it instead of discarding them with it.
            parts = []
            for fmt, value in barcodes:
                label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
                parts.append(f"[{label}]  {value}")
            parts.append(r["_error"])
            self.text.setText("\n\n".join(parts))
            if crop and self.stack.currentIndex() == 1:
                self._load_results()
            return
        if barcodes:
            parts = []
            for fmt, value in barcodes:
                label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
                parts.append(f"[{label}]  {value}")
            self.text.setText("\n\n".join(parts))
            self.copy_btn.setEnabled(True)
            self.status.setText("code decoded · searching…")
        if crop and self.stack.currentIndex() == 1:
            self._load_results()

    def on_result(self, r):
        # the panel may have been closed while the request was in flight
        if getattr(self, "_closing", False) or not hasattr(self, "shimmer"):
            return
        self.shimmer.stop()
        self.shimmer.hide()
        crop = r.get("_crop") or self.shot_path
        self._crop = crop
        pw = max(1, self.preview.width() - 12)
        ph = max(1, self.preview.height() - 12)
        img = self._load_preview(crop, pw, ph)
        if img is not None and not img.isNull():
            self.preview.setPixmap(
                QPixmap.fromImage(img).scaled(
                    pw, ph,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )

        ocr = _as_text(r.get("ocr_text")).strip()
        barcodes = r.get("_barcodes") or []
        self._barcodes = barcodes
        self._ocr = ocr

        parts = []
        # A decoded code is the most reliable result there is, so lead with it.
        for fmt, value in barcodes:
            label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
            parts.append(f"[{label}]  {value}")
        if ocr:
            parts.append(ocr)
        tr = _as_text(r.get("translated_text")).strip()
        # Stored even though _copy_payload is the only other consumer: the
        # panel Copy button previously dropped the translation that was on
        # screen (the Super copy-only path kept it — the two disagreed).
        self._translated = ""
        if tr and tr.casefold() != ocr.casefold():
            self._translated = tr
            parts.append(f"— translated —\n{tr}")

        # chrome-lens-py returns detected objects as geometry/segmentation data
        # with no human-readable label, so there is nothing to list here. (The
        # old code looked for an "name" key that this client never emits, so
        # that section could never render.)

        self.text.setText("\n\n".join(parts) if parts else "No text found here.")
        status = f"done · {_as_text(r.get('detected_language')).strip() or 'unknown'}"
        if getattr(self, "_translate_to", None) and not tr:
            status += " · translation unavailable"
        self.status.setText(status)
        self.copy_btn.setEnabled(bool(self._copy_payload()))
        self._auto_copy()

        # the selection crop now exists - the visual tab can finally load
        if self.stack.currentIndex() == 1:
            self._load_results()

    def on_error(self, msg):
        if getattr(self, "_closing", False) or not hasattr(self, "shimmer"):
            return
        self.shimmer.stop()
        self.shimmer.hide()
        self.status.setText("Lens request failed")
        # Keep any locally decoded codes: they needed no network and are
        # still the most reliable part of the result.
        parts = []
        for fmt, value in (getattr(self, "_barcodes", None) or []):
            label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
            parts.append(f"[{label}]  {value}")
        parts.append(msg)
        self.text.setText("\n\n".join(parts))
        self.copy_btn.setEnabled(bool(self._copy_payload()))
        # Say so on the Visual tab too, instead of leaving it stuck on
        # "Waiting for the selection…" for a crop that will never arrive.
        if getattr(self, "web", None) is not None and hasattr(self, "web_status"):
            self.web_status.setText("Lens request failed")
        self.ua_btn.setEnabled(False)
        if logg:
            logg.error("lens request failed: %s", msg)

    def _copy_payload(self):
        """Everything worth putting on the clipboard, as one string.

        Decoded codes come first when there are any: they are exact, whereas
        OCR output can carry its own errors.
        """
        return _result_payload(getattr(self, "_barcodes", None),
                               getattr(self, "_ocr", ""),
                               getattr(self, "_translated", ""),
                               labelled=False)

    def _footer_flash(self, message):
        """Transient footer message; the default hint returns after 4 s."""
        self._footer_token = getattr(self, "_footer_token", 0) + 1
        token = self._footer_token
        self.footer.setText(message)

        def restore():
            if getattr(self, "_footer_token", None) == token:
                self.footer.setText(getattr(
                    self, "_footer_default",
                    "Esc minimize · drag title · corner resize"))
        QTimer.singleShot(4000, restore)

    def copy_text(self):
        from PyQt6.QtWidgets import QApplication
        payload = self._copy_payload()
        if not payload:
            # Never set an empty payload: that silently wipes whatever the
            # user had on their clipboard before opening the panel.
            self._footer_flash("Nothing to copy")
            return
        QApplication.clipboard().setText(payload)
        self._footer_flash("Copied to clipboard")

    def _auto_copy(self):
        """Put the result on the clipboard without being asked.

        Off by default, and deliberately so: silently replacing whatever the
        user had copied is the kind of thing that loses work. Only fires when
        there is something to copy, so a failed or empty search leaves the
        clipboard alone.
        """
        if not getattr(self, "_autocopy", False):
            return
        payload = self._copy_payload()
        if not payload:
            return
        from PyQt6.QtWidgets import QApplication
        QApplication.clipboard().setText(payload)
        self._footer_flash("Copied to clipboard automatically")
        if logg:
            logg.info("auto-copied %d characters", len(payload))

    def _refresh_mode_btn(self):
        names = {
            "rect": "▭ rect",
            "corner": "◱ corner",
            "lasso": "◯ lasso",
            "ellipse": "⬭ ellipse",
            "circle": "◯ circle",
        }
        self.mode_btn.setText("Shape: " + names.get(self._mode, self._mode))

    def cycle_mode(self):
        """Persist the selection style so the next launch starts with it."""
        order = ["lasso", "ellipse", "circle", "rect", "corner"]
        # settings.json may hold a mode this build no longer knows
        if self._mode not in order:
            self._mode = order[0]
        self._mode = order[(order.index(self._mode) + 1) % len(order)]
        self._settings0 = _update_settings("mode", self._mode)
        self._refresh_mode_btn()
        self._footer_flash(f"Next selection: {self._mode}")

    def _refresh_scope_btn(self):
        names = {"select": "▣ select", "window": "▢ window",
                 "screen": "▦ screen"}
        self.scope_btn.setText(names.get(self._scope, self._scope))

    def _refresh_autocopy_btn(self):
        self.autocopy_btn.setText("⧉ auto" if self._autocopy else "⧉")

    def toggle_autocopy(self):
        self._autocopy = not self._autocopy
        self._settings0 = _update_settings("autocopy", self._autocopy)
        self._refresh_autocopy_btn()
        self._footer_flash("Auto-copy " + ("on" if self._autocopy else "off"))

    def _refresh_snap_btn(self):
        self.snap_btn.setText("◎ tap" if self._snap else "○ tap")

    def toggle_snap(self):
        self._snap = not self._snap
        self._settings0 = _update_settings("snap", self._snap)
        self._refresh_snap_btn()
        self._footer_flash("Tap assist " + ("on" if self._snap else "off"))

    def cycle_scope(self):
        self._scope = CAPTURE_SCOPES[
            (CAPTURE_SCOPES.index(self._scope) + 1) % len(CAPTURE_SCOPES)]
        self._settings0 = _update_settings("scope", self._scope)
        self._refresh_scope_btn()
        self._footer_flash(f"Next capture: {self._scope}")

    def toggle_ua(self):
        """Flip between Google's mobile and desktop presentations."""
        if self.web is None:
            return
        self._ua_mode = "desktop" if self._ua_mode == "mobile" else "mobile"
        self._settings0 = _update_settings("ua", self._ua_mode)

        self.ua_btn.setText(f"UA: {self._ua_mode}")
        self.web.page().profile().setHttpUserAgent(UA_PRESETS[self._ua_mode])

        # re-run the search with the new identity
        self._load_results(force=True)

    def _on_web_loaded(self, ok):
        """Re-apply the responsive rules after every navigation."""
        if self.web is None:
            return
        self.web_status.setText("Google Lens results" if ok else "load failed")
        # The status overlay is transient: hide it once results are showing
        # instead of permanently obscuring the top-left of the page.
        self.web_status.setVisible(not ok)
        if not ok:
            # Allow a retry (tab switch / Home / reload) instead of leaving
            # the once-only marker set after a failed upload.
            self._uploaded_crop = None
        self._nav_state()

    def _ensure_visual(self):
        """Navigation acts on the Visual page: reveal it if we're on Text."""
        stack = getattr(self, "stack", None)
        if stack is not None and stack.currentIndex() != 1:
            self._set_tab(1)

    def _url_go(self):
        """Navigate the embedded view to whatever is typed in the bar.

        Connected only to returnPressed: editingFinished also fires on focus
        loss, and committing an unsubmitted edit then made clicking Back
        navigate to the typed URL first. A pending-URL marker (cleared when
        the view's URL catches up) makes Enter idempotent even though
        web.url() still reports the old page until the load commits.
        """
        if self.web is None:
            return
        text = self.url_bar.text().strip()
        if not text:
            return
        if not text.lower().startswith(("http://", "https://")):
            text = "https://" + text
            self.url_bar.setText(text)
        if text == getattr(self, "_pending_url", None):
            return
        if text == self.web.url().toString():
            return
        self._ensure_visual()
        self._pending_url = text
        if logg:
            logg.info("url bar: navigating to %s", QUrl(text).host())
        self.web.load(QUrl(text))

    def _url_revert(self):
        """Focus loss discards an unsubmitted edit, restoring the real URL."""
        if self.web is None or getattr(self, "_pending_url", None):
            return
        u = self.web.url().toString()
        if u and u != "about:blank":
            self.url_bar.setText(u)
            self.url_bar.setCursorPosition(0)

    def _sync_url(self, url=None):
        """Mirror the view's address into the bar unless the user is editing."""
        if self.web is None:
            return
        u = url.toString() if url is not None else self.web.url().toString()
        if u and u == getattr(self, "_pending_url", None):
            self._pending_url = None
        if self.url_bar.hasFocus():
            return
        if u and u != "about:blank":
            self.url_bar.setText(u)
            self.url_bar.setCursorPosition(0)
        self._nav_state()

    def _nav(self, action):
        """Back / forward / home / reload on the embedded page."""
        if self.web is None:
            return
        self._ensure_visual()
        try:
            if action == "back":
                self.web.back()
            elif action == "forward":
                self.web.forward()
            elif action == "reload":
                self.web.reload()
            elif action == "home":
                # "Home" is the Lens result we came from, not a start page.
                if getattr(self, "_uploaded_crop", None):
                    self._load_results(force=True)
        except Exception as exc:                     # noqa: BLE001
            if logg:
                logg.debug("nav %s failed: %s", action, exc)

    def _nav_state(self):
        """Grey out whatever cannot be done from here."""
        if self.web is None:
            return
        hist = self.web.history()
        self.back_btn.setEnabled(hist.canGoBack())
        self.fwd_btn.setEnabled(hist.canGoForward())
        self.home_btn.setEnabled(bool(getattr(self, "_uploaded_crop", None)))
        # Reload must be available exactly when a load failed, and the
        # history menu must be openable at all (it was built but never
        # enabled — a permanently dead button).
        self.reload_btn.setEnabled(True)
        self.hist_btn.setEnabled(True)
        self._fill_history_menu()

    def _fill_history_menu(self):
        """Populate the history dropdown from the engine's own list.

        QWebEngineHistory exposes items() and goToItem() rather than an index
        API, and the URL and title live on the item itself.
        """
        menu = self.hist_btn.menu()
        if menu is None:
            menu = QMenu(self.hist_btn)
            self.hist_btn.setMenu(menu)
        menu.clear()
        if self.web is None:
            return
        hist = self.web.history()
        try:
            entries = []
            for item in hist.items():
                url = item.url().toString()
                title = (item.title() or "").strip()
                if url and url != "about:blank":
                    entries.append((title or url, url))
        except Exception as exc:                     # noqa: BLE001
            if logg:
                logg.debug("history unavailable: %s", exc)
            entries = []
        if not entries:
            empty = menu.addAction("No history yet")
            empty.setEnabled(False)
            return
        current = None
        try:
            item = hist.currentItem()
            current = item.url().toString() if item is not None else None
        except Exception:                            # noqa: BLE001
            current = None
        for title, url in reversed(entries[-25:]):
            action = menu.addAction(("› " if url == current else "") + title[:70])
            action.setToolTip(url)
            action.triggered.connect(
                lambda _checked=False, u=url: self._nav_go(u))

    def _nav_go(self, url):
        if self.web is not None and url:
            self.web.load(QUrl(url))

    def _web_menu(self, pos):
        """A real browser context menu for the results page.

        PyQt 6 exposes no createStandardContextMenu(), so the menu is assembled
        from QWebEnginePage.WebAction instead - the same set Chromium offers:
        Back, Forward, Reload, Copy, Copy link address, Save page, and the
        open/save link actions. Note the name is DownloadLinkToDisk, not
        SaveLinkToDisk; the latter does not exist and raised AttributeError on
        every right-click.

        Nothing is injected into the page to build this; it is a native menu.
        """
        if self.web is None:
            return
        page = self.web.page()
        menu = QMenu(self.web)
        act = page.triggerAction

        def add(action, label, enabled=True):
            item = menu.addAction(label)
            item.setEnabled(enabled)
            item.triggered.connect(lambda _c=False, a=action: act(a))

        wa = QWebEnginePage.WebAction
        add(wa.Back, "Back", self.back_btn.isEnabled())
        add(wa.Forward, "Forward", self.fwd_btn.isEnabled())
        add(wa.Reload, "Reload", self.reload_btn.isEnabled())
        menu.addSeparator()
        browser_item = menu.addAction("Open page in browser")
        browser_item.triggered.connect(
            lambda _c=False: QDesktopServices.openUrl(self.web.url()))
        add(wa.Copy, "Copy")
        add(wa.CopyLinkToClipboard, "Copy link address")
        add(wa.Paste, "Paste")
        menu.addSeparator()
        add(wa.SavePage, "Save page…")
        add(wa.DownloadLinkToDisk, "Save link as…")
        menu.addSeparator()
        add(wa.OpenLinkInNewTab, "Open link in new tab")
        add(wa.OpenLinkInNewWindow, "Open link in new window")
        menu.exec(self.web.mapToGlobal(pos))

    def _select_visual(self):
        """Switch to the Visual matches page and load it if we can."""
        self.tab_visual.setChecked(True)
        self.stack.setCurrentIndex(1)
        self._on_tab(1)

    def _set_tab(self, idx: int):
        """Remember which results tab was last open, and show it.

        The choice is written to settings.json so the tab the user last used
        is the one reopened on the next launch.
        """
        self._tab = idx
        self._settings0 = _update_settings("tab", idx)
        if idx == 1:
            self._select_visual()
        else:
            self.stack.setCurrentIndex(0)

    def _on_tab(self, idx):
        """Only pay for the embedded engine when the user asks for it."""
        if idx == 1 and self.web is not None:
            self._load_results()

    @property
    def _crop_ready(self):
        """True once the worker has produced the real selection crop.

        Until then self._crop is still the full screenshot. Uploading that is
        exactly how the tool ended up searching the whole screen, so the
        visual tab must refuse to load until the crop exists.
        """
        c = getattr(self, "_crop", None)
        return bool(c) and c != self.shot_path and os.path.exists(c)

    def _load_results(self, force=False):
        if self.web is None:
            return
        if not self._crop_ready:
            self.web_status.setText("Waiting for the selection…")
            if logg:
                logg.debug("visual tab requested before the crop exists; "
                           "not uploading the full screenshot")
            return
        # upload each crop exactly once: Google re-renders on resize and on
        # every navigation, and re-POSTing the image each time is both slow
        # and pointless
        if getattr(self, "_uploaded_crop", None) == self._crop and not force:
            return
        # Build the page first, in a handler slot: an exception here must not
        # escape the slot (PyQt aborts on unhandled slot exceptions) nor
        # poison the once-only marker before the load is even issued.
        try:
            page = _upload_page(self._crop)
        except Exception as exc:                     # noqa: BLE001
            self.web_status.setText("Could not prepare the Lens upload")
            self.web_status.setVisible(True)
            if logg:
                logg.error("upload page failed: %s", exc)
            return
        self._uploaded_crop = self._crop
        self.web_status.setText("Contacting Google Lens...")
        self.web_status.setVisible(True)
        if logg:
            logg.info("uploading selection: %s", self._crop)
        # load from a file URL rather than setHtml: a full-screen crop exceeds
        # QtWebEngine's 2 MB setHtml() limit and would render an empty tab
        self.web.load(QUrl.fromLocalFile(page))

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.minimize()

    def _teardown(self, wait_worker=False):
        """The one destroy path: replacement, quit, and no-tray close all use it.

        deleteLater() alone never delivers closeEvent, so cleanup that only
        lived in closeEvent silently never ran on panel replacement: the old
        worker kept uploading a superseded selection, late results could
        auto-copy over a newer search's clipboard, and geometry/tab saves
        were lost. Routing every destroy through here fixes all three.
        Idempotent: safe to call from both closeEvent and replacement.
        """
        if getattr(self, "_torn_down", False):
            return
        self._torn_down = True
        self._closing = True
        if hasattr(self, "shimmer"):
            self.shimmer.stop()
        w = getattr(self, "worker", None)
        if w is not None:
            # Disconnect first: a superseded worker must never touch this
            # panel (or the clipboard) after a newer search has started.
            for sig, slot in ((w.done, self.on_result),
                              (w.failed, self.on_error),
                              (w.partial, self._on_partial)):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            if wait_worker and w.isRunning():
                # quit() cannot stop an asyncio thread; wait briefly, and
                # hand ownership to _ACTIVE_WORKERS regardless (its
                # default-captured finished lambda discards it) — dropping
                # our reference while it runs would abort the process.
                w.wait(1500)
        self.worker = None
        tab = getattr(self, "_tab", None)
        if tab is not None:
            self._settings0 = _update_settings("tab", tab)
        self._save_geometry()
        self.finished.emit()

    def closeEvent(self, e):
        # The panel is never an exit control. Window-manager close requests
        # (including any compositor-provided close gesture) go to the tray.
        # Explicit destroys (tray Quit, no-tray minimize, internal
        # replacement) set _destroying first and go through _teardown.
        if not getattr(self, "_destroying", False):
            e.ignore()
            self.minimize()
            return
        self._teardown(wait_worker=True)
        super().closeEvent(e)


# ----------------------------------------------------------------- main

def _tray_icon():
    """App icon for the tray, if we can find one.

    Prefers the installed themed icon so the tray entry looks like everything
    else in the panel, and falls back to the copy shipped next to the script.
    """
    from PyQt6.QtGui import QIcon
    themed = QIcon.fromTheme("kcircle")
    if not themed.isNull():
        return themed
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("kcircle.svg", "kcircle.png"):
        path = os.path.join(here, name)
        if os.path.exists(path):
            return QIcon(path)
    return QIcon()


def main():
    global logg, HAVE_WEBENGINE
    # The bash launcher did this, but a pip-installed console script does not
    # go through it. Qt reads the platform once, at QApplication construction,
    # so it has to be set before anything below creates one. Keeping it here
    # means both install routes share the same coordinate system: spectacle
    # captures device pixels while Qt reports logical ones, and under XWayland
    # the two disagree.
    if (not os.environ.get("QT_QPA_PLATFORM")
            and os.environ.get("WAYLAND_DISPLAY")):
        # Fallback chain, not a hard pin: forcing exactly "wayland" removes
        # Qt's xcb fallback if the Wayland plugin is missing/broken.
        os.environ["QT_QPA_PLATFORM"] = "wayland;xcb"
    logg = setup_logging()
    # Normalise once at startup: " EN " / "en_US" must not be sent verbatim.
    _translate_raw = (os.environ.get("KCIRCLE_TRANSLATE") or "").strip().lower()
    translate_to = _translate_raw.replace("_", "-") or None

    # Check for the resident process before doing any expensive startup work
    # (notably the QtWebEngine health probe). A relaunch must hand off to the
    # in-memory process immediately, even when its panel is in the tray.
    #
    # Names are per-uid: a global name lets any local user pre-create the
    # shared-memory segment / IPC socket and permanently DoS startup. The
    # legacy (pre-uid) names are still tried first so an upgrade hands off
    # cleanly to a still-running old resident instead of doubling up.
    _ipc_name = f"kcircle-ipc-{os.getuid()}"
    _shm_key = f"kcircle-{os.getuid()}-single-instance"

    def _try_handoff(key, name):
        probe = QSharedMemory(key)
        if not probe.attach():
            return False
        sock = QLocalSocket()
        try:
            sock.connectToServer(name)
            if sock.waitForConnected(200):
                sock.write(b"new-search")
                sock.flush()
                sock.waitForBytesWritten(1000)
                sock.disconnectFromServer()
                return True
            return False
        finally:
            sock.disconnectFromServer()
            probe.detach()

    # One deadline loop alternating handoff and claim: two launches racing
    # (double-click, double shortcut press) used to lose outright — the
    # loser saw no segment yet, failed create() twice 50 ms apart while the
    # winner was still starting, and exited 1 without ever retrying the IPC
    # connect. Now whichever process is second keeps trying both until the
    # winner is actually reachable, so exactly one becomes the resident.
    _shm = QSharedMemory(_shm_key)
    _deadline = time.monotonic() + 3.0
    _claimed = False
    while time.monotonic() < _deadline:
        if _try_handoff("kcircle-single-instance", "kcircle-ipc") \
                or _try_handoff(_shm_key, _ipc_name):
            sys.exit(0)
        if _shm.create(1):
            _claimed = True
            break
        time.sleep(0.05)
    if not _claimed:
        if _try_handoff(_shm_key, _ipc_name):
            sys.exit(0)
        logg.error("could not claim the single-instance marker")
        sys.exit(1)
    _start_relay_socket()

    logg.info("kcircle start (translate=%s, webengine=%s, setting keys=%s)",
              translate_to or "off", HAVE_WEBENGINE,
              sorted(load_settings().keys()))

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    state = {"panel": None, "overlays": []}

    def restore_panel(*_):
        """Restore the one resident session without starting another capture."""
        overlays = state.get("overlays") or []
        if overlays:
            for overlay in overlays:
                overlay.raise_()
                overlay.activateWindow()
            return
        panel = state["panel"]
        if panel is None or panel._closing:
            return
        panel.restore()
        # No explicit dismissal: Qt 6 dropped QSystemTrayIcon.hideMessage(), and
        # the notification expires on its own. Calling it raised AttributeError
        # and made the tray icon - the only way back from minimize - crash.

    # The tray is where a minimized panel goes. Without it the minimize button
    # would hide a frameless, always-on-top window that has no taskbar entry and
    # no visible affordance - it would simply vanish, which is worse than not
    # offering the option at all.
    tray = QSystemTrayIcon(_tray_icon(), app)
    tray.setToolTip("Circle to Search — click to search, right-click for more")
    tray_menu = QMenu()
    tray_menu.addAction("Restore panel", restore_panel)
    # Resolved at click time, by which point begin_capture is defined below.
    tray_menu.addAction("New search", lambda: begin_capture())
    tray_menu.addSeparator()

    def quit_app():
        """Really quit: app.quit() closes every window, and the panel vetoes
        closes that are not flagged _destroying (they become minimize) — so
        Quit must flag the panel first or it just hides it and stays resident.
        """
        state["quitting"] = True
        panel = state["panel"]
        if panel is not None:
            panel._destroying = True
        app.quit()

    tray_menu.addAction("Quit", quit_app)
    tray.setContextMenu(tray_menu)
    # A left or double tray click is the fast search gesture. Restoring an
    # existing result remains available from the right-click menu.
    def on_tray_activated(reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            begin_capture()

    tray.activated.connect(on_tray_activated)
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray.show()
    else:
        # No tray on this desktop. Minimize still works, but there is then
        # nowhere to retrieve the panel from - so say so plainly rather than
        # letting the window vanish.
        if logg:
            logg.info("no system tray: a minimized panel cannot be restored")

    def begin_capture():
        """Show the scan surface immediately, then capture it in background.

        With more than one output (and without the legacy override) there is
        one overlay per screen, each fullscreened on its own output and fed
        its own slice of the capture (see _compute_screen_slices); every
        emission is still in whole-capture normalised coordinates. A single
        screen — or KCIRCLE_ALLOW_MIXED_DPI=1 — keeps the legacy spanning
        overlay. Window/screen scopes never show an overlay, so they always
        use the single hidden one.
        """
        old_overlays = state.get("overlays") or []
        if old_overlays:
            # An external relaunch always means a new search. Replace an
            # in-progress selection rather than silently reusing it.
            state["overlays"] = []
            for old_ov in old_overlays:
                old_ov.close()
            if logg:
                logg.info("restarting the active selection from a relaunch")
        panel = state["panel"]
        if panel is not None:
            panel.hide()
        scope = load_settings().get("scope", "select")
        if scope not in CAPTURE_SCOPES:
            scope = "select"
        screens = QGuiApplication.screens()
        legacy = os.environ.get("KCIRCLE_ALLOW_MIXED_DPI") == "1"
        per_screen = scope == "select" and len(screens) > 1 and not legacy
        overlays = []
        if per_screen:
            for scr in screens:
                ov = SelectionOverlay()
                g = scr.geometry()
                ov.setGeometry(g)
                if os.environ.get("KCIRCLE_NO_SIZE_LOCK") != "1":
                    ov.setFixedSize(g.width(), g.height())
                handle = ov.windowHandle()
                if handle is not None:
                    handle.setScreen(scr)
                overlays.append(ov)
        else:
            overlays = [SelectionOverlay()]
        state["overlays"] = overlays
        shot = None

        def close_overlays():
            if state.get("overlays") is overlays:
                state["overlays"] = []
            for o in overlays:
                o.close()

        def on_capture_failed(message):
            if state.get("overlays") is not overlays:
                return          # superseded by a cancel/relaunch; stay gone
            close_overlays()
            logg.error("capture failed: %s", message)
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.showMessage("Circle to Search",
                                 "Capture failed; still running in the tray",
                                 QSystemTrayIcon.MessageIcon.Warning, 3000)

        def on_captured(shot_path):
            if state.get("overlays") is not overlays:
                # The user cancelled (or relaunched) while spectacle was
                # still grabbing the screen. Showing these overlays now
                # would resurrect a capture the user already dismissed.
                return
            nonlocal shot
            shot = shot_path
            logg.info("captured scope=%s -> %s", scope, shot_path)
            if scope == "select":
                pix = QPixmap(shot_path)
                if pix.isNull() or pix.width() <= 0 or pix.height() <= 0:
                    on_capture_failed("captured image could not be decoded")
                    return
                if per_screen:
                    slices = _compute_screen_slices(
                        screens, pix.width(), pix.height())
                    if slices is None:
                        reason = _mixed_scale_reason(screens) or \
                            "capture size does not match the display layout"
                        on_capture_failed(
                            f"unsupported display layout: {reason}. "
                            "Set KCIRCLE_ALLOW_MIXED_DPI=1 to try the legacy "
                            "single-overlay mapping (selections may be "
                            "misaligned).")
                        return
                    for ov, sl in zip(overlays, slices, strict=True):
                        if not ov.set_shot(shot_path, scan=True, slice_dev=sl):
                            on_capture_failed(
                                "captured image does not match the screen "
                                "geometry")
                            return
                elif not overlays[0].set_shot(shot_path, scan=True):
                    # Validate before showing anything: a primary-only
                    # capture must fail loudly here, not stretch silently
                    # across every output (see SelectionOverlay.set_shot).
                    on_capture_failed(
                        "captured image does not match the screen geometry")
                    return
            else:
                for ov in overlays:
                    ov.set_shot(shot_path, scan=False)
            # Do not cover the desktop while spectacle is capturing it. A
            # visible fullscreen overlay would be captured as the black frame.
            #
            # show(), even with the size pinned, is only an always-on-top
            # window. On Wayland KWin keeps its panel on a higher layer than
            # such windows, so the taskbar showed through the capture - the
            # "two taskbars" artefact, one frozen and one live. A real
            # fullscreen request is what makes KWin hide the panel.
            # BypassWindowManagerHint is ignored by Wayland compositors, so it
            # cannot be used there. Fullscreen is per-output, which is
            # exactly why the multi-screen path uses one overlay per screen.
            for ov in overlays:
                if os.environ.get("KCIRCLE_NO_FULLSCREEN") != "1":
                    # NormCap's order, learned from a tool that actually
                    # covers the panel on this desktop: on Wayland a window
                    # that has never been shown must be shown first. Calling
                    # showFullScreen() on a hidden window makes KWin
                    # fullscreen it inside the work area, leaving the live
                    # taskbar exposed under the frozen one.
                    ov.show()
                    ov.showFullScreen()
                else:
                    ov.show()
                ov.raise_()
                ov.activateWindow()
            cursor_screen = QGuiApplication.screenAt(QCursor.pos())
            primary = next((o for o in overlays
                            if o.screen() is cursor_screen), overlays[0])
            primary.setFocus()
            if logg:
                for ov in overlays:
                    scr = ov.screen()
                    logg.info("overlay shown: %dx%d at %d,%d state=%s "
                              "screen=%s avail=%s",
                              ov.width(), ov.height(), ov.x(), ov.y(),
                              ov.windowState(),
                              scr.geometry() if scr else None,
                              scr.availableGeometry() if scr else None)
            if scope != "select":
                close_overlays()
                show_panel(shot_path, (0.0, 0.0, 1.0, 1.0), None)

        def show_panel(shot_path, region, poly):
            # Keep the scan/copy path fast. WebEngine's safety probe can spawn
            # Chromium and take seconds, but copy-only never needs a panel or
            # browser, so defer it until a result panel is actually required.
            global HAVE_WEBENGINE
            # Background verdict (started at startup/first capture); only an
            # instant pick on a cold cache waits here, and only for a probe
            # already running off-thread.
            if HAVE_WEBENGINE and _webengine_verdict() is not True:
                logg.warning("QtWebEngine is installed but crashes on this system "
                             "(likely a PyQt6/Qt patch mismatch). Disabling the "
                             "Visual matches tab; OCR and translation still work.")
                HAVE_WEBENGINE = False
            old = state["panel"]
            if old is not None:
                old_worker = getattr(old, "worker", None)
                was_running = old_worker is not None and old_worker.isRunning()
                old._destroying = True
                # Explicit teardown (deleteLater alone skips closeEvent):
                # disconnects the old worker so a late result cannot
                # auto-copy over this search, and persists tab/geometry.
                old._teardown()
                if not was_running:
                    _remove_tmp_file(getattr(old, "_crop", None))
                    _remove_tmp_file(getattr(old, "shot_path", None))
                old.deleteLater()
            new = ResultsPanel(shot_path, region, translate_to, poly)
            new._tray_available = QSystemTrayIcon.isSystemTrayAvailable()
            new.newCapture.connect(begin_capture)

            def on_minimized():
                # Say where it went. A frameless always-on-top panel has no
                # taskbar entry, so without this the window just disappears.
                if QSystemTrayIcon.isSystemTrayAvailable():
                    tray.showMessage(
                        "Circle to Search",
                        "Minimized - click the tray icon to restore",
                        QSystemTrayIcon.MessageIcon.Information, 3000)

            def on_finished(panel=new):
                if state.get("panel") is panel:
                    state["panel"] = None

            new.minimized.connect(on_minimized)
            new.finished.connect(on_finished)
            state["panel"] = new
            new.show_results()

        def on_pick(selection):
            if shot is None:
                return
            close_overlays()
            region, poly = selection
            logg.info("picked region=%.3f,%.3f-%.3f,%.3f poly=%s",
                      *region, f"{len(poly)}pts" if poly else "none")
            show_panel(shot, region, poly)

        def on_copy_only(selection):
            """Super was held: copy the text and show nothing else.

            Deliberately independent of the auto-copy setting - holding Super
            is an explicit request to copy, and a panel would defeat the point.
            """
            if shot is None:
                return
            close_overlays()
            region, poly = selection
            logg.info("copy-only region=%.3f,%.3f-%.3f,%.3f poly=%s",
                      *region, f"{len(poly)}pts" if poly else "none")
            worker = LensWorker(shot, region, translate_to, poly)
            _ACTIVE_WORKERS.add(worker)
            worker.done.connect(lambda r: on_copied(r, worker))
            worker.failed.connect(lambda m: on_copy_failed(m, worker))
            worker.partial.connect(lambda r: on_copy_partial(r, worker))
            worker.finished.connect(lambda: _ACTIVE_WORKERS.discard(worker))
            worker.start()

        def _cleanup_copy_files(worker, r=None):
            _remove_tmp_file(getattr(worker, "shot_path", None))
            _remove_tmp_file((r or {}).get("_crop")
                             or getattr(worker, "_crop_path", None))

        def on_copy_partial(r, worker):
            # A decoded code needs no network: copy it even when the Lens
            # request then fails (the failed handler notices the flag and
            # stays quiet instead of reporting a failure after success).
            if not r.get("_error") or getattr(worker, "_partial_copied", False):
                return
            payload = _result_payload(r.get("_barcodes"), "", "",
                                      labelled=True, sep="\n")
            if not payload:
                return
            worker._partial_copied = True
            QApplication.clipboard().setText(payload)
            logg.info("copy-only: decoded code copied despite search "
                      "failure (%s)", r.get("_error"))
            notify("Copied code", payload[:120].replace("\n", " "))
            _cleanup_copy_files(worker, r)

        def on_copied(r, worker):
            payload = _result_payload(r.get("_barcodes"), r.get("ocr_text"),
                                      r.get("translated_text"),
                                      labelled=True, sep="\n")
            _cleanup_copy_files(worker, r)
            if not payload:
                notify("No text found", "Nothing readable in that selection.")
                return
            QApplication.clipboard().setText(payload)
            logg.info("copy-only: %d characters to the clipboard",
                      len(payload))
            notify(f"Copied {len(payload)} characters",
                   payload[:120].replace("\n", " "))

        def on_copy_failed(message, worker):
            _cleanup_copy_files(worker)
            if getattr(worker, "_partial_copied", False):
                return          # already copied the decoded code above
            logg.error("copy-only failed: %s", message)
            notify("Copy failed", str(message)[:160])

        def notify(title, body):
            """Say it happened - with no panel, silence would look broken."""
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.showMessage("Circle to Search", f"{title}\n{body}",
                                 QSystemTrayIcon.MessageIcon.Information, 2500)
            else:
                logg.info("copy-only: %s - %s", title, body)

        def on_cancel():
            # Escape can reach every overlay's application shortcut plus the
            # focused overlay's key handler. Cancellation is idempotent via
            # the list-identity guard so duplicate deliveries (and the
            # other overlays' shortcuts) cannot tear down the tray session.
            if state.get("overlays") is not overlays:
                return
            state["overlays"] = []
            logg.info("cancelled by user")
            for o in overlays:
                o.close()
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.show()
            # Cancelling before a selection does not bring the search window
            # back. The panel is hidden for the capture; a cancelled capture
            # has no new result to show, and re-raising a previous result would
            # be noise. The user can restore it from the tray if they want it.
            return

        for ov in overlays:
            ov.picked.connect(on_pick)
            ov.copyOnly.connect(on_copy_only)
            ov.cancelled.connect(on_cancel)
            # Keep the overlays hidden until the screenshot exists; otherwise
            # the capture tool would record these windows instead of the
            # desktop.
            ov.hide()
            # Esc must work even if KWin refuses us keyboard focus, so grab
            # the key at application level rather than relying on keyPressEvent
            esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), ov)
            esc.setContext(Qt.ShortcutContext.ApplicationShortcut)
            esc.activated.connect(on_cancel)
            ov._esc_shortcut = esc

        def _focus():
            for o in overlays:
                o.raise_()
                o.activateWindow()
                o.update()
            cursor_screen = QGuiApplication.screenAt(QCursor.pos())
            primary = next((o for o in overlays
                            if o.screen() is cursor_screen), overlays[0])
            primary.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        QTimer.singleShot(0, _focus)
        QTimer.singleShot(180, _focus)

        capture_worker = CaptureWorker(scope)
        capture_worker.captured.connect(on_captured)
        capture_worker.failed.connect(on_capture_failed)
        _SCANNERS.add(capture_worker)
        capture_worker.finished.connect(lambda: _SCANNERS.discard(capture_worker))
        capture_worker.start()
    def _poll_relaunch():
        if not _RELAUNCH_REQUESTS.empty():
            _RELAUNCH_REQUESTS.get_nowait()
            begin_capture()

    relay_timer = QTimer()
    relay_timer.setInterval(20)
    relay_timer.timeout.connect(_poll_relaunch)
    relay_timer.start()

    # IPC server: every relaunch starts a new search in the running instance.
    # Owner-only socket, per-uid name, and the token is actually verified:
    # any same-user process connecting used to be able to trigger a capture
    # (and waitForReadyRead blocked the GUI thread for 200 ms per connection).
    _srv = QLocalServer()
    _srv.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    _srv.removeServer(_ipc_name)
    if not _srv.listen(_ipc_name):
        logg.warning("IPC server failed to listen on %s: %s",
                     _ipc_name, _srv.errorString())

    def _ipc_data(conn):
        try:
            data = bytes(conn.readAll())
        except Exception:                            # noqa: BLE001
            data = b""
        if b"new-search" in data:
            QTimer.singleShot(0, begin_capture)
        conn.disconnectFromServer()

    def _on_ipc():
        while _srv.hasPendingConnections():
            conn = _srv.nextPendingConnection()
            if conn is None:
                break
            conn.readyRead.connect(
                lambda c=conn: _ipc_data(c))
            conn.disconnected.connect(lambda c=conn: c.deleteLater())
            if conn.bytesAvailable():
                _ipc_data(conn)
    _srv.newConnection.connect(_on_ipc)

    # SIGTERM/SIGINT (systemd stop, pkill, logout, Ctrl-C): without a handler
    # the process dies instantly — atexit cleanup (tmpdir, relay socket) never
    # runs and captures leak on every stop. Python handlers only execute
    # between bytecodes in the main thread; the 20 ms relay-poll QTimer slot
    # guarantees they run promptly even while app.exec() is in its C loop, and
    # they funnel into the same flagged quit path as the tray.
    def _on_signal(*_args):
        QTimer.singleShot(0, quit_app)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    _start_webengine_probe()
    QTimer.singleShot(60, begin_capture)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
