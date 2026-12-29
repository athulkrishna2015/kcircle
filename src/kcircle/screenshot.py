"""Screen capture, multi-monitor slice derivation, and PNG validation."""

import os
import shutil
import subprocess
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


def _spectacle_env() -> dict:
    """Environment for the spectacle child process.

    Strip QT_QPA_PLATFORM only so spectacle uses the real display session
    while preserving QT_QPA_PLATFORMTHEME / _PLUGIN_PATH.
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


def capture(scope: str = "select") -> str:
    """Grab the screen. Returns a PNG path.

    scope="select"  full screen; the user then draws the region
    scope="window"  the active window only
    scope="screen"  the whole screen, no selection step
    """
    if config._tmpdir is None:
        config._tmpdir = tempfile.mkdtemp(prefix="kcircle-")
    path = os.path.join(config._tmpdir, f"screen-{next(config._capture_seq)}.png")

    spectacle = shutil.which("spectacle")
    if not spectacle:
        raise RuntimeError("spectacle not found - cannot capture the screen")

    flag = {"select": "-f", "window": "-a", "screen": "-f"}.get(scope, "-f")
    env = _spectacle_env()
    last = "no output"
    for _ in range(2):
        try:
            os.unlink(path)
        except OSError:
            pass
        try:
            r = subprocess.run(
                [spectacle, "-b", "-n", flag, "-o", path],
                check=False,
                capture_output=True,
                timeout=30,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            last = f"spectacle timed out after {exc.timeout:g}s"
            continue
        if r.returncode != 0:
            lines = (r.stderr or b"").decode(errors="replace").strip().splitlines()
            last = lines[-1] if lines else f"exit {r.returncode}"
        if (
            os.path.exists(path)
            and os.path.getsize(path) > 0
            and _looks_like_png(path)
        ):
            if config.logg:
                config.logg.debug(
                    "captured scope=%s -> %s (%d bytes)",
                    scope,
                    path,
                    os.path.getsize(path),
                )
            return path
        last = last if r.returncode != 0 else "spectacle produced no file"

    raise RuntimeError(f"capture failed for scope={scope}: {last}")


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
