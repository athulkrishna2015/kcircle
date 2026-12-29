"""Universal screen capture across Linux (Wayland/X11, all DEs), macOS, and Windows."""

import ctypes
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from PyQt6.QtCore import QRect, QThread, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from . import config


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
            "rect": g,
            "dpr": dpr,
            "dw": round(g.width() * dpr),
            "dh": round(g.height() * dpr),
            "pos": None,
        })

    def overlaps_y(a, b):
        return a.top() <= b.bottom() and b.top() <= a.bottom()

    def overlaps_x(a, b):
        return a.left() <= b.right() and b.left() <= a.right()

    anchor = min(
        range(len(infos)),
        key=lambda i: (infos[i]["rect"].y(), infos[i]["rect"].x()),
    )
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
                if gj == gi:  # mirrored output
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
    rects = [
        (
            round(info["pos"][0] - min_x),
            round(info["pos"][1] - min_y),
            info["dw"],
            info["dh"],
        )
        for info in infos
    ]
    canvas_w = max(x + w for x, _y, w, _h in rects)
    canvas_h = max(y + h for _x, y, _w, h in rects)
    if abs(canvas_w - shot_w) > 2 or abs(canvas_h - shot_h) > 2:
        return None
    return rects


def _capture_ratio(shot_path, desktop=None) -> float:
    """Capture pixels per logical (device-independent) screen pixel."""
    desktop = desktop or _virtual_desktop()
    try:
        from PIL import Image

        with Image.open(shot_path) as im:
            width = im.width
    except Exception:  # noqa: BLE001
        return 1.0
    if not width or not desktop.width():
        return 1.0
    return float(width) / float(desktop.width())


def _capture_env() -> dict:
    """Environment for external capture tools.

    Strip QT_QPA_PLATFORM only so Qt-based screenshotters (e.g. spectacle)
    connect to the real display session rather than inheriting an offscreen
    override, while preserving theme and plugin paths.
    """
    return {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}


def _looks_like_png(path: str) -> bool:
    """True only for a structurally complete PNG."""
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
    except Exception:  # noqa: BLE001
        return False


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _valid_png(path: str) -> bool:
    return (
        os.path.exists(path)
        and os.path.getsize(path) > 0
        and _looks_like_png(path)
    )


def _run_cli_capture(
    cmd: list[str], path: str, env: dict, name: str
) -> tuple[bool, str]:
    """Run a CLI screenshot command with one retry on empty/truncated output."""
    last = "no output"
    for _ in range(2):
        _unlink_quiet(path)
        try:
            r = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                timeout=30,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            last = f"{name} timed out after {exc.timeout:g}s"
            continue
        except OSError as exc:
            return False, f"{name} failed to launch: {exc}"
        if r.returncode != 0:
            lines = (r.stderr or b"").decode(errors="replace").strip().splitlines()
            last = lines[-1] if lines else f"exit {r.returncode}"
        if _valid_png(path):
            return True, ""
        last = last if r.returncode != 0 else f"{name} produced no file"
    return False, last


# ------------------------------------------------------- per-backend helpers

def _active_window_geom_wlroots(env: dict) -> str | None:
    """Return 'X,Y WxH' of the focused window on Hyprland or Sway, or None."""
    if shutil.which("hyprctl"):
        try:
            r = subprocess.run(
                ["hyprctl", "activewindow", "-j"],
                check=False,
                capture_output=True,
                timeout=3,
                env=env,
            )
            if r.returncode == 0 and r.stdout:
                data = json.loads(r.stdout.decode(errors="replace"))
                at = data.get("at")
                size = data.get("size")
                if (
                    isinstance(at, list)
                    and len(at) == 2
                    and isinstance(size, list)
                    and len(size) == 2
                    and size[0] > 0
                    and size[1] > 0
                ):
                    return f"{int(at[0])},{int(at[1])} {int(size[0])}x{int(size[1])}"
        except Exception:  # noqa: BLE001
            pass

    if shutil.which("swaymsg"):
        try:
            r = subprocess.run(
                ["swaymsg", "-t", "get_tree"],
                check=False,
                capture_output=True,
                timeout=3,
                env=env,
            )
            if r.returncode == 0 and r.stdout:
                tree = json.loads(r.stdout.decode(errors="replace"))
                stack = [tree]
                while stack:
                    node = stack.pop()
                    if node.get("focused") and isinstance(node.get("rect"), dict):
                        rc = node["rect"]
                        w, h = int(rc.get("width", 0)), int(rc.get("height", 0))
                        if w > 0 and h > 0:
                            return f"{int(rc['x'])},{int(rc['y'])} {w}x{h}"
                    stack.extend(node.get("nodes") or [])
                    stack.extend(node.get("floating_nodes") or [])
        except Exception:  # noqa: BLE001
            pass
    return None


