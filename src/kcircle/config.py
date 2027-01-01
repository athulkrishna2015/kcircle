"""Configuration, settings persistence, logging, and WebEngine health probe."""

import atexit
import importlib.metadata
import itertools
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from logging.handlers import RotatingFileHandler

try:
    __version__ = importlib.metadata.version("kcircle")
except importlib.metadata.PackageNotFoundError:
    __version__ = "3.1.1"

try:
    from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    from PyQt6.QtWebEngineWidgets import QWebEngineView

    HAVE_WEBENGINE = True
except Exception:  # noqa: BLE001
    QWebEnginePage = None
    QWebEngineSettings = None
    QWebEngineView = None
    HAVE_WEBENGINE = False


# ----------------------------------------------------------------- constants

PANEL_W, PANEL_H = 460, 520
MIN_PANEL_W, MIN_PANEL_H = 320, 260
MAX_PANEL_W, MAX_PANEL_H = 4000, 4000
DARK = "#1c1b22"
PANEL_BG = "#232228"
FG = "#e6e1e5"
ACCENT = "#d78ce0"
MUTED = "#9a96a0"

CAPTURE_SCOPES = ["select", "window", "screen"]
PANEL_LAYOUTS = ("side", "bottom")
DEFAULT_PANEL_LAYOUT = "side"

# Free-form first: circling by hand is what Circle to Search is named for and
# it needs no modifier at all. Everything more precise is one keystroke away.
DEFAULT_MODE = "lasso"
SELECTION_MODES = ("lasso", "ellipse", "circle", "rect", "corner")

# How long the pointer stays hidden after the overlay opens. Long
# enough to cover the swap to the frozen frame, short enough that it is
# already back before the user starts aiming at something.
POINTER_REVEAL_MS = 250

# A press-and-release counts as a tap (rather than the start of a drag) below
# this many pixels of travel. Qt reports integer widget coords, so a few px of
# jitter is normal on a trackpad. Duration deliberately does not matter: a
# slow, careful click at one spot is still a tap, and timing it out would make
# long-presses silently do nothing.
TAP_SLOP = 8

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Mobile Safari/537.36"
)


def _default_desktop_ua(platform: str | None = None) -> str:
    plat = platform or sys.platform
    if plat == "darwin":
        os_token = "Macintosh; Intel Mac OS X 10_15_7"
    elif plat == "win32":
        os_token = "Windows NT 10.0; Win64; x64"
    else:
        os_token = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({os_token}) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
    )


DESKTOP_UA = _default_desktop_ua()

UA_PRESETS = {"mobile": MOBILE_UA, "desktop": DESKTOP_UA}

_tmpdir = None
_capture_seq = itertools.count(1)
_crop_seq = itertools.count(1)
_upload_seq = itertools.count(1)

logg = None


# ----------------------------------------------------------------- filesystem

def _config_dir(platform: str | None = None) -> str:
    """Platform-native config directory for kcircle, created on demand.

    Respects XDG_CONFIG_HOME on every OS when explicitly set; otherwise uses:
      - Windows: %APPDATA%\\kcircle
      - macOS:   ~/Library/Application Support/kcircle
      - Linux:   ~/.config/kcircle
    """
    plat = platform or sys.platform
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        base = xdg
    elif plat == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif plat == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.path.expanduser("~/.config")
    d = os.path.join(base, "kcircle")
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
    except OSError:
        os.makedirs(d, exist_ok=True)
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


def _write_json_atomic(path: str, data) -> None:
    """Write JSON via a temp file + rename, so an interrupted write can never
    leave a half-written settings/geometry/probe file behind for the next
    launch to choke on (crash, SIGKILL, full disk)."""
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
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


# ----------------------------------------------------------------- settings

def _settings_path() -> str:
    return os.path.join(_config_dir(), "settings.json")