def _capture_spectacle(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("spectacle")
    if not exe:
        return False, "spectacle not found"
    flag = {"select": "-f", "window": "-a", "screen": "-f"}.get(scope, "-f")
    return _run_cli_capture([exe, "-b", "-n", flag, "-o", path], path, env, "spectacle")


def _capture_grim(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("grim")
    if not exe:
        return False, "grim not found"
    cmd = [exe]
    if scope == "window":
        geom = _active_window_geom_wlroots(env)
        if geom:
            cmd.extend(["-g", geom])
    cmd.append(path)
    return _run_cli_capture(cmd, path, env, "grim")


def _capture_gnome_screenshot(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("gnome-screenshot")
    if not exe:
        return False, "gnome-screenshot not found"
    cmd = [exe]
    if scope == "window":
        cmd.append("-w")
    cmd.extend(["-f", path])
    return _run_cli_capture(cmd, path, env, "gnome-screenshot")


def _capture_gnome_dbus(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("gdbus")
    if not exe:
        return False, "gdbus not found"
    if scope == "window":
        cmd = [
            exe, "call", "--session",
            "--dest", "org.gnome.Shell.Screenshot",
            "--object-path", "/org/gnome/Shell/Screenshot",
            "--method", "org.gnome.Shell.Screenshot.ScreenshotWindow",
            "true", "false", "false", path,
        ]
    else:
        cmd = [
            exe, "call", "--session",
            "--dest", "org.gnome.Shell.Screenshot",
            "--object-path", "/org/gnome/Shell/Screenshot",
            "--method", "org.gnome.Shell.Screenshot.Screenshot",
            "false", "false", path,
        ]
    return _run_cli_capture(cmd, path, env, "gnome-shell-dbus")


def _capture_portal(scope: str, path: str, env: dict) -> tuple[bool, str]:
    """Capture via org.freedesktop.portal.Screenshot (GNOME/KDE/COSMIC Wayland)."""
    exe = shutil.which("gdbus")
    if not exe:
        return False, "gdbus not found"
    token = f"kcircle_{os.getpid()}_{next(config._capture_seq)}"
    # Ask the portal for a non-interactive screenshot first; compositors that
    # grant the permission return a file:// URI immediately without prompting.
    py_script = (
        "import os, re, shutil, subprocess, sys, urllib.parse\n"
        "out_path, token = sys.argv[1], sys.argv[2]\n"
        "mon = subprocess.Popen([\n"
        "    'gdbus', 'monitor', '--session',\n"
        "    '--dest', 'org.freedesktop.portal.Desktop',\n"
        "], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)\n"
        "try:\n"
        "    call = subprocess.run([\n"
        "        'gdbus', 'call', '--session',\n"
        "        '--dest', 'org.freedesktop.portal.Desktop',\n"
        "        '--object-path', '/org/freedesktop/portal/desktop',\n"
        "        '--method', 'org.freedesktop.portal.Screenshot.Screenshot',\n"
        "        '',\n"
        "        \"{'handle_token': <'\" + token + \"'>, 'interactive': <false>}\",\n"
        "    ], capture_output=True, text=True, timeout=5)\n"
        "    if call.returncode != 0:\n"
        "        sys.exit(2)\n"
        "    uri = None\n"
        "    for line in mon.stdout:\n"
        "        if token in line and 'Response' in line:\n"
        "            m = re.search(r\"'uri':\\s*<'([^']+)'>\", line)\n"
        "            if m:\n"
        "                uri = m.group(1)\n"
        "            break\n"
        "    if not uri:\n"
        "        sys.exit(3)\n"
        "    src = urllib.parse.unquote(urllib.parse.urlparse(uri).path)\n"
        "    if not os.path.exists(src):\n"
        "        sys.exit(4)\n"
        "    shutil.copyfile(src, out_path)\n"
        "finally:\n"
        "    mon.terminate()\n"
    )
    if getattr(sys, "frozen", False):
        # Frozen binaries cannot invoke python -c; use gdbus directly only
        # via a single-shot call when not frozen.
        return False, "portal helper unavailable in frozen build"
    try:
        r = subprocess.run(
            [sys.executable, "-c", py_script, path, token],
            check=False,
            capture_output=True,
            timeout=15,
            env=env,
        )
        if r.returncode == 0 and _valid_png(path):
            return True, ""
        return False, f"xdg-desktop-portal returned exit {r.returncode}"
    except subprocess.TimeoutExpired:
        return False, "xdg-desktop-portal timed out"
    except OSError as exc:
        return False, f"xdg-desktop-portal failed: {exc}"


def _capture_xfce(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("xfce4-screenshooter")
    if not exe:
        return False, "xfce4-screenshooter not found"
    flag = "-w" if scope == "window" else "-f"
    return _run_cli_capture([exe, flag, "-s", path], path, env, "xfce4-screenshooter")


def _capture_mate(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("mate-screenshot")
    if not exe:
        return False, "mate-screenshot not found"
    cmd = [exe]
    if scope == "window":
        cmd.append("-w")
    cmd.extend(["-f", path])
    return _run_cli_capture(cmd, path, env, "mate-screenshot")


def _capture_scrot(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("scrot")
    if not exe:
        return False, "scrot not found"
    cmd = [exe, "-o"]
    if scope == "window":
        cmd.append("-u")
    cmd.append(path)
    return _run_cli_capture(cmd, path, env, "scrot")


def _capture_maim(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("maim")
    if not exe:
        return False, "maim not found"
    cmd = [exe]
    if scope == "window" and shutil.which("xdotool"):
        try:
            r = subprocess.run(
                ["xdotool", "getactivewindow"],
                check=False,
                capture_output=True,
                timeout=3,
                env=env,
            )
            wid = (r.stdout or b"").decode(errors="replace").strip()
            if r.returncode == 0 and wid.isdigit():
                cmd.extend(["-i", wid])
        except Exception:  # noqa: BLE001
            pass
    cmd.append(path)
    return _run_cli_capture(cmd, path, env, "maim")


def _capture_import(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("import")
    if not exe:
        return False, "import (ImageMagick) not found"
    target = "root"
    if scope == "window" and shutil.which("xdotool"):
        try:
            r = subprocess.run(
                ["xdotool", "getactivewindow"],
                check=False,
                capture_output=True,
                timeout=3,
                env=env,
            )
            wid = (r.stdout or b"").decode(errors="replace").strip()
            if r.returncode == 0 and wid.isdigit():
                target = wid
        except Exception:  # noqa: BLE001
            pass
    return _run_cli_capture([exe, "-window", target, path], path, env, "import")


def _macos_front_window_id(env: dict) -> str | None:
    """Return CGWindowID of the frontmost window on macOS, or None."""
    exe = shutil.which("osascript")
    if not exe:
        return None
    script = (
        'tell application "System Events"\n'
        "  set frontApp to name of first application process whose frontmost is true\n"
        "end tell\n"
        'tell application frontApp to id of window 1'
    )
    try:
        r = subprocess.run(
            [exe, "-e", script],
            check=False,
            capture_output=True,
            timeout=3,
            env=env,
        )
        wid = (r.stdout or b"").decode(errors="replace").strip()
        if r.returncode == 0 and re.fullmatch(r"\d+", wid):
            return wid
    except Exception:  # noqa: BLE001
        pass
    return None


def _capture_screencapture(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("screencapture") or (
        "/usr/sbin/screencapture"
        if os.path.exists("/usr/sbin/screencapture")
        else None
    )
    if not exe:
        return False, "screencapture not found"
    cmd = [exe, "-x", "-t", "png"]
    if scope == "window":
        wid = _macos_front_window_id(env)
        if wid:
            cmd.extend(["-l", wid])
    cmd.append(path)
    return _run_cli_capture(cmd, path, env, "screencapture")


def _win32_foreground_bbox() -> tuple[int, int, int, int] | None:
    """Return (left, top, right, bottom) of the active window on Windows."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None

        class _Rect(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        rect = _Rect()
        # Prefer DWM extended frame bounds (excludes invisible drop shadow).
        dwmapi = getattr(ctypes, "windll", None)
        got = False
        if dwmapi is not None:
            try:
                res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                    hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)
                )
                got = res == 0
            except Exception:  # noqa: BLE001
                got = False
        if not got and not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        if rect.right > rect.left and rect.bottom > rect.top:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:  # noqa: BLE001
        pass
    return None


def _capture_pillow(scope: str, path: str, _env: dict) -> tuple[bool, str]:
    """Capture using Pillow's ImageGrab (Windows, macOS, and X11)."""
    try:
        from PIL import ImageGrab

        kwargs = {}
        if sys.platform == "win32":
            kwargs["all_screens"] = True
            if scope == "window":
                bbox = _win32_foreground_bbox()
                if bbox is not None:
                    kwargs["bbox"] = bbox
        img = ImageGrab.grab(**kwargs)
        if img is None:
            return False, "Pillow ImageGrab returned no image"
        img.save(path, "PNG")
        if _valid_png(path):
            return True, ""
        return False, "Pillow ImageGrab wrote an invalid PNG"
    except Exception as exc:  # noqa: BLE001
        return False, f"Pillow ImageGrab failed: {exc}"



def _capture_flameshot(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("flameshot")
    if not exe:
        return False, "flameshot not found"
    # flameshot full -r writes raw PNG bytes to stdout (avoids filename quirks
    # across flameshot versions where -p takes a directory instead of a file).
    last = "no output"
    for _ in range(2):
        _unlink_quiet(path)
        try:
            r = subprocess.run(
                [exe, "full", "-r"],
                check=False,
                capture_output=True,
                timeout=30,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            last = f"flameshot timed out after {exc.timeout:g}s"
            continue
        except OSError as exc:
            return False, f"flameshot failed to launch: {exc}"
        if r.returncode == 0 and r.stdout:
            try:
                with open(path, "wb") as fh:
                    fh.write(r.stdout)
            except OSError as exc:
                return False, f"failed to write flameshot output: {exc}"
            if _valid_png(path):
                return True, ""
        lines = (r.stderr or b"").decode(errors="replace").strip().splitlines()
        last = lines[-1] if lines else f"flameshot exit {r.returncode}"
    return False, last


def _capture_shutter(scope: str, path: str, env: dict) -> tuple[bool, str]:
    exe = shutil.which("shutter")
    if not exe:
        return False, "shutter not found"
    flag = "-a" if scope == "window" else "-f"
    return _run_cli_capture([exe, flag, "-e", "-n", "-o", path], path, env, "shutter")


def _capture_custom(
    cmd_template: str, scope: str, path: str, env: dict
) -> tuple[bool, str]:
    """Run a user-configured screenshot command template safely (no shell=True).

    Supports ``{out}`` (replaced with the target PNG path) and ``{scope}``.
    If ``{out}`` is omitted, the output path is appended as the final argument.
    """
    try:
        tokens = shlex.split(cmd_template)
    except ValueError as exc:
        return False, f"invalid custom capture command: {exc}"
    if not tokens:
        return False, "empty custom capture command"
    has_out = any("{out}" in tok for tok in tokens)
    cmd = [tok.replace("{out}", path).replace("{scope}", scope) for tok in tokens]
    if not has_out:
        cmd.append(path)
    return _run_cli_capture(cmd, path, env, tokens[0])


_BACKENDS = {
    "spectacle": _capture_spectacle,
    "grim": _capture_grim,
    "gnome-screenshot": _capture_gnome_screenshot,
    "gnome-dbus": _capture_gnome_dbus,
    "portal": _capture_portal,
    "xfce4-screenshooter": _capture_xfce,
    "mate-screenshot": _capture_mate,
    "scrot": _capture_scrot,
    "maim": _capture_maim,
    "flameshot": _capture_flameshot,
    "shutter": _capture_shutter,
    "import": _capture_import,
    "screencapture": _capture_screencapture,
    "pillow": _capture_pillow,
}


def detect_capture_backends(
    platform: str | None = None,
    env: dict | None = None,
    which=None,
) -> list[str]:
    """Ordered list of available screenshot backends for the current OS/DE."""
    plat = platform or sys.platform
    env = os.environ if env is None else env
    which = shutil.which if which is None else which

    forced = (env.get("KCIRCLE_CAPTURE_BACKEND") or "").strip().lower()
    if not forced and env is os.environ:
        saved_backend = config.load_settings().get("capture_backend")
        if isinstance(saved_backend, str):
            forced = saved_backend.strip().lower()
    if forced:
        return [forced] if forced in _BACKENDS else []

    if plat == "win32":
        return ["pillow"]

    if plat == "darwin":
        order = []
        if which("screencapture") or os.path.exists("/usr/sbin/screencapture"):
            order.append("screencapture")
        order.append("pillow")
        return order

    # Linux / BSD: choose backend order by desktop environment and display server
    desktop = (
        env.get("XDG_CURRENT_DESKTOP") or env.get("DESKTOP_SESSION") or ""
    ).lower()
    is_wayland = (
        bool(env.get("WAYLAND_DISPLAY"))
        or env.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    )

    if any(k in desktop for k in ("kde", "plasma")):
        candidates = [
            "spectacle", "portal", "grim", "gnome-screenshot",
            "scrot", "maim", "flameshot", "xfce4-screenshooter", "shutter", "import",
        ]
    elif any(k in desktop for k in ("gnome", "ubuntu", "pop", "budgie", "pantheon")):
        candidates = [
            "gnome-screenshot", "gnome-dbus", "portal", "spectacle",
            "grim", "flameshot", "scrot", "maim", "shutter", "import",
        ]
    elif any(
        k in desktop
        for k in ("sway", "hyprland", "river", "wayfire", "niri", "labwc")
    ):
        candidates = [
            "grim", "portal", "spectacle", "gnome-screenshot",
            "flameshot", "scrot", "maim", "shutter", "import",
        ]
    elif "xfce" in desktop:
        candidates = [
            "xfce4-screenshooter", "flameshot", "scrot", "maim", "shutter", "import",
            "gnome-screenshot", "spectacle", "portal",
        ]
    elif "mate" in desktop:
        candidates = [
            "mate-screenshot", "flameshot", "scrot", "maim", "shutter", "import",
            "gnome-screenshot", "spectacle", "portal",
        ]
    elif "cinnamon" in desktop:
        candidates = [
            "gnome-screenshot", "flameshot", "scrot", "maim", "shutter", "import",
            "spectacle", "portal",
        ]
    elif is_wayland:
        candidates = [
            "spectacle", "grim", "gnome-screenshot", "gnome-dbus", "portal",
            "scrot", "maim", "flameshot", "xfce4-screenshooter",
            "mate-screenshot", "shutter", "import",
        ]
    else:
        candidates = [
            "spectacle", "scrot", "maim", "gnome-screenshot",
            "flameshot", "xfce4-screenshooter", "mate-screenshot",
            "shutter", "import", "portal",
        ]

    # Filter to backends whose CLI tool is actually present.
    cli_bin = {
        "spectacle": "spectacle",
        "grim": "grim",
        "gnome-screenshot": "gnome-screenshot",
        "gnome-dbus": "gdbus",
        "portal": "gdbus",
        "xfce4-screenshooter": "xfce4-screenshooter",
        "mate-screenshot": "mate-screenshot",
        "scrot": "scrot",
        "maim": "maim",
        "flameshot": "flameshot",
        "shutter": "shutter",
        "import": "import",
    }
    available = [name for name in candidates if which(cli_bin[name])]
    if not is_wayland and env.get("DISPLAY"):
        available.append("pillow")
    return available


def _missing_backend_hint(platform: str | None = None) -> str:
    plat = platform or sys.platform
    if plat == "darwin":
        return "macOS Screen Recording permission or screencapture is required"
    if plat == "win32":
        return "Pillow ImageGrab failed to capture the Windows desktop"
    return (
        "no screenshot backend found — install one for your desktop: "
        "spectacle (KDE), gnome-screenshot (GNOME), grim (Sway/Hyprland), "
        "flameshot (any DE), or scrot / maim / xfce4-screenshooter / shutter (X11). "
        "You can also set KCIRCLE_CAPTURE_CMD=\"<tool> {out}\"."
    )


def capture(scope: str = "select") -> str:
    """Grab the screen. Returns a PNG path.

    scope="select"  full screen; the user then draws the region
    scope="window"  the active window only
    scope="screen"  the whole screen, no selection step
    """
    if config._tmpdir is None:
        config._tmpdir = tempfile.mkdtemp(prefix="kcircle-")
    path = os.path.join(config._tmpdir, f"screen-{next(config._capture_seq)}.png")

    env = _capture_env()
    custom_cmd = (os.environ.get("KCIRCLE_CAPTURE_CMD") or "").strip()
    if not custom_cmd:
        saved_cmd = config.load_settings().get("capture_cmd")
        if isinstance(saved_cmd, str):
            custom_cmd = saved_cmd.strip()
    if custom_cmd:
        ok, err = _capture_custom(custom_cmd, scope, path, env)
        if ok:
            return path
        raise RuntimeError(f"custom capture failed for scope={scope}: {err}")

    backends = detect_capture_backends()
    if not backends:
        raise RuntimeError(_missing_backend_hint())
    errors = []
    for name in backends:
        fn = _BACKENDS[name]
        ok, err = fn(scope, path, env)
        if ok:
            if config.logg:
                config.logg.debug(
                    "captured scope=%s via %s -> %s (%d bytes)",
                    scope,
                    name,
                    path,
                    os.path.getsize(path),
                )
            return path
        errors.append(f"{name}: {err}")
        if config.logg:
            config.logg.debug("capture backend %s failed: %s", name, err)

    raise RuntimeError(f"capture failed for scope={scope}: {'; '.join(errors)}")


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
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