def load_settings() -> dict:
    """Settings dict, normalised so a corrupt or hand-edited file can never
    crash startup: non-dict JSON becomes {}, an unknown `ua` becomes
    "desktop", and boolean keys are true only when literally `true`
    (bool("false") is True — a string "false" must not enable a feature).
    """
    try:
        with open(_settings_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    ua = data.get("ua")
    if not isinstance(ua, str) or ua not in UA_PRESETS:
        data["ua"] = "desktop"
    layout = data.get("layout")
    if layout is not None and (
        not isinstance(layout, str) or layout not in PANEL_LAYOUTS
    ):
        data["layout"] = DEFAULT_PANEL_LAYOUT
    for key in ("snap", "hint", "autocopy", "auto_dismiss"):
        if key in data:
            data[key] = data[key] is True
    return data


def save_settings(s: dict) -> None:
    try:
        _write_json_atomic(_settings_path(), s)
    except Exception as exc:  # noqa: BLE001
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
    return (
        max(MIN_PANEL_W, min(_safe_int(w, PANEL_W), MAX_PANEL_W)),
        max(MIN_PANEL_H, min(_safe_int(h, PANEL_H), MAX_PANEL_H)),
    )


# ----------------------------------------------------------------- logging

def _log_path():
    return os.path.join(_config_dir(), "kcircle.log")


def _log_level_and_path(level="info"):
    """Resolve (level, path) from KCIRCLE_LOG.

    Accepts a level name ("debug", "info", ...), a numeric level, or a
    filesystem path (containing a separator or ending in .log), in which
    case the level falls back to the `level` argument. Anything else is
    treated as the default file at the requested level.
    """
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
    if os.sep in raw or (os.altsep and os.altsep in raw) or raw.endswith(".log"):
        lvl = as_level(level)
        return (lvl if lvl is not None else logging.INFO), os.path.expanduser(raw)
    return logging.INFO, _log_path()


def setup_logging(level="info"):
    """File + stderr logging.

    KCIRCLE_LOG=debug turns on verbose tracing; KCIRCLE_LOG=<path> overrides
    the file (creating its parent directory if needed). The log is trimmed
    to 512 KB so it cannot grow without bound.
    """
    global logg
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
            except Exception:  # noqa: BLE001
                pass
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"
    )
    parent = os.path.dirname(path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            path = _log_path()  # blocked custom path: fall back, never crash
    try:
        # Rotation alone bounds the file. (A manual truncate here used to
        # wipe the resident instance's log whenever a second, handing-off
        # process ran setup_logging before its single-instance check.)
        fh = RotatingFileHandler(
            path, maxBytes=512 * 1024, backupCount=1, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        root.addHandler(fh)
        try:
            os.chmod(path, 0o600)  # logs can contain OCR text/URLs
        except OSError:
            pass
    except Exception:  # noqa: BLE001
        pass
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
    root.addHandler(sh)
    logg = logging.getLogger("kcircle")
    logg.debug("logging initialised -> %s (%s)", path, lvl)
    return logg


# ------------------------------------------------------------ WebEngine probe

def _webengine_signature() -> str:
    """Identify the Qt/PyQt6 combination in use.

    The probe verdict depends on these, so a change to any of them re-probes.
    """
    try:
        from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR

        qt, pyqt = QT_VERSION_STR, PYQT_VERSION_STR
    except Exception:  # noqa: BLE001
        qt = pyqt = "?"
    return f"py{sys.version_info.major}.{sys.version_info.minor}|qt{qt}|pyqt{pyqt}"


def _probe_cache_path() -> str:
    return os.path.join(_config_dir(), "webengine.json")


def _cached_webengine_ok():
    """Previous verdict, or None if unknown or stale."""
    try:
        with open(_probe_cache_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("sig") == _webengine_signature():
            return bool(data.get("ok"))
    except Exception:  # noqa: BLE001
        pass
    return None


def _cache_webengine(ok: bool) -> None:
    try:
        _write_json_atomic(
            _probe_cache_path(),
            {"sig": _webengine_signature(), "ok": bool(ok)},
        )
    except Exception:  # noqa: BLE001
        pass


def _run_webengine_probe_entrypoint() -> int:
    """In-process WebEngine probe invoked via ``kcircle --probe-webengine``.

    Used by frozen PyInstaller binaries where ``sys.executable`` is the
    bundled executable rather than a Python interpreter that accepts ``-c``.
    """
    if not HAVE_WEBENGINE or QWebEngineView is None:
        return 1
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    app = QApplication(sys.argv[:1] or ["kcircle-probe"])
    view = QWebEngineView()
    view.resize(400, 300)
    view.page().profile().setHttpUserAgent("probe")
    view.setHtml("<html><body>probe</body></html>")
    QTimer.singleShot(900, app.quit)
    return int(app.exec())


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

    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--probe-webengine"]
    else:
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
        cmd = [sys.executable, "-c", probe]

    ok = False
    inconclusive = False
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            timeout=20,
            check=False,
        )
        ok = r.returncode == 0
        if not ok and logg:
            err = (r.stderr or b"").decode(errors="replace").strip().splitlines()
            logg.debug(
                "webengine probe failed rc=%s: %s",
                r.returncode,
                err[-1] if err else "(no stderr)",
            )
    except subprocess.TimeoutExpired:
        inconclusive = True
        if logg:
            logg.debug("webengine probe timed out; not caching the verdict")
    except Exception:  # noqa: BLE001
        ok = False
    if not inconclusive:
        _cache_webengine(ok)
    return ok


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
        except Exception:  # noqa: BLE001
            _WEBENGINE_VERDICT = False
        _WEBENGINE_DONE.set()

    threading.Thread(
        target=_run, name="kcircle-webengine-probe", daemon=True
    ).start()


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
