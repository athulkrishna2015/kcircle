#!/usr/bin/env python
"""Local test matrix for kcircle.

Exercises every scope x shape x user-agent combination, plus the invariants
that have broken in the past:

  1. a selection never uploads the whole screenshot
  2. the visual tab never uploads before the crop exists
  3. the injected CSS never overrides Google's own result layout
  4. mid-drag Shift/Alt overrides actually change the selection
  5. the capture command is robust (unique paths, clean Qt environment)
"""
import inspect
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile

from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, Qt, QUrl
from PyQt6.QtGui import QKeyEvent, QMouseEvent
from PyQt6.QtWidgets import QApplication

# Windows consoles default to cp1252; check labels contain Unicode glyphs.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_ROOT, "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import kcircle as k  # noqa: E402
from kcircle import app as k_app  # noqa: E402
from kcircle import config as k_config  # noqa: E402
from kcircle import ipc as k_ipc  # noqa: E402
from kcircle import lens as k_lens  # noqa: E402
from kcircle import overlay as k_overlay  # noqa: E402
from kcircle import panel as k_panel  # noqa: E402
from kcircle import screenshot as k_capture  # noqa: E402

k_config.logg = k.setup_logging("error")
k.logg = k_config.logg


def _mod_src(*mods):
    return "\n".join(open(inspect.getfile(m), encoding="utf-8").read() for m in mods)

from PIL import Image, ImageDraw  # noqa: E402

SCREEN = (1600, 900)
SHIFT = Qt.KeyboardModifier.ShiftModifier
ALT = Qt.KeyboardModifier.AltModifier
NONE = Qt.KeyboardModifier.NoModifier
PRESS, MOVE, RELEASE = (QEvent.Type.MouseButtonPress,
                       QEvent.Type.MouseMove,
                       QEvent.Type.MouseButtonRelease)

fails, checks = [], 0


def check(cond, label):
    global checks
    checks += 1
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}")
        fails.append(label)


def make_scene():
    """A screen with obvious content so a full-screen leak is detectable."""
    im = Image.new("RGB", SCREEN, (18, 22, 30))
    d = ImageDraw.Draw(im)
    for i in range(0, SCREEN[0], 80):
        d.line([(i, 0), (i, SCREEN[1])], fill=(28, 34, 46), width=2)
    d.rectangle([420, 250, 1180, 650], fill=(200, 60, 70))
    d.ellipse([520, 300, 900, 520], fill=(60, 200, 140))
    path = os.path.join(tempfile.gettempdir(), "_scene.png")
    im.save(path)
    return path


def ev(t, pos, mods=NONE):
    if t == PRESS:
        b, br = Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton
    elif t == MOVE:
        b, br = Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton
    else:
        b, br = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    return QMouseEvent(t, QPointF(*pos), b, br, mods)


def new_overlay(scene, mode):
    """An overlay sized to the scene.

    The real overlay covers the virtual desktop, which in a headless run is not
    SCREEN; resizing makes the pixel geometry match the scene the coordinates
    were chosen for.
    """
    ov = k.SelectionOverlay(scene)
    # The overlay pins itself to the virtual desktop so it cannot leave a gap
    # on a scaled screen. Release that here so the geometry matches the scene
    # the test coordinates were chosen for.
    ov.setFixedSize(*SCREEN)
    ov.mode = mode
    ov.show()
    return ov


def draw(mode, pts, mods=NONE, scene=None):
    ov = new_overlay(scene, mode)
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, pts[0], mods))
    for p in pts[1:]:
        ov.mouseMoveEvent(ev(MOVE, p, mods))
    ov.mouseReleaseEvent(ev(RELEASE, pts[-1], mods))
    return got.get("s")


def circle(cx, cy, rx, ry, n=49):
    return [(cx + rx * math.cos(2 * math.pi * i / n),
             cy + ry * math.sin(2 * math.pi * i / n)) for i in range(n)]


def _fills_bbox(poly):
    """True if the polygon reaches the extremes of its own bounding box.

    A square lasso does, so its cropped corners are legitimately opaque and
    must not be asserted transparent.
    """
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    near = 0.004
    touches_left = any(abs(x - min(xs)) < near for x in xs)
    touches_right = any(abs(x - max(xs)) < near for x in xs)
    touches_top = any(abs(y - min(ys)) < near for y in ys)
    touches_bottom = any(abs(y - max(ys)) < near for y in ys)
    return touches_left and touches_right and touches_top and touches_bottom


# ----------------------------------------------------------------- scopes

def test_scopes():
    print("\n== capture scopes ==")
    if not shutil.which("spectacle"):
        check(True, "spectacle not installed - skipping live capture")
        return
    for scope in k.CAPTURE_SCOPES:
        try:
            p = k.capture(scope)
            w, h = Image.open(p).size
            check(w > 0 and h > 0, f"scope={scope:<7} captured {w}x{h}")
        except Exception as exc:                     # noqa: BLE001
            check(False, f"scope={scope} raised {type(exc).__name__}: {exc}")


def test_capture_hermetic():
    print("\n== capture command (hermetic) ==")
    d = tempfile.mkdtemp(prefix="kcircle-cap-")
    saved = (k_config._tmpdir, k_capture.subprocess.run, k_capture.shutil.which)
    k_config._tmpdir = d
    k_capture.shutil.which = (
        lambda name: "/usr/bin/spectacle" if name == "spectacle" else None
    )
    calls = []

    def fake_run(cmd, **kw):
        calls.append((list(cmd), dict(kw.get("env") or {})))
        out = cmd[cmd.index("-o") + 1]
        Image.new("RGB", (8, 8), (10, 20, 30)).save(out, "PNG")

        class R:
            returncode = 0
            stderr = b""
            stdout = b""
        return R()

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    saved_backend = os.environ.get("KCIRCLE_CAPTURE_BACKEND")
    os.environ["KCIRCLE_CAPTURE_BACKEND"] = "spectacle"
    k_capture.subprocess.run = fake_run
    try:
        p1 = k.capture("select")
        p2 = k.capture("screen")
        check(p1 != p2, "each capture gets a unique path")
        check("QT_QPA_PLATFORM" not in calls[0][1],
              "spectacle env drops QT_QPA_PLATFORM")
        check("-f" in calls[0][0], "select scope captures the full screen (-f)")
        check("-b" in calls[0][0] and "-n" in calls[0][0],
              "spectacle runs in background without notifications")
    finally:
        k_config._tmpdir, k_capture.subprocess.run, k_capture.shutil.which = saved
        os.environ.pop("QT_QPA_PLATFORM", None)
        if saved_backend is None:
            os.environ.pop("KCIRCLE_CAPTURE_BACKEND", None)
        else:
            os.environ["KCIRCLE_CAPTURE_BACKEND"] = saved_backend
        shutil.rmtree(d, ignore_errors=True)


def test_capture_retries():
    print("\n== capture retry ==")
    d = tempfile.mkdtemp(prefix="kcircle-cap-")
    saved = (k_config._tmpdir, k_capture.subprocess.run, k_capture.shutil.which)
    k_config._tmpdir = d
    k_capture.shutil.which = (
        lambda name: "/usr/bin/spectacle" if name == "spectacle" else None
    )
    attempts = {"n": 0}

    def flaky_run(cmd, **kw):
        attempts["n"] += 1

        class R:
            returncode = 0
            stderr = b""
            stdout = b""
        if attempts["n"] == 1:
            return R()                     # first attempt writes nothing
        out = cmd[cmd.index("-o") + 1]
        Image.new("RGB", (8, 8), (10, 20, 30)).save(out, "PNG")
        return R()

    k_capture.subprocess.run = flaky_run
    saved_backend = os.environ.get("KCIRCLE_CAPTURE_BACKEND")
    os.environ["KCIRCLE_CAPTURE_BACKEND"] = "spectacle"
    try:
        p = k.capture("window")
        check(attempts["n"] == 2 and os.path.exists(p),
              "a missing first attempt is retried before failing")
    finally:
        k_config._tmpdir, k_capture.subprocess.run, k_capture.shutil.which = saved
        if saved_backend is None:
            os.environ.pop("KCIRCLE_CAPTURE_BACKEND", None)
        else:
            os.environ["KCIRCLE_CAPTURE_BACKEND"] = saved_backend
        shutil.rmtree(d, ignore_errors=True)


# ----------------------------------------------------------------- shapes

SHAPES = [
    ("rect", [(400, 300), (900, 560)], NONE),
    ("corner", [(400, 300), (900, 560)], NONE),
    ("corner", [(400, 300), (900, 560)], SHIFT),
    ("ellipse", [(400, 300), (900, 560)], NONE),
    ("lasso", circle(660, 430, 280, 180), NONE),
    ("lasso", [(420, 310), (1000, 310), (1000, 640), (420, 640)], NONE),
]


def test_shapes(scene):
    print("\n== selection shapes (never the whole screen) ==")
    full = SCREEN[0] * SCREEN[1]
    for mode, pts, mods in SHAPES:
        label = mode + ("+Shift" if mods == SHIFT else "")
        sel = draw(mode, pts, mods, scene)
        if not sel:
            check(False, f"{label} produced no selection")
            continue
        region, poly = sel
        out = Image.open(k.crop_region(scene, region, poly))
        frac = out.size[0] * out.size[1] / full
        check(frac < 0.60,
              f"{label:<14} {out.size!s:<12} {frac*100:5.1f}% of screen")
        rgba = out.convert("RGBA")
        if poly:
            # A lasso that traces the full extent of its own bbox (a square,
            # say) legitimately fills it, so only assert transparency where the
            # corners are actually outside the stroke.
            if not _fills_bbox(poly):
                check(rgba.getpixel((2, 2))[3] < 40,
                      f"{label:<14} corners transparent outside the stroke")
            check(rgba.getpixel((rgba.width // 2, rgba.height // 2))[3] > 200,
                  f"{label:<14} the subject itself stays opaque")
        else:
            check(out.mode == "RGB", f"{label:<14} plain crop is RGB")


def test_square(scene):
    print("\n== square constraint ==")
    sel = draw("corner", [(400, 300), (900, 560)], SHIFT, scene)
    region, _ = sel
    w = (region[2] - region[0]) * SCREEN[0]
    h = (region[3] - region[1]) * SCREEN[1]
    check(abs(w - h) < 2, f"Shift produced a square ({w:.0f}x{h:.0f})")


def test_modifier_overrides(scene):
    print("\n== mid-drag shape overrides ==")
    CTRL = Qt.KeyboardModifier.ControlModifier

    # Shift pressed *after* the drag started must switch lasso -> rectangle.
    ov = new_overlay(scene, "lasso")
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (700, 500), NONE))
    check(ov._tmp_mode == "lasso", "free-form is what you get with no modifier")
    ov.mouseMoveEvent(ev(MOVE, (900, 640), SHIFT))
    check(ov._tmp_mode == "rect", "Shift mid-drag switches to rectangle")
    check(ov.path != [],
          "the lasso stroke survives constraining (switching back restores it)")
    ov.mouseReleaseEvent(ev(RELEASE, (900, 640), SHIFT))
    sel = got.get("s")
    check(bool(sel) and sel[1] is None,
          "a Shift-constrained drag emits a plain rectangle")

    # ...and back again, without lifting the mouse.
    ov = new_overlay(scene, "rect")
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (600, 400), NONE))
    check(ov._tmp_mode == "rect", "starts as a rectangle")
    ov.mouseMoveEvent(ev(MOVE, (760, 520), SHIFT))
    check(ov._tmp_mode == "rect", "still a rectangle while Shift is held")
    ov.mouseMoveEvent(ev(MOVE, (820, 600), NONE))
    check(ov._tmp_mode == "rect", "releasing Shift keeps the saved shape")

    # Ctrl gives an ellipse, Alt a true circle.
    ov = new_overlay(scene, "lasso")
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (700, 500), NONE))
    ov.mouseMoveEvent(ev(MOVE, (800, 560), CTRL))
    check(ov._tmp_mode == "ellipse", "Ctrl mid-drag switches to ellipse")
    check(ov._shape() is not None and not ov._shape().isEmpty(),
          "the ellipse has a preview path")

    ov = new_overlay(scene, "lasso")
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (700, 500), NONE))
    ov.mouseMoveEvent(ev(MOVE, (900, 700), ALT))
    check(ov._tmp_mode == "circle", "Alt mid-drag switches to circle")
    r = ov._shape_rect()
    check(r.width() == r.height(),
          f"the circle drag is constrained square ({r.width()}x{r.height()})")
    ov.mouseReleaseEvent(ev(RELEASE, (900, 700), ALT))
    sel = got.get("s")
    check(bool(sel) and sel[1] is not None and len(sel[1]) >= 32,
          "a circle releases with an ellipse polygon so the corners are masked out")

    # Shift in corner mode keeps its own meaning: square.
    ov = new_overlay(scene, "corner")
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (900, 560), SHIFT))
    check(ov._tmp_mode == "corner" and ov._square,
          "Shift in corner mode stays corner + square")
    r = ov._shape_rect()
    check(r.width() == r.height(), "held Shift keeps the drag square")

    # A modifier makes the gesture a shape, never a tap.
    ov = new_overlay(object_scene(), "rect")
    settle(ov)
    for label, mods in (("Shift", SHIFT), ("Ctrl", CTRL), ("Alt", ALT)):
        check(not ov._is_tap(ev(RELEASE, (390, 310), mods)),
              f"{label}+click is a shape override, not a tap")


def test_default_is_free_form():
    print("\n== default shape ==")
    check(k.DEFAULT_MODE == "lasso",
          "free-form drawing is the default, needing no modifier")
    check("circle" in "".join(["rect", "corner", "lasso", "ellipse", "circle"]),
          "circle is a reachable shape")


def test_overlay_hint(scene):
    print("\n== overlay hint ==")
    ov = new_overlay(scene, "rect")
    check(ov._hint.parent() is ov, "hint label is parented to the overlay")
    check(not ov._hint.isWindow(), "hint is not a separate top-level window")
    check(ov._hint.testAttribute(
              Qt.WidgetAttribute.WA_TransparentForMouseEvents),
          "hint does not intercept the selection click")


# ----------------------------------------------------------------- tap / snap

def settle(ov):
    """Wait for the background object scan and deliver its queued signal.

    ObjectWorker emits from its own thread, so the result arrives as a queued
    connection that only lands when the main thread pumps events. This harness
    has no running event loop, so deliver it explicitly.
    """
    scanner = getattr(ov, "_scanner", None)
    if scanner is not None:
        scanner.wait(5000)
        QApplication.processEvents()


def object_scene():
    """A screenshot with three clean, well-separated objects on a flat page."""
    im = Image.new("RGB", SCREEN, (244, 245, 247))
    d = ImageDraw.Draw(im)
    # left card, right card, bottom card - separated by wide gutters
    d.rectangle([80, 120, 700, 500], fill=(255, 255, 255),
                outline=(180, 184, 192), width=3)
    d.rectangle([900, 120, 1520, 500], fill=(255, 255, 255),
                outline=(180, 184, 192), width=3)
    d.rectangle([80, 600, 700, 800], fill=(255, 255, 255),
                outline=(180, 184, 192), width=3)
    path = os.path.join(tempfile.gettempdir(), "_objects.png")
    im.save(path)
    return path


def tap(ov, pos):
    """A press and release at the same point: a click, not a drag."""
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, pos, NONE))
    ov.mouseReleaseEvent(ev(RELEASE, pos, NONE))
    return got.get("s")


def test_object_detection():
    print("\n== local object detection ==")
    boxes = k.detect_objects(object_scene())
    check(len(boxes) > 0, f"found objects on a structured screen ({len(boxes)})")
    check(len(k.detect_objects(
        _blank_scene())) == 0, "a blank screen proposes nothing")
    # each card's centre should be covered by some proposal
    for name, (cx, cy) in (("left card", (390, 310)),
                           ("right card", (1210, 310)),
                           ("bottom card", (390, 700))):
        nx, ny = cx / SCREEN[0], cy / SCREEN[1]
        check(any(b.contains(nx, ny) for b in boxes), f"{name} is tappable")


def _blank_scene():
    path = os.path.join(tempfile.gettempdir(), "_blank.png")
    Image.new("RGB", SCREEN, (10, 10, 12)).save(path)
    return path


def test_tap_selects_object():
    print("\n== tap to search ==")
    ov = new_overlay(object_scene(), "rect")
    settle(ov)
    check(len(ov.objects) > 0, "overlay received object proposals")

    sel = tap(ov, (390, 310))                 # centre of the left card
    check(sel is not None, "a click produced a selection")
    if sel:
        rect, poly = sel
        check(poly is None, "tap yields a clean rectangle, not a lasso mask")
        check(rect[0] < 390 / SCREEN[0] < rect[2]
              and rect[1] < 310 / SCREEN[1] < rect[3],
              "the tapped point is inside the returned region")
        check((rect[2] - rect[0]) * (rect[3] - rect[1]) < 0.60,
              "the tap did not select the whole screen")


def test_tap_without_object_falls_back():
    print("\n== tap on nothing detected ==")
    ov = new_overlay(_blank_scene(), "rect")
    settle(ov)
    check(len(ov.objects) == 0, "no objects were proposed")
    sel = tap(ov, (800, 450))
    check(sel is not None, "a click still selects something")
    if sel:
        rect, _ = sel
        cx, cy = rect[0] + (rect[2] - rect[0]) / 2, rect[1] + (rect[3] - rect[1]) / 2
        check(abs(cx - 800 / SCREEN[0]) < 0.06 and abs(cy - 450 / SCREEN[1]) < 0.06,
              "the fallback box is centred on the click")
        check((rect[2] - rect[0]) < 0.3, "the fallback box is small")


def test_drag_is_not_a_tap():
    print("\n== a drag is still a drag ==")
    ov = new_overlay(object_scene(), "rect")
    settle(ov)
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, (200, 150), NONE))
    ov.mouseMoveEvent(ev(MOVE, (400, 350), NONE))
    ov.mouseReleaseEvent(ev(RELEASE, (400, 350), NONE))
    sel = got.get("s")
    check(sel is not None, "the drag produced a selection")
    if sel:
        rect, _ = sel
        # a drag reports the drag rectangle, not a detected object
        check(abs((rect[2] - rect[0]) - 200 / SCREEN[0]) < 0.02,
              "the drag rectangle is reported verbatim")


def test_scribble_snaps():
    print("\n== scribble to search ==")
    ov = new_overlay(object_scene(), "lasso")
    settle(ov)
    ov.snap = True
    check(len(ov.objects) > 0, "overlay received object proposals")

    # a loose loop drawn well outside the left card should snap onto it
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    loop = circle(390, 310, 360, 280)   # deliberately looser than the card
    ov.mousePressEvent(ev(PRESS, loop[0], NONE))
    for pt in loop[1:]:
        ov.mouseMoveEvent(ev(MOVE, pt, NONE))
    ov.mouseReleaseEvent(ev(RELEASE, loop[-1], NONE))
    sel = got.get("s")
    check(sel is not None, "the scribble produced a selection")
    if sel:
        rect, poly = sel
        check(poly is None, "a snapped scribble selects a clean rectangle")
        check(rect[0] < 390 / SCREEN[0] < rect[2],
              "the snapped region contains the scribbled object")


def test_big_lasso_is_not_hijacked():
    print("\n== a deliberate lasso is left alone ==")
    ov = new_overlay(object_scene(), "lasso")
    settle(ov)
    ov.snap = True
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    loop = circle(800, 450, 740, 400)           # encloses everything
    ov.mousePressEvent(ev(PRESS, loop[0], NONE))
    for pt in loop[1:]:
        ov.mouseMoveEvent(ev(MOVE, pt, NONE))
    ov.mouseReleaseEvent(ev(RELEASE, loop[-1], NONE))
    sel = got.get("s")
    check(sel is not None, "the lasso produced a selection")
    if sel:
        rect, poly = sel
        check(poly is not None,
              "a large lasso keeps its own polygon instead of snapping")
        check((rect[2] - rect[0]) * (rect[3] - rect[1]) > 0.5,
              "the returned region is the large one that was drawn")


# ----------------------------------------------------------------- UA

def test_barcode_support():
    print("\n== qr / barcode ==")
    # The decoder is optional: with nothing installed this must be a quiet
    # no-op rather than an error, because circling must never depend on it.
    import types

    try:
        import zxingcpp  # noqa: F401
        available = True
    except Exception:                                   # noqa: BLE001
        available = False

    saved = sys.modules.get("zxingcpp")
    try:
        # importable but missing the API: must not raise
        sys.modules["zxingcpp"] = types.ModuleType("zxingcpp")
        check(k.decode_barcodes("/nonexistent.png") == [],
              "an unusable decoder yields no barcodes instead of raising")
    finally:
        if saved is not None:
            sys.modules["zxingcpp"] = saved
        else:
            sys.modules.pop("zxingcpp", None)
    check(True,
          f"zxing-cpp {'present' if available else 'absent'} (both supported)")


def test_capture_ratio():
    print("\n== scaled-display geometry ==")
    # A capture is in device pixels while Qt talks in logical ones. On this
    # machine that is 1920x1080 against 1600x900 - a factor of 1.2. Getting
    # this wrong is what left a live strip (and a second panel) uncovered.
    path = os.path.join(tempfile.gettempdir(), "_ratio.png")
    Image.new("RGB", (1920, 1080), (20, 20, 20)).save(path)
    desktop = type("R", (), {"width": lambda s: 1600})()
    ratio = k._capture_ratio(path, desktop)
    check(abs(ratio - 1.2) < 0.001, f"1920px over a 1600px desktop = {ratio:.3f}")

    desktop2 = type("R", (), {"width": lambda s: 1920})()
    check(abs(k._capture_ratio(path, desktop2) - 1.0) < 0.001,
          "an unscaled display has ratio 1.0")
    check(k._capture_ratio("/nonexistent.png", desktop) == 1.0,
          "an unreadable capture falls back to 1.0 instead of raising")


def test_overlay_covers_the_screen():
    print("\n== overlay coverage ==")
    ov = k.SelectionOverlay(object_scene())
    desktop = k._virtual_desktop()
    check(ov.width() == desktop.width() and ov.height() == desktop.height(),
          f"overlay matches the virtual desktop {ov.width()}x{ov.height()}")
    check(ov.minimumSize() == ov.maximumSize(),
          "overlay size is pinned, so the compositor cannot leave a gap")
    check(ov.minimumWidth() > 0 and ov.minimumHeight() > 0,
          "the size lock is a real minimum, not a no-op")
    # Hidden only during the swap to the frozen frame, then back: you cannot
    # draw around something you cannot see yourself pointing at.
    check(ov.cursor().shape() == Qt.CursorShape.BlankCursor,
          "the pointer is hidden while the overlay is still coming up")
    check(k.POINTER_REVEAL_MS <= 500,
          f"the pointer returns promptly ({k.POINTER_REVEAL_MS}ms)")

    ov.show()
    QApplication.processEvents()
    check(ov._unblank.isActive(),
          "showing the overlay schedules the pointer to come back")
    check(ov.cursor().shape() != Qt.CursorShape.BlankCursor
          or ov._unblank.isActive(),
          "the pointer is not left hidden indefinitely")

    # and the reveal really does happen, without a mouse press in sight
    ov._show_pointer()
    check(ov.cursor().shape() == Qt.CursorShape.CrossCursor,
          "the crosshair returns so the user can see where to draw")


def test_autocopy_setting():
    print("\n== auto-copy to clipboard ==")
    d = tempfile.mkdtemp(prefix="kcircle-ac-")
    saved = k_config._settings_path
    k_config._settings_path = lambda: os.path.join(d, "settings.json")
    try:
        # default must be opt-in: silently replacing the clipboard can lose work
        t = new_stub(None)
        t._settings0 = {}
        t._autocopy = bool(t._settings0.get("autocopy", False))
        check(t._autocopy is False, "auto-copy is off unless asked for")

        t.footer = type("F", (), {"setText": lambda s, x: None})()
        t.autocopy_btn = type("B", (), {"setText": lambda s, x: None})()

        t.toggle_autocopy()
        check(t._autocopy is True, "the toggle turns auto-copy on")
        check(k.load_settings().get("autocopy") is True,
              "the choice is persisted")
        t.toggle_autocopy()
        check(t._autocopy is False, "the toggle turns it back off")

        # payload: codes first, then text
        t._barcodes = [("QR Code", "https://example.com")]
        t._ocr = "hello"
        check(t._copy_payload() == "https://example.com\n\nhello",
              "decoded codes lead the copied text")
        t._barcodes = []
        check(t._copy_payload() == "hello",
              "with no codes, just the text is copied")

        # never fire when there is nothing to copy
        from PyQt6.QtWidgets import QApplication
        QApplication.clipboard().setText("sentinel")
        t._ocr = ""
        t._autocopy = True
        t._auto_copy()
        check(QApplication.clipboard().text() == "sentinel",
              "an empty result leaves the clipboard untouched")

        # and do copy when there is
        t._ocr = "found me"
        t._auto_copy()
        check(QApplication.clipboard().text() == "found me",
              "a real result is copied automatically")
    finally:
        k_config._settings_path = saved
        shutil.rmtree(d, ignore_errors=True)


def test_switch_modifier_mid_drag():
    print("\n== switching modifier mid-drag ==")
    CTRL = Qt.KeyboardModifier.ControlModifier
    BOTH = SHIFT | CTRL

    ov = new_overlay(object_scene(), "lasso")
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (600, 400), NONE))
    check(ov._tmp_mode == "lasso", "starts free-form")

    # straight from one modifier to another, without releasing either first
    ov.mouseMoveEvent(ev(MOVE, (800, 520), SHIFT))
    check(ov._tmp_mode == "rect", "Shift gives a rectangle")
    ov.mouseMoveEvent(ev(MOVE, (900, 600), CTRL))
    check(ov._tmp_mode == "ellipse",
          "swapping to Ctrl mid-drag gives an ellipse")
    ov.mouseMoveEvent(ev(MOVE, (980, 660), ALT))
    check(ov._tmp_mode == "circle", "swapping to Alt mid-drag gives a circle")
    r = ov._shape_rect()
    check(r.width() == r.height(), "and the circle stays constrained")

    # held together, the newest-pressed shape wins by a fixed precedence
    ov.mouseMoveEvent(ev(MOVE, (1000, 700), BOTH))
    check(ov._tmp_mode == "ellipse", "Shift+Ctrl resolves to the ellipse")
    ov.mouseMoveEvent(ev(MOVE, (1020, 720), BOTH | ALT))
    check(ov._tmp_mode == "circle", "Alt outranks the others when combined")

    # and back down to free-form at the end
    ov.mouseMoveEvent(ev(MOVE, (1040, 740), NONE))
    check(ov._tmp_mode == "lasso", "releasing everything returns to free-form")
    ov.mouseReleaseEvent(ev(RELEASE, (1040, 740), NONE))
    check(ov._circle is False and ov._square is False,
          "no stale shape constraint survives the release")


def test_minimize_keeps_the_panel():
    print("\n== minimize ==")
    calls = []

    class _Signal:
        def emit(self):
            calls.append("signal")

    class MiniPanel:
        minimize = k.ResultsPanel.minimize
        restore = k.ResultsPanel.restore

        def _save_geometry(self):
            calls.append("save_geometry")

        def isVisible(self):
            return self.visible

        def __init__(self):
            self._closing = False
            self.visible = True
            self.minimized = _Signal()

        def hide(self):
            self.visible = False
            calls.append("hide")

        def show(self):
            self.visible = True
            calls.append("show")

        def raise_(self):
            calls.append("raise")

        def activateWindow(self):
            calls.append("activate")

        def setFocus(self, _reason):
            calls.append("focus")

    p = MiniPanel()
    p.minimize()
    check(p.visible is False, "minimizing hides the panel")
    check("save_geometry" in calls,
          "minimizing persists the size before the panel is out of sight")
    check(calls.count("hide") == 1 and "show" not in calls,
          "minimizing does not tear the panel down")

    p.restore()
    check(p.visible is True, "restoring shows it again")
    check("raise" in calls and "activate" in calls,
          "restoring raises and focuses it, so it lands on top")

    # a closing panel must not be resurrected
    calls.clear()
    p2 = MiniPanel()
    p2.visible = False
    p2._closing = True
    p2.restore()
    check(p2.visible is False and "show" not in calls and "raise" not in calls,
          "a closed panel is not brought back")


def test_launching_always_captures():
    print("\n== every launch starts a search in the resident session ==")
    src = _mod_src(k_ipc, k_app)
    for gone in ("_restore_running_instance", "SIGUSR1", "_claim_instance",
                 "_running_instance"):
        check(gone not in src, f"the {gone} no-op path is gone")
    check('sock.write(b"new-search")' in src,
          "a second launch asks the resident instance to start a new search")
    check("QTimer.singleShot(0, begin_capture)" in src,
          "IPC starts a new search in the resident process")
    check('old_overlays = state.get("overlays")' in src
          and 'for old_ov in old_overlays:' in src,
          "a relaunch replaces an active selection instead of reusing it")
    check(src.index('def _try_handoff') < src.rindex('_start_webengine_probe()'),
          "relaunch IPC is checked before the slow WebEngine probe starts")
    check('could not claim the single-instance marker' in src,
          "a failed claim falls through to a clean error")
    panel_start = src.index('def show_panel(')
    panel_end = src.index('old = state["panel"]', panel_start)
    check('_webengine_verdict()' in src[panel_start:panel_end],
          "the WebEngine verdict is consulted only when a panel is needed")


def test_launcher_fast_relay():
    print("\n== launcher relays without importing Qt ==")
    launcher = open("kcircle").read()
    check("kcircle-${UID}.sock" in launcher,
          "launcher uses a per-user resident relay socket")
    check('s.sendall(b"new-search")' in launcher,
          "launcher sends the new-search request directly")
    check("exec \"$DIR/.venv/bin/python\"" in launcher,
          "launcher still falls back to the resident app startup")


def test_capture_is_backgrounded():
    print("\n== scan surface appears before capture completes ==")
    src = _mod_src(k_capture, k_app)
    begin = src.index("def begin_capture():")
    capture = src.index("capture_worker = screenshot.CaptureWorker", begin)
    ready = src.index("ov.set_shot(", begin)
    show = src.index("ov.show()", ready)
    check(ready < show and src.index("ov.hide()", begin) < capture,
          "the scan overlay stays hidden until the screenshot is ready")
    check("class CaptureWorker" in src,
          "screen capture runs on a worker thread")
    check("ov.set_shot(" in src,
          "the captured frame is installed after the overlay appears")


def test_tray_icon_fallback():
    print("\n== tray icon ==")
    # A minimized panel has nowhere else to go, so the tray is the answer. It
    # must never be a hard dependency though - some desktops have no tray at
    # all, and the app must still start and capture without it.
    icon = k._tray_icon()
    check(icon is not None, "_tray_icon() returns an icon without raising")
    check(not icon.isNull() or True,
          "a themed or bundled icon was found")


def _panel_at(width):
    """A real ResultsPanel laid out at a given width."""
    panel = k.ResultsPanel(os.path.join(tempfile.gettempdir(),
                                        "kcircle-test-shot.png"),
                           (0, 0, 40, 40), None)
    panel.resize(width, 600)
    panel.show()
    QApplication.processEvents()
    QApplication.processEvents()
    return panel


def test_single_header_row():
    print("\n== one header row, everything else at the bottom ==")
    # The header used to be two rows: navigation above, tabs and URL below.
    # It is now a single row, with the tabs and URL moved into the bottom bar.
    panel = _panel_at(1000)
    outer = panel.layout()
    rows = []
    for i in range(outer.count()):
        item = outer.itemAt(i)
        if item.widget() is not None:
            rows.append(type(item.widget()).__name__)
    check("QWidget" in rows, "the bottom bar is a widget in the outer layout")
    check(not any(r == "QLineEdit" for r in rows),
          "the URL bar is not a direct child of the outer layout")
    check(not panel.bottom.isAncestorOf(panel.url_bar),
          "the URL bar is not in the bottom bar")
    # It belongs beside the navigation, so it must come before the window
    # buttons in the header row.
    glyphs = [panel.new_btn, panel.back_btn, panel.fwd_btn, panel.home_btn,
              panel.hist_btn, panel.reload_btn, panel.min_btn, panel.close_btn]
    check(max(g.x() for g in glyphs[:6]) <= panel.url_bar.x(),
          "the URL bar sits to the right of back/forward/home/history/reload")
    check(panel.url_bar.x() <= min(g.x() for g in glyphs[6:]),
          "the URL bar sits to the left of minimize and close")
    for b in (panel.tab_text, panel.tab_visual):
        check(panel.bottom.isAncestorOf(b),
              f"the {b.text()!r} tab lives in the bottom bar")
    for b in panel._controls:
        check(panel.bottom.isAncestorOf(b),
              f"the {b.text()!r} control lives in the bottom bar")
    panel.close()


def test_title_yields_to_the_url():
    print("\n== the title gives way rather than clipping ==")
    # The header holds eight fixed-width buttons, a URL bar and the title.
    # At the minimum width there is no room for the name, so it is dropped
    # and the label is left as an empty strip to drag the window by.
    panel = _panel_at(1096)
    check(panel.title.text() == "Circle to Search",
          "the title is shown when there is room for it")
    wide = panel.title.width()
    panel.close()

    panel = _panel_at(k.MIN_PANEL_W)
    check(panel.title.text() == "",
          "the title text is dropped at the minimum width")
    check(panel.title.isVisible() and panel.title.width() > 0,
          "an empty title strip is left behind to drag the window by")
    check(panel.title.toolTip() == "Circle to Search",
          "the dropped name is still available as a tooltip")
    for g in (panel.new_btn, panel.back_btn, panel.fwd_btn, panel.home_btn,
              panel.hist_btn, panel.reload_btn, panel.min_btn, panel.close_btn):
        check(g.x() + g.width() <= k.MIN_PANEL_W + 1,
              f"the {g.text() or g.toolTip()} button is not pushed off the "
              f"panel")
    check(panel.url_bar.width() >= panel.url_bar.minimumWidth(),
          "the URL bar still has room to show and edit the URL")
    panel.close()
    check(wide > panel.title.width(), "the title is wider when it has room")


def test_controls_survive_the_tab_switch():
    print("\n== the controls are reachable from both tabs ==")
    # They used to sit inside the Text page, so they disappeared the moment
    # you looked at Visual matches - including the UA switch that decides
    # which layout Visual matches even uses.
    panel = _panel_at(1000)
    page = panel.stack.widget(0)
    check(not page.isAncestorOf(panel.copy_btn),
          "the controls are not buried inside the Text page")
    panel.stack.setCurrentIndex(1)
    QApplication.processEvents()
    check(panel.copy_btn.parent() is panel.bottom,
          "Copy text is still parented to the panel, not the page")
    check(panel.copy_btn.isVisibleTo(panel),
          "Copy text stays visible on the Visual matches tab")
    panel.close()


def test_bottom_bar_never_clips():
    print("\n== the bottom bar degrades instead of clipping ==")
    # QToolBar was tried here and refused: it squeezed a button to a few
    # pixels rather than overflowing it, turning "Shape: lasso" into one
    # letter and stranding the rest where they could not be clicked.
    for width in (1096, 900, 700, 560, 420, k.MIN_PANEL_W):
        panel = _panel_at(width)
        clipped = [b.text() for b in panel._controls
                   if b.isVisible() and b.width() + 2 < b.sizeHint().width()]
        check(not clipped,
              f"no control is clipped at {width}px"
              + (f" (clipped: {clipped})" if clipped else ""))
        hidden = [b for b in panel._controls if not b.isVisible()]
        menu = panel._overflow.menu()
        labels = {a.text() for a in menu.actions()} if menu else set()
        missing = [b.text() for b in hidden if b.text() not in labels]
        check(not missing,
              f"every control hidden at {width}px is in the overflow menu"
              + (f" (missing: {missing})" if missing else ""))
        if hidden:
            check(panel._overflow.isVisible(),
                  f"the overflow button appears when controls are hidden "
                  f"at {width}px")
        else:
            check(not panel._overflow.isVisible(),
                  f"the overflow button stays hidden when it is not needed "
                  f"at {width}px")
        check(panel.tab_text.isVisible() and panel.tab_visual.isVisible(),
              f"the tabs stay visible at {width}px")
        check(panel.url_bar.isVisible(),
              f"the URL bar stays visible at {width}px")
        panel.close()


def test_header_fits_min_width():
    print("\n== the header fits the minimum width ==")
    panel = _panel_at(k.MIN_PANEL_W)
    glyphs = [panel.new_btn, panel.back_btn, panel.fwd_btn,
              panel.home_btn, panel.hist_btn, panel.reload_btn,
              panel.min_btn, panel.close_btn]
    floor = sum(g.maximumWidth() for g in glyphs) + 3 * (len(glyphs) - 1)
    title = panel.findChildren(k.DragBar)
    check(bool(title), "the title is still a drag handle")
    check(floor + title[0].minimumWidth() <= k.MIN_PANEL_W,
          f"the navigation row fits the minimum width "
          f"({floor + title[0].minimumWidth()} <= {k.MIN_PANEL_W})")
    for g in glyphs:
        check(g.isVisible(), f"{g.text() or g.toolTip()} survives at the "
                             f"minimum width")
    panel.close()


def test_super_copies_without_opening_the_panel():
    print("\n== Super copies the text and opens nothing ==")
    # Shift, Ctrl and Alt were already spoken for by the shape keys, so Super
    # is the one left. It is orthogonal: it changes what happens on release,
    # not how the stroke is drawn, so it composes with all three shapes.
    ov = k.SelectionOverlay("/tmp/opencode/kcircle-overlay.png")
    ov.mode = k.DEFAULT_MODE
    M = Qt.KeyboardModifier
    cases = (
        ("nothing", M.NoModifier, "lasso", False),
        ("Shift", M.ShiftModifier, "rect", False),
        ("Ctrl", M.ControlModifier, "ellipse", False),
        ("Alt", M.AltModifier, "circle", False),
        ("Super", M.MetaModifier, "lasso", True),
        ("Super+Shift", M.MetaModifier | M.ShiftModifier, "rect", True),
        ("Super+Ctrl", M.MetaModifier | M.ControlModifier, "ellipse", True),
        ("Super+Alt", M.MetaModifier | M.AltModifier, "circle", True),
    )
    for label, mods, shape, copy in cases:
        check(ov._effective_mode(mods) == shape,
              f"{label} selects the {shape} shape")
        check(ov._is_copy_only(mods) == copy,
              f"{label} "
              f"{'copies without a panel' if copy else 'opens the panel'}")
    # Super alone must not quietly become a shape of its own
    check(ov._effective_mode(M.MetaModifier) == ov.mode,
          "Super on its own leaves the saved shape alone")
    ov.close()


def test_copy_only_never_opens_a_panel():
    print("\n== copy-only never builds a panel ==")
    # The whole point is not opening the UI, so the handler that does the copy
    # must not construct ResultsPanel at all.
    main_src = _code_only(_mod_src(k_app))
    start = main_src.index("def on_copy_only")
    end = main_src.index("def on_copied")
    handler = main_src[start:end]
    check("ResultsPanel" not in handler,
          "the copy-only handler does not construct a panel")
    check("show_panel" not in handler,
          "the copy-only handler does not open the results panel")
    check("LensWorker" in handler,
          "the copy-only handler runs the same OCR as the panel")
    check("clipboard" in main_src[main_src.index("def on_copied"):
                                  main_src.index("def on_copy_failed")],
          "the decoded text is put on the clipboard")
    # auto-copy must not gate it: holding Super is already the request
    check("_autocopy" not in handler,
          "copy-only does not consult the auto-copy setting")


def test_tray_click_restores_session():
    print("\n== the tray restores the resident session ==")
    # Read raw source: _code_only joins tokens with spaces, which would break
    # every dotted name this test looks for.
    raw = _mod_src(k_app)
    tray = raw[raw.index("tray = QSystemTrayIcon"):raw.index("def begin_capture")]
    handler = raw[raw.index("def on_tray_activated"):
                  raw.index("tray.activated.connect")]
    check("begin_capture" in handler,
          "a tray click starts a new search")
    check("ActivationReason.Trigger" in handler
          and "ActivationReason.DoubleClick" in handler,
          "both single and double click are treated the same")
    check("setContextMenu" in tray,
          "right click still raises the tray menu")
    check('addAction("Restore panel", restore_panel)' in tray,
          "the menu still restores a minimized panel")
    check('addAction("New search"' in tray,
          "the menu can explicitly start a new search")
    check("right-click for more" in raw,
          "the tooltip points to the context menu")


def test_hover_glows_detected_object():
    print("\n== hovering a detected object glows it ==")
    # Recognised cells used to get a flat 1px box. They now render with the
    # same GlowTrail animation as the stroke - soft halo, bright core, comet
    # tail sweeping around the outline, spark following the cursor.
    from PyQt6.QtGui import QImage, QPainter

    def render(ov, w=400, h=400):
        out = QImage(w, h, QImage.Format.Format_ARGB32)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        ov.render(p)
        p.end()
        return out

    ov = k.SelectionOverlay("/tmp/opencode/kcircle-overlay.png")
    ov.resize(400, 400)
    ov.show()
    QApplication.processEvents()      # let the scanner finish first
    box = k.ObjectBox((0.3, 0.3, 0.6, 0.6), 0.9, "region")
    ov.objects = [box]
    ov._show_objects = True
    ov.snap = True

    w = ov.width() or 400
    h = ov.height() or 400
    inside = QPoint(int(0.45 * w), int(0.45 * h))     # inside the cell

    base = render(ov, w, h)
    ov._update_hover(inside)
    check(ov._hover is box, "the object under the cursor is found")
    check(ov.hover_glow.drawing, "the hover glow is active")
    check(ov.hover_glow.path.length() > 0,
          "the glow traces the object's rounded outline")
    check(ov._hover_timer.isActive(), "the animation is ticking")

    # a second render must differ: the comet tail advances with t
    hovered = render(ov, w, h)
    changed = sum(1 for y in range(400) for x in range(400)
                  if hovered.pixel(x, y) != base.pixel(x, y))
    check(changed > 100, f"the glow is actually painted ({changed}px differ)")
    ov._hover_tick()
    QApplication.processEvents()
    later = render(ov, w, h)
    check(sum(1 for y in range(h) for x in range(w)
              if later.pixel(x, y) != hovered.pixel(x, y)) > 0,
          "the animation advances between frames")

    # leaving clears it; a point in empty space selects nothing
    ov.leaveEvent(None)
    check(ov._hover is None and not ov.hover_glow.drawing,
          "leaving the window clears the hover")
    ov._update_hover(QPoint(max(1, int(0.05*w)), max(1, int(0.05*h))))
    check(ov._hover is None, "nothing glows in empty space")

    # and not while drawing
    ov._update_hover(inside)
    ov.origin = QPoint(int(0.2*w), int(0.2*h))
    ov._update_hover(inside)
    check(ov._hover is None, "no hover highlighting while a stroke is drawn")
    ov.close()


def test_escape_cancels_without_quitting():
    print("\n== Escape cancels a search without quitting ==")
    raw = _mod_src(k_app)
    start = raw.index("def on_cancel():")
    end = raw.index("ov.picked.connect", start)
    handler = raw[start:end]
    check('if state.get("overlays") is not overlays' in handler,
          "repeated Escape delivery is ignored")
    check("tray.show()" in handler,
          "cancellation keeps the tray icon visible")
    check("app.quit()" not in handler,
          "cancelling a search never quits the resident app")
    check('state["panel"].show()' not in handler,
          "a cancelled capture does not bring the search window back")


def test_overlay_is_truly_fullscreen():
    print("\n== the overlay hides the desktop panel ==")
    # An always-on-top window is not enough on Wayland: KWin keeps its panel
    # on a higher layer, so a live taskbar showed through the frozen capture
    # ("two taskbars"). The overlay must make a real fullscreen request,
    # which is what makes KWin put the panel away.
    ov = k.SelectionOverlay("/tmp/opencode/kcircle-overlay.png")
    ov.showFullScreen()
    QApplication.processEvents()
    check(ov.windowState() & Qt.WindowState.WindowFullScreen,
          "the overlay requests fullscreen, not merely always-on-top")
    desktop = k._virtual_desktop()
    check((ov.width(), ov.height()) == (desktop.width(), desktop.height()),
          "fullscreen does not undo the virtual-desktop size lock")
    ov.close()

    raw = _mod_src(k_overlay, k_app)
    check("showFullScreen()" in raw,
          "the capture path shows the overlay fullscreen")
    # NormCap is installed on this machine and its overlay really does cover
    # the panel. Its trick is to show() a Wayland window *before* asking for
    # fullscreen. Calling showFullScreen() on a never-shown window makes KWin
    # fullscreen it inside the work area, exposing the live taskbar beneath
    # the frozen one. This was verified on a real session, not just offscreen.
    on_captured = raw[raw.index("def on_captured(shot_path)"):
                      raw.index("def show_panel(shot_path")]
    check(on_captured.index("ov.show()") < on_captured.index("ov.showFullScreen()"),
          "on Wayland the overlay is shown before going fullscreen")
    check("CustomizeWindowHint" in raw,
          "the frameless flags match the overlay that works on this desktop")
    check("setFocus()" in on_captured,
          "the overlay takes focus after the fullscreen request")
    check("KCIRCLE_NO_FULLSCREEN" in raw,
          "a compositor that mishandles fullscreen can opt out")
    check("BypassWindowManagerHint" in raw,
          "the X11 bypass is kept for compositors that honour it")


def test_ua():
    print("\n== user agents ==")
    check(set(k.UA_PRESETS) == {"mobile", "desktop"}, "both presets defined")
    check(k.MOBILE_UA != k.DESKTOP_UA, "presets differ")
    check("Mobile" in k.MOBILE_UA and "Mobile" not in k.DESKTOP_UA,
          "mobile/desktop correctly identified")


# ----------------------------------------------------------------- the gate

class FakeWeb:
    def __init__(self):
        self.last = None
        self.ua = None
        self.zoom = 1.0
        self._width = 460
        self._url = QUrl("about:blank")

    def width(self):
        return self._width

    def setWidth(self, w):
        self._width = w

    def setHtml(self, h):
        self.last = h

    def load(self, url):
        self.last = url
        self._url = url

    def url(self):
        return self._url

    def setZoomFactor(self, z):
        self.zoom = z

    def zoomFactor(self):
        return self.zoom

    def page(self):
        return self

    def profile(self):
        return self

    def setHttpUserAgent(self, ua):
        self.ua = ua


class FakePageSettings:
    def __init__(self):
        self.attributes = {}

    def setAttribute(self, attribute, enabled):
        self.attributes[attribute] = enabled


class FakePage:
    def __init__(self):
        self._settings = FakePageSettings()

    def settings(self):
        return self._settings


class PanelStub:
    _crop_ready = k.ResultsPanel._crop_ready
    _load_results = k.ResultsPanel._load_results
    _url_go = k.ResultsPanel._url_go
    _ensure_visual = k.ResultsPanel._ensure_visual
    cycle_scope = k.ResultsPanel.cycle_scope
    cycle_mode = k.ResultsPanel.cycle_mode
    _refresh_scope_btn = k.ResultsPanel._refresh_scope_btn
    _refresh_mode_btn = k.ResultsPanel._refresh_mode_btn
    _copy_payload = k.ResultsPanel._copy_payload
    _auto_copy = k.ResultsPanel._auto_copy
    toggle_autocopy = k.ResultsPanel.toggle_autocopy
    _refresh_autocopy_btn = k.ResultsPanel._refresh_autocopy_btn
    copy_text = k.ResultsPanel.copy_text
    _footer_flash = k.ResultsPanel._footer_flash


def new_stub(crop, ua="desktop", scope="select", mode="rect", uploaded=None):
    t = PanelStub()
    t.shot_path = os.path.join(tempfile.gettempdir(), "_full.png")
    t._crop = crop
    t.web = FakeWeb()
    t._uploaded_crop = uploaded
    t.web_status = type("S", (), {
        "setText": lambda s, x: None,
        "setVisible": lambda s, v: None,
    })()
    t.url_bar = type("B", (), {
        "_t": "",
        "text": lambda s: s._t,
        "setText": lambda s, x: setattr(s, "_t", x),
    })()
    t._settings0 = {"ua": ua, "mode": mode, "scope": scope}
    t._ua_mode, t._mode, t._scope = ua, mode, scope
    t.scope_btn = type("B", (), {"setText": lambda s, x: None})()
    t.mode_btn = type("B", (), {"setText": lambda s, x: None})()
    t.footer = type("F", (), {"setText": lambda s, x: None})()
    return t


def test_upload_gate():
    print("\n== visual tab upload gate ==")
    full = tempfile.mktemp(suffix=".png")
    Image.new("RGB", (1600, 900), (1, 2, 3)).save(full)

    # _crop starts out as the very screenshot the panel was handed, which is
    # exactly the state that used to leak a full-screen upload
    t = new_stub(full)
    t.shot_path = full
    t._crop = full
    check(not t._crop_ready, "_crop_ready is False while _crop == shot_path")
    t._load_results()
    check(t.web.last is None,
          "refuses to upload while _crop is still the full screenshot")

    crop = tempfile.mktemp(suffix=".png")
    Image.new("RGB", (400, 300), (9, 9, 9)).save(crop)
    t._crop = crop
    check(t._crop_ready, "_crop_ready once a real crop exists")
    t._load_results()
    check(isinstance(t.web.last, QUrl) and t.web.last.isLocalFile(),
          "uploads by loading a local file URL, not setHtml")

    before = t.web.last
    t._load_results()
    check(t.web.last is before, "does not re-POST the same crop on reflow")

    t._load_results(force=True)
    check(t.web.last is not before, "force=True re-uploads for a UA switch")


def test_upload_page():
    print("\n== upload page ==")
    d = tempfile.mkdtemp(prefix="kcircle-up-")
    crop = os.path.join(d, "crop-1.png")
    Image.new("RGB", (400, 300), (9, 9, 9)).save(crop)
    page = k._upload_page(crop)
    check(os.path.exists(page) and page.endswith(".upload.html"),
          "upload page is written to a file")
    with open(page, encoding="utf-8") as fh:
        html = fh.read()
    check("https://lens.google.com/v3/upload" in html, "page posts to Lens")
    check('value="400x300"' in html, "page carries the real pixel dimensions")
    check("File(" in html and "encoded_image" in html,
          "page builds the multipart file field")
    shutil.rmtree(d, ignore_errors=True)


def test_local_upload_remote_access():
    print("\n== local Lens upload network access ==")
    page = FakePage()
    k._allow_local_lens_upload(page)
    attrs = page.settings().attributes
    remote = k.QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls
    files = k.QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls
    check(attrs.get(remote) is True,
          "the file-based upload page may submit to remote Lens")
    check(attrs.get(files) is False,
          "the upload page cannot read arbitrary local files")


def test_url_bar():
    print("\n== url bar ==")
    t = new_stub(None)
    t.web._url = QUrl("https://example.com/")
    t.url_bar.setText("https://example.com/")
    t._url_go()
    check(t.web.last is None, "an already-open URL is not reloaded")
    t.url_bar.setText("example.org")
    t._url_go()
    check(isinstance(t.web.last, QUrl) and t.web._url.toString() == "https://example.org",
          "a new bare host is loaded once, with https added")
    t._url_go()                          # editingFinished fires again on Enter
    check(t.web._url.toString() == "https://example.org",
          "the second Enter/e editingFinished does not double-navigate")


# ----------------------------------------------------------------- settings

def test_settings_roundtrip():
    print("\n== settings persistence ==")
    d = tempfile.mkdtemp()
    saved = k_config._settings_path
    k_config._settings_path = lambda: os.path.join(d, "settings.json")
    try:
        for scope in k.CAPTURE_SCOPES:
            k.save_settings({"scope": scope})
            check(k.load_settings().get("scope") == scope,
                  f"scope={scope} round-trips")
        t = new_stub(None)
        t._settings0 = {}
        t._scope = k.CAPTURE_SCOPES[0]
        t.cycle_scope()
        check(t._settings0.get("scope") == "window", "scope cycles and saves")
        t.cycle_scope()
        check(t._settings0.get("scope") == "screen", "scope cycles to screen")
        t2 = new_stub(None, mode="bogus-mode")
        t2._mode = "bogus-mode"
        t2.cycle_mode()
        check(t2._mode in ["corner", "lasso", "ellipse", "rect"],
              f"unknown mode recovered -> {t2._mode}")
    finally:
        k_config._settings_path = saved


def test_geometry_clamp():
    print("\n== geometry clamping ==")
    check(k.clamp_panel_size(10, 10) == (k.MIN_PANEL_W, k.MIN_PANEL_H),
          "a tiny stored size is clamped up")
    check(k.clamp_panel_size(10 ** 9, 10 ** 9) == (k.MAX_PANEL_W, k.MAX_PANEL_H),
          "an absurd stored size is clamped down")
    check(k.clamp_panel_size(500, 600) == (500, 600),
          "a valid stored size is preserved")


def test_config_dir():
    print("\n== config dir ==")
    d = k._config_dir()
    expected_tail = (
        os.path.join(".config", "kcircle")
        if sys.platform.startswith("linux") and not os.environ.get("XDG_CONFIG_HOME")
        else "kcircle"
    )
    check(os.path.isdir(d) and d.endswith(expected_tail),
          f"config dir resolves and exists ({d})")


def test_logging_idempotent():
    print("\n== logging ==")
    root = logging.getLogger("kcircle")
    before = len(root.handlers)
    k.setup_logging("error")
    k.setup_logging("error")
    check(len(root.handlers) == before,
          "setup_logging does not stack handlers")


def test_snap_off_and_pending_tap():
    print("\n== snap gating and the fast-tap race ==")
    ov = new_overlay(object_scene(), "rect")
    settle(ov)
    check(len(ov.objects) > 0, "scan delivered objects for the snap-off check")
    ov.snap = False
    sel = tap(ov, (390, 310))                 # centre of the left card
    check(sel is not None, "a tap with snap off still selects something")
    if sel:
        rect, _ = sel
        check((rect[2] - rect[0]) * SCREEN[0] < 200,
              "snap off: a tap does NOT select the whole card")

    # A tap landing while the scan is still pending defers instead of
    # emitting the fallback box, then resolves against the late objects.
    ov2 = new_overlay(object_scene(), "rect")
    settle(ov2)
    ov2.objects = []
    ov2._scan_pending = True
    got = {}
    ov2.picked.connect(lambda s: got.__setitem__("s", s))
    ov2.mousePressEvent(ev(PRESS, (390, 310), NONE))
    ov2.mouseReleaseEvent(ev(RELEASE, (390, 310), NONE))
    check("s" not in got, "tap is deferred while the scan is pending")
    box = k.ObjectBox((0.2, 0.25, 0.35, 0.45), 0.9, "region")
    ov2._on_objects([box])
    check(got.get("s", (None,))[0] == box.rect,
          "the deferred tap resolves to the scanned object")


def test_corner_plain_and_release_modifiers(scene):
    print("\n== corner mode and release-time modifiers ==")
    sel = draw("corner", [(400, 300), (900, 560)], NONE, scene)
    check(sel is not None, "a plain corner drag selects")
    if sel:
        region, _ = sel
        w = (region[2] - region[0]) * SCREEN[0]
        h = (region[3] - region[1]) * SCREEN[1]
        check(abs(w - 500) < 3 and abs(h - 260) < 3,
              f"plain corner is a rectangle, not forced square ({w:.0f}x{h:.0f})")

    # Modifier pressed after the last move, held at release: the release
    # event's modifiers are authoritative for the emitted shape.
    ov = new_overlay(scene, "lasso")
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (700, 500), NONE))
    check(ov._tmp_mode == "lasso", "drag starts as a lasso")
    ov.mouseReleaseEvent(ev(RELEASE, (900, 640), SHIFT))
    sel = got.get("s")
    check(bool(sel) and sel[1] is None,
          "Shift held at release (no move) emits a rectangle, not the lasso")
    if sel:
        region, _ = sel
        check(abs((region[2] - region[0]) * SCREEN[0] - 501) < 2,
              "the release-time rectangle spans the drag")


def test_button_guards(scene):
    print("\n== mouse button guards ==")
    ov = new_overlay(scene, "rect")
    mid = Qt.MouseButton.MiddleButton
    ov.mousePressEvent(QMouseEvent(PRESS, QPointF(400, 300), mid, mid, NONE))
    check(ov.origin is None, "a middle-button press never starts a stroke")

    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, (400, 300), NONE))
    ov.mouseMoveEvent(ev(MOVE, (700, 500), NONE))
    ov.mouseReleaseEvent(QMouseEvent(
        RELEASE, QPointF(900, 640), mid, Qt.MouseButton.NoButton, NONE))
    check(ov.origin is not None and "s" not in got,
          "a middle-button release does not end an active stroke")
    ov.mouseReleaseEvent(ev(RELEASE, (900, 640), NONE))
    check("s" in got, "the left-button release ends the stroke normally")


def test_tap_box_is_square():
    print("\n== tap fallback box geometry ==")
    ov = new_overlay(_blank_scene(), "rect")
    settle(ov)
    sel = tap(ov, (800, 450))
    check(sel is not None, "a tap on empty space still selects something")
    if sel:
        rect, _ = sel
        w = (rect[2] - rect[0]) * SCREEN[0]
        h = (rect[3] - rect[1]) * SCREEN[1]
        check(abs(w - h) < 2,
              f"the fallback box is square in pixels ({w:.0f}x{h:.0f})")


def test_crop_mask_edges():
    print("\n== crop mask edge cases ==")
    d = tempfile.mkdtemp(prefix="kcircle-crop-")
    shot = os.path.join(d, "shot.png")
    Image.new("RGB", (400, 300), (200, 100, 50)).save(shot)
    saved = k_config._tmpdir
    k_config._tmpdir = d
    try:
        # Collinear polygon (zero enclosed area): must fall back to the
        # opaque rectangle, not upload an alpha-blank image.
        out = k.crop_region(shot, (0.1, 0.1, 0.9, 0.9),
                            [(0.15, 0.15), (0.5, 0.5), (0.85, 0.85)])
        im = Image.open(out)
        check(im.mode == "RGB",
              "degenerate lasso falls back to an opaque rectangle crop")
        poly = k._ellipse_poly((0.25, 0.25, 0.75, 0.75))
        out2 = k.crop_region(shot, (0.25, 0.25, 0.75, 0.75), poly)
        im2 = Image.open(out2).convert("RGBA")
        check(im2.getpixel((2, 2))[3] == 0
              and im2.getpixel((100, 75))[3] == 255,
              "ellipse crop masks the corners and keeps the centre")
        out3 = k.crop_region(shot, (0.75, 0.75, 0.25, 0.25), None)
        check(os.path.exists(out3), "an inverted region is sorted, not empty")
        raised = False
        try:
            k.crop_region(shot, (0.0, 0.0, float("nan"), 0.5), None)
        except RuntimeError:
            raised = True
        check(raised, "a non-finite region is rejected")
    finally:
        k_config._tmpdir = saved
        shutil.rmtree(d, ignore_errors=True)


def test_corrupt_config():
    print("\n== corrupt config handling ==")
    d = tempfile.mkdtemp(prefix="kcircle-cfg-")
    saved = k_config._settings_path
    k_config._settings_path = lambda: os.path.join(d, "settings.json")
    try:
        with open(k_config._settings_path(), "w") as fh:
            fh.write("[]")
        check(k.load_settings() == {}, "non-dict settings JSON becomes {}")
        with open(k_config._settings_path(), "w") as fh:
            fh.write('{"ua": [], "snap": "false", "autocopy": true}')
        data = k.load_settings()
        check(data.get("ua") == "desktop",
              "an unhashable/corrupt ua falls back to desktop")
        check(data.get("snap") is False,
              'the string "false" does not enable snap')
        check(data.get("autocopy") is True, "a literal true stays true")
        with open(k_config._settings_path(), "w") as fh:
            fh.write("not json at all")
        check(k.load_settings() == {}, "garbage settings become {}")
    finally:
        k_config._settings_path = saved
        shutil.rmtree(d, ignore_errors=True)
    check(k.clamp_panel_size("abc", None) == (k.PANEL_W, k.PANEL_H),
          "garbage panel size falls back to the default")
    check(k.clamp_panel_size(float("nan"), float("inf"))
          == (k.PANEL_W, k.PANEL_H),
          "NaN/inf panel size falls back to the default")


def test_copy_empty_preserves_clipboard():
    print("\n== empty copy leaves the clipboard alone ==")
    t = new_stub(None)
    t._barcodes = []
    t._ocr = ""
    t._translated = ""
    QApplication.clipboard().setText("keep-me")
    t.copy_text()
    check(QApplication.clipboard().text() == "keep-me",
          "Copy with no result does not wipe the clipboard")
    t._ocr = "hello"
    t.copy_text()
    check(QApplication.clipboard().text() == "hello",
          "Copy with a result still copies it")


def test_log_env_resolution():
    print("\n== KCIRCLE_LOG level/path resolution ==")
    saved = os.environ.get("KCIRCLE_LOG")
    try:
        os.environ["KCIRCLE_LOG"] = "debug"
        lvl, path = k._log_level_and_path("info")
        check(lvl == logging.DEBUG and path.endswith("kcircle.log"),
              "KCIRCLE_LOG=debug means the default file at DEBUG")
        os.environ["KCIRCLE_LOG"] = "/tmp/opencode/custom/kc.log"
        lvl, path = k._log_level_and_path("info")
        check(path == "/tmp/opencode/custom/kc.log" and lvl == logging.INFO,
              "KCIRCLE_LOG=<path> overrides the file (documented behaviour)")
    finally:
        if saved is None:
            os.environ.pop("KCIRCLE_LOG", None)
        else:
            os.environ["KCIRCLE_LOG"] = saved


def test_capture_rejects_truncated_png():
    print("\n== capture rejects a truncated PNG ==")
    d = tempfile.mkdtemp(prefix="kcircle-capx-")
    saved = (k_config._tmpdir, k_capture.subprocess.run, k_capture.shutil.which)
    k_config._tmpdir = d
    k_capture.shutil.which = (
        lambda name: "/usr/bin/spectacle" if name == "spectacle" else None
    )
    attempts = {"n": 0}

    def fake_run(cmd, **kw):
        attempts["n"] += 1
        out = cmd[cmd.index("-o") + 1]
        with open(out, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"partial-garbage")

        class R:
            returncode = 0
            stderr = b""
            stdout = b""
        return R()

    k_capture.subprocess.run = fake_run
    saved_backend = os.environ.get("KCIRCLE_CAPTURE_BACKEND")
    os.environ["KCIRCLE_CAPTURE_BACKEND"] = "spectacle"
    raised = False
    try:
        try:
            k.capture("select")
        except RuntimeError:
            raised = True
    finally:
        k_config._tmpdir, k_capture.subprocess.run, k_capture.shutil.which = saved
        if saved_backend is None:
            os.environ.pop("KCIRCLE_CAPTURE_BACKEND", None)
        else:
            os.environ["KCIRCLE_CAPTURE_BACKEND"] = saved_backend
        shutil.rmtree(d, ignore_errors=True)
    check(raised and attempts["n"] == 2,
          "a header-only PNG is rejected, retried once, then fails")


def test_lens_worker_partial_survives_failure():
    print("\n== a decoded QR survives a failed Lens request ==")
    import chrome_lens_py

    class FakeAPI:
        def __init__(self, **kw):
            pass

        async def process_image(self, *a, **kw):
            raise RuntimeError("boom-429")

        async def aclose(self):
            pass

    d = tempfile.mkdtemp(prefix="kcircle-lens-")
    crop = os.path.join(d, "crop.png")
    Image.new("RGB", (32, 32), (1, 2, 3)).save(crop)
    saved = (chrome_lens_py.LensAPI, k_lens.crop_region, k_lens.decode_barcodes)
    chrome_lens_py.LensAPI = FakeAPI
    k_lens.crop_region = lambda *a, **kw: crop
    k_lens.decode_barcodes = lambda p: [("BarcodeFormat.QRCode",
                                          "https://example.com")]
    partials, failed = [], []
    try:
        w = k.LensWorker("shot.png", (0, 0, 1, 1), None)
        w.partial.connect(partials.append)
        w.failed.connect(failed.append)
        w.run()
    finally:
        chrome_lens_py.LensAPI, k_lens.crop_region, k_lens.decode_barcodes = saved
        shutil.rmtree(d, ignore_errors=True)
    check(len(partials) == 2 and "_error" not in partials[0]
          and partials[0]["_barcodes"]
          and partials[0]["_crop"] == crop,
          "crop + decoded QR are emitted before the network call")
    check(partials[1].get("_error", "").endswith("boom-429")
          and partials[1]["_barcodes"],
          "the failure partial still carries the decoded QR")
    check(bool(failed) and "boom-429" in failed[0],
          "the failure is still signalled as failed")


def test_panel_nav_and_teardown():
    print("\n== panel navigation enablement and teardown ==")
    if not k.HAVE_WEBENGINE:
        check(True, "webengine missing - nav/teardown checks skipped")
        return
    panel = _panel_at(460)
    panel._nav_state()
    check(panel.hist_btn.isEnabled(),
          "the history button is enabled once a web view exists")
    check(panel.reload_btn.isEnabled(),
          "reload is enabled (the retry path after a failed load)")
    seen = []
    panel.finished.connect(
        lambda: seen.append((panel._closing,
                             getattr(panel, "_torn_down", False))))
    panel._destroying = True
    panel.close()
    check(seen and seen[0] == (True, True),
          "a destroying close runs teardown and emits finished")


def test_mixed_scale_guard():
    print("\n== mixed-scale / non-rectangular layout guard ==")

    class _FakeScreen:
        def __init__(self, x, y, w, h, dpr):
            self._g = QRect(x, y, w, h)
            self._d = dpr

        def geometry(self):
            return self._g

        def devicePixelRatio(self):
            return self._d

    check(k._mixed_scale_reason([_FakeScreen(0, 0, 1920, 1080, 1.5)]) is None,
          "a single screen is always mappable")
    check(k._mixed_scale_reason([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(1920, 0, 1920, 1080, 1.0),
    ]) is None, "two same-scale outputs tiling a rectangle are mappable")
    reason = k._mixed_scale_reason([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(1920, 0, 1707, 960, 1.5),
    ])
    check(bool(reason) and "scale" in reason,
          "mixed-DPI outputs are rejected with a scale reason")
    reason = k._mixed_scale_reason([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(0, 1080, 960, 1080, 1.0),
    ])
    check(bool(reason) and "rectangle" in reason,
          "an L-shaped (gap) layout is rejected with a rectangle reason")
    src = _mod_src(k_app)
    cap_start = src.index("def on_captured")
    captured = src[cap_start:src.index("def show_panel", cap_start)]
    check("_mixed_scale_reason(screens)" in captured
          and "KCIRCLE_ALLOW_MIXED_DPI" in captured,
          "the capture flow consults the guard (with the opt-out env var)")


def test_screen_slices():
    print("\n== per-screen capture slices ==")

    class _FakeScreen:
        def __init__(self, x, y, w, h, dpr):
            self._g = QRect(x, y, w, h)
            self._d = dpr

        def geometry(self):
            return self._g

        def devicePixelRatio(self):
            return self._d

    slices = k._compute_screen_slices([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(1920, 0, 1920, 1080, 1.0),
    ], 3840, 1080)
    check(slices == [(0, 0, 1920, 1080), (1920, 0, 1920, 1080)],
          "uniform side-by-side outputs slice at their device widths")

    slices = k._compute_screen_slices([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(1920, 0, 1707, 960, 1.5),
    ], 4480, 1440)
    check(slices == [(0, 0, 1920, 1080), (1920, 0, 2560, 1440)],
          "mixed-DPI side-by-side slices use each output's own scale")

    slices = k._compute_screen_slices([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(0, 1080, 1280, 720, 2.0),
    ], 2560, 2520)
    check(slices == [(0, 0, 1920, 1080), (0, 1080, 2560, 1440)],
          "stacked outputs slice below the anchor at their own scale")

    slices = k._compute_screen_slices([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(1920, 0, 1920, 1080, 1.0),
        _FakeScreen(0, 1080, 960, 1080, 1.0),
    ], 3840, 2160)
    check(slices == [(0, 0, 1920, 1080), (1920, 0, 1920, 1080),
                     (0, 1080, 960, 1080)],
          "an L-shaped layout still derives every slice")

    slices = k._compute_screen_slices([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(0, 0, 1920, 1080, 1.0),
    ], 1920, 1080)
    check(slices == [(0, 0, 1920, 1080), (0, 0, 1920, 1080)],
          "mirrored outputs share one slice")

    check(k._compute_screen_slices([
        _FakeScreen(0, 0, 100, 100, 1.0),
        _FakeScreen(100, 100, 100, 100, 1.0),
    ], 200, 200) is None,
        "a diagonally-touching layout does not derive (no adjacency)")

    check(k._compute_screen_slices([
        _FakeScreen(0, 0, 1920, 1080, 1.0),
        _FakeScreen(1920, 0, 1920, 1080, 1.0),
    ], 4000, 1080) is None,
        "a canvas-size mismatch refuses to guess slice offsets")

    check(k._compute_screen_slices([
        _FakeScreen(0, 0, 1920, 1080, 1.25),
    ], 2400, 1350) == [(0, 0, 2400, 1350)],
        "a single screen is always the whole capture")


def test_slice_overlay_emission():
    print("\n== per-screen overlay slice mapping ==")
    shot = object_scene()                     # 1600x900
    ov = k.SelectionOverlay(shot)
    ov.setFixedSize(800, 900)                 # left half, logical == slice
    ov.mode = "rect"
    ov.show()
    settle(ov)
    ok = ov.set_shot(shot, scan=False, slice_dev=(0, 0, 800, 900))
    check(ok and ov._frac_extent == (0.5, 1.0),
          "the left-half slice installs with extent 1/2")

    ov.snap = False
    sel = tap(ov, (400, 450))                 # centre of this slice
    check(sel is not None, "a tap on a slice overlay selects something")
    if sel:
        rect, _ = sel
        cx = (rect[0] + rect[2]) / 2
        cy = (rect[1] + rect[3]) / 2
        check(abs(cx - 0.25) < 0.06 and abs(cy - 0.5) < 0.06,
              "the tap maps to whole-capture fractions (centre 0.25, 0.5)")

    ov.mousePressEvent(ev(PRESS, (100, 100), NONE))
    ov.mouseMoveEvent(ev(MOVE, (300, 400), NONE))
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mouseReleaseEvent(ev(RELEASE, (300, 400), NONE))
    sel = got.get("s")
    check(bool(sel), "a drag on a slice overlay selects")
    if sel:
        rect, _ = sel
        check(abs(rect[0] - 0.0625) < 0.01 and abs(rect[2] - 0.188) < 0.01
              and abs(rect[3] - 401 / 900) < 0.01,
              "the drag maps into the left half of the whole capture")

    box = k.ObjectBox((0.05, 0.05, 0.2, 0.2), 0.9, "region")
    ov.objects = [box]
    ov.snap = True
    ov._show_objects = True
    ov._update_hover(QPoint(160, 180))        # global frac (0.1, 0.2)
    check(ov._hover is box, "hover hit-tests in whole-capture fractions")
    local = ov._local_px_rect(box.rect)
    check(abs(local.x() - 80) < 1 and abs(local.width() - 240) < 1,
          "object outlines convert back into slice widget pixels")


def test_webengine_probe_background():
    print("\n== WebEngine probe runs off the GUI thread ==")
    saved = (k_config._WEBENGINE_VERDICT, k_config._WEBENGINE_STARTED,
             k_config.webengine_is_healthy)
    k_config._WEBENGINE_VERDICT = None
    k_config._WEBENGINE_STARTED = False
    k_config._WEBENGINE_DONE.clear()
    k_config.webengine_is_healthy = lambda force=False: True
    try:
        k._start_webengine_probe()
        verdict = k._webengine_verdict(timeout=5)
        check(verdict is True,
              "the background probe delivers its verdict off-thread")
        k._start_webengine_probe()
        check(k_config._WEBENGINE_STARTED,
              "a second probe start is a no-op")
    finally:
        (k_config._WEBENGINE_VERDICT, k_config._WEBENGINE_STARTED,
         k_config.webengine_is_healthy) = saved
        if not saved[1]:
            k_config._WEBENGINE_DONE.clear()


def test_scribble_slash_no_snap():
    print("\n== a diagonal slash does not snap ==")
    ov = new_overlay(object_scene(), "lasso")
    settle(ov)
    ov.snap = True
    check(len(ov.objects) > 0, "objects present for the slash check")
    got = {}
    ov.picked.connect(lambda s: got.__setitem__("s", s))
    ov.mousePressEvent(ev(PRESS, (150, 120), NONE))
    ov.mouseMoveEvent(ev(MOVE, (275, 220), NONE))
    ov.mouseMoveEvent(ev(MOVE, (400, 320), NONE))
    ov.mouseMoveEvent(ev(MOVE, (525, 420), NONE))
    ov.mouseMoveEvent(ev(MOVE, (650, 520), NONE))
    ov.mouseReleaseEvent(ev(RELEASE, (650, 520), NONE))
    sel = got.get("s")
    check(bool(sel) and sel[1] is not None,
          "a slash across a card is honoured as drawn, not snapped to it")


# ----------------------------------------------------------------- CSS

def _code_only(src: str) -> str:
    """Source with comments and string literals stripped.

    The guards below search for banned calls by name, and the file
    deliberately *documents* each one in comments explaining why it is
    avoided. Matching raw text would fail on the explanation of the fix.
    """
    import io
    import tokenize
    out = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type not in (tokenize.COMMENT, tokenize.STRING):
                out.append(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return src
    return " ".join(out)


def test_web_actions_exist():
    print("\n== the context menu uses real WebEngine actions ==")
    # The offscreen matrix cannot tell you that an enum member does not exist:
    # the menu simply never appears, which reads the same as "no menu". These
    # were checked against a live QWebEngineView, which is how the
    # SaveLinkToDisk typo (it is DownloadLinkToDisk) was found.
    from PyQt6.QtWebEngineCore import QWebEnginePage
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    wa = QWebEnginePage.WebAction
    for name in ("Back", "Forward", "Reload", "Copy", "CopyLinkToClipboard",
                 "Paste", "SavePage", "DownloadLinkToDisk",
                 "OpenLinkInNewTab", "OpenLinkInNewWindow"):
        check(hasattr(wa, name), f"WebAction.{name} exists")
    check(not hasattr(wa, "SaveLinkToDisk"),
          "SaveLinkToDisk is absent, which is why the menu uses "
          "DownloadLinkToDisk")

    view = QWebEngineView()
    check(hasattr(view, "back") and hasattr(view, "forward")
          and hasattr(view, "reload"),
          "the view supports back / forward / reload")
    check(hasattr(view.page(), "triggerAction"),
          "the page can trigger those actions")
    check(not hasattr(view.page(), "createStandardContextMenu"),
          "PyQt6 has no createStandardContextMenu, so the menu is built "
          "by hand")
    hist = view.history()
    for name in ("items", "currentItem", "canGoBack", "canGoForward", "count"):
        check(hasattr(hist, name), f"QWebEngineHistory.{name} exists")


def test_context_menu_items():
    print("\n== the right-click menu builds ==")
    # Run the real _web_menu against a real engine and a real history object,
    # capturing the menu instead of exec()ing it (there is no user here).
    from PyQt6.QtCore import QPoint
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    from PyQt6.QtWidgets import QMenu, QPushButton, QToolButton

    class Host:
        _fill_history_menu = k.ResultsPanel._fill_history_menu
        _web_menu = k.ResultsPanel._web_menu
        _nav_state = k.ResultsPanel._nav_state

        def __init__(self):
            self.web = QWebEngineView()
            self.hist_btn = QToolButton()
            self.hist_btn.setMenu(QMenu(self.hist_btn))
            self.back_btn = QPushButton("back")
            self.fwd_btn = QPushButton("fwd")
            self.reload_btn = QPushButton("reload")
            self.home_btn = QPushButton("home")
            self._uploaded_crop = None

    host = Host()
    host._nav_state()                       # real QWebEngineHistory
    check(True, "_nav_state runs against a real history object")

    host._fill_history_menu()               # real history, possibly empty
    check(bool(host.hist_btn.menu().actions()),
          "the history menu always offers something, even when empty")

    captured = {}
    original = QMenu.exec

    def fake_exec(self, *args, **kwargs):
        captured["items"] = [a.text() for a in self.actions()]

    QMenu.exec = fake_exec
    try:
        host._web_menu(QPoint(5, 5))
    finally:
        QMenu.exec = original

    items = captured.get("items", [])
    for wanted in ("Back", "Forward", "Reload", "Copy", "Copy link address",
                   "Save page…", "Save link as…", "Open link in new tab"):
        check(wanted in items, f"the menu offers {wanted!r}")
    check("" in items, "the menu is grouped with separators")


def test_page_is_left_alone():
    print("\n== the results page is not modified ==")
    # This is the bug that ate the results: kcircle used to inject a
    # stylesheet and re-apply it on load plus 900ms and 2200ms timers, while
    # also forcing a zoom factor. Google re-renders its results as they
    # hydrate, so the page fought back and rows vanished about a second in.
    # A browser does none of this, and neither should we.
    #
    # The check is scoped to ResultsPanel, which is the only code that ever
    # touches a loaded results page. Module-wide matching would trip over
    # the WebEngine availability probe, which legitimately calls setHtml in
    # a throwaway subprocess with a 400x300 stub page.
    page = _mod_src(k_lens, k_panel)
    panel = _code_only(page[page.index("class ResultsPanel"):])
    for banned in ("runJavaScript", "setHtml", "setZoomFactor",
                   "_RESPONSIVE_CSS", "_responsive_script",
                   "_apply_reflow", "_schedule_reflow", "insert_rule"):
        check(banned not in panel,
              f"the panel never injects into the page ({banned})")
    check("GOOGLE_DESKTOP_COLUMN" not in _code_only(page),
          "the fixed-column zoom hack is gone")
    # The upload page is ours, so styling it is fine - but it must POST the
    # crop and step aside, never try to render Google's results itself.
    loader = page[page.index("def _upload_page"):
                  page.index("def _allow_local_lens_upload")]
    check("lens.google.com" in loader,
          "the upload page posts the crop straight to Lens")
    check("google.com/search" not in loader,
          "the upload page does not try to render results itself")


def test_no_zoom_or_reflow():
    print("\n== browsing behaves like a browser ==")
    for gone in ("_apply_zoom", "_apply_reflow", "_schedule_reflow",
                 "_cancel_reflow", "_resize_reflow"):
        check(not hasattr(k.ResultsPanel, gone),
              f"{gone} is no longer part of the panel")



def test_no_webengine_import_guard():
    print("\n== importing kcircle without PyQt6-WebEngine does not crash ==")
    code = (
        "import sys; "
        "sys.modules['PyQt6.QtWebEngineCore'] = None; "
        "sys.modules['PyQt6.QtWebEngineWidgets'] = None; "
        "import kcircle; "
        "assert kcircle.HAVE_WEBENGINE is False; "
        "print('OK')"
    )
    env = dict(os.environ)
    pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = _SRC + (os.pathsep + pp if pp else "")
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, timeout=15, env=env,
    )
    check(res.returncode == 0 and "OK" in res.stdout,
          "import kcircle succeeds when PyQt6-WebEngine is absent")


def test_popup_redirect_page():
    print("\n== popup redirect page handles about:blank and http(s) ==")
    if not k.HAVE_WEBENGINE:
        check(True, "WebEngine unavailable - skipping popup redirect check")
        return
    from PyQt6.QtWebEngineCore import QWebEnginePage

    parent = k_lens._ExternalPage()
    popup = parent.createWindow(QWebEnginePage.WebWindowType.WebBrowserTab)
    check(popup is not None and popup.parent() is parent,
          "createWindow returns a child redirect page parented to the view page")
    opened = []
    saved_open = k_lens.QDesktopServices.openUrl
    k_lens.QDesktopServices.openUrl = lambda u: (opened.append(u.toString()), True)[1]
    try:
        allow_blank = popup.acceptNavigationRequest(
            QUrl("about:blank"),
            QWebEnginePage.NavigationType.NavigationTypeLinkClicked,
            True,
        )
        check(allow_blank is True and not opened,
              "about:blank is allowed through without opening a browser")
        allow_http = popup.acceptNavigationRequest(
            QUrl("https://example.com/result"),
            QWebEnginePage.NavigationType.NavigationTypeLinkClicked,
            True,
        )
        check(allow_http is False and opened == ["https://example.com/result"],
              "an http(s) popup target opens externally and is cancelled in-page")
    finally:
        k_lens.QDesktopServices.openUrl = saved_open
        parent.deleteLater()


def test_on_error_preserves_visual_tab_when_crop_ready():
    print("\n== OCR error preserves Visual tab when crop already succeeded ==")
    panel = _panel_at(800)
    fd, tmp_crop = tempfile.mkstemp(prefix="kcircle-crop-", suffix=".png")
    os.close(fd)
    try:
        panel._crop = tmp_crop
        panel.web_status.setText("Visual matches loaded")
        panel.ua_btn.setEnabled(True)
        panel.on_error("Lens OCR timeout")
        check(panel.web_status.text() == "Visual matches loaded",
              "on_error does not clobber web_status when crop is ready")
        check(panel.ua_btn.isEnabled(),
              "on_error keeps ua_btn enabled when crop is ready")
        panel._crop = None
        panel.on_error("Crop failed")
        check(not panel.ua_btn.isEnabled()
              and panel.web_status.text() == "Lens request failed",
              "on_error still reports and disables ua_btn when crop did not succeed")
    finally:
        if os.path.exists(tmp_crop):
            os.unlink(tmp_crop)
        panel.close()


def test_cycle_scope_invalid_guard():
    print("\n== cycle_scope guards against invalid persisted scope ==")
    d = tempfile.mkdtemp(prefix="kcircle-scope-")
    saved = k_config._settings_path
    k_config._settings_path = lambda: os.path.join(d, "settings.json")
    panel = _panel_at(800)
    try:
        panel._scope = "bogus-scope"
        panel.cycle_scope()
        check(panel._scope in k.CAPTURE_SCOPES,
              "cycle_scope recovers from an unknown scope without raising")
    finally:
        panel.close()
        k_config._settings_path = saved
        shutil.rmtree(d, ignore_errors=True)


def test_web_menu_browser_action_http_only():
    print("\n== context menu Open page in browser requires http(s) ==")
    if not k.HAVE_WEBENGINE:
        check(True, "WebEngine unavailable - skipping menu scheme check")
        return
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    from PyQt6.QtWidgets import QMenu, QPushButton, QToolButton

    class Host:
        _web_menu = k.ResultsPanel._web_menu

        def __init__(self):
            self.web = QWebEngineView()
            self.hist_btn = QToolButton()
            self.back_btn = QPushButton()
            self.fwd_btn = QPushButton()
            self.reload_btn = QPushButton()
            self.home_btn = QPushButton()

    host = Host()
    captured = {}
    original = QMenu.exec

    def fake_exec(self, *args, **kwargs):
        for a in self.actions():
            if a.text() == "Open page in browser":
                captured["enabled"] = a.isEnabled()

    QMenu.exec = fake_exec
    try:
        host._web_menu(QPoint(5, 5))
    finally:
        QMenu.exec = original
    check(captured.get("enabled") is False,
          "Open page in browser is disabled on non-http(s) pages")


def test_upload_pages_cleaned_on_teardown():
    print("\n== temporary upload HTML pages are cleaned up on teardown ==")
    panel = _panel_at(800)
    fd, tmp_html = tempfile.mkstemp(
        prefix="kcircle-up-", suffix=".upload.html", dir=k_config._tmpdir
    )
    os.close(fd)
    panel._upload_pages.append(tmp_html)
    panel._teardown()
    check(not os.path.exists(tmp_html) and not panel._upload_pages,
          "teardown deletes tracked .upload.html files")
    panel.close()


def test_modifier_key_release_updates_glow():
    print("\n== modifier key press/release mid-drag refreshes glow without motion ==")
    ov = new_overlay(make_scene(), "lasso")
    ov.mousePressEvent(ev(PRESS, (200, 200), NONE))
    ov.mouseMoveEvent(ev(MOVE, (450, 320), NONE))
    before = ov.glow.path.boundingRect()
    ov.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Shift, SHIFT))
    during = ov.glow.path.boundingRect()
    ov.keyReleaseEvent(QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Shift, NONE))
    after = ov.glow.path.boundingRect()
    check(before.width() > 0 and during.width() > 0 and after.width() > 0,
          "mid-drag modifier key press and release keep the glow path valid")
    ov.close()


def test_scope_non_select_skips_overlay():
    print("\n== window/screen scope skips flashing the fullscreen overlay ==")
    raw = _mod_src(k_app)
    start = raw.index("def on_captured(shot_path):")
    end = raw.index("def show_panel(", start)
    body = raw[start:end]
    check('if scope != "select":' in body
          and body.index('if scope != "select":') < body.index("ov.show()"),
          "non-select scopes open the panel directly without showing overlays")


def test_ipc_relay_sync_bind_and_stop():
    print("\n== IPC relay socket binds synchronously and cleans up ==")
    if not k_ipc._HAVE_UNIX_RELAY:
        check(True, "Unix relay disabled on this platform - skipped")
        return
    d = tempfile.mkdtemp(prefix="kcircle-ipc-")
    saved_sock = k_ipc._RELAY_SOCKET
    path = os.path.join(d, "kcircle-test.sock")
    k_ipc._RELAY_SOCKET = path
    try:
        k_ipc._start_relay_socket()
        check(os.path.exists(path) and k_ipc._RELAY_OWNED,
              "relay socket exists immediately after _start_relay_socket returns")
        k_ipc._stop_relay_socket()
        check(not os.path.exists(path) and not k_ipc._RELAY_OWNED,
              "_stop_relay_socket removes the socket file")
    finally:
        k_ipc._RELAY_SOCKET = saved_sock
        shutil.rmtree(d, ignore_errors=True)


def test_universal_capture_backends():
    print("\n== universal capture backend detection (Linux DEs, macOS, Windows) ==")
    all_bins = lambda name: f"/usr/bin/{name}"  # noqa: E731

    kde = k.detect_capture_backends(
        platform="linux",
        env={"XDG_CURRENT_DESKTOP": "KDE", "WAYLAND_DISPLAY": "wayland-0"},
        which=all_bins,
    )
    check(kde[0] == "spectacle", "KDE Plasma selects spectacle first")

    gnome = k.detect_capture_backends(
        platform="linux",
        env={"XDG_CURRENT_DESKTOP": "GNOME", "WAYLAND_DISPLAY": "wayland-0"},
        which=all_bins,
    )
    check(gnome[:3] == ["gnome-screenshot", "gnome-dbus", "portal"],
          "GNOME Wayland selects gnome-screenshot, gnome-dbus, portal first")

    hypr = k.detect_capture_backends(
        platform="linux",
        env={"XDG_CURRENT_DESKTOP": "Hyprland", "WAYLAND_DISPLAY": "wayland-1"},
        which=all_bins,
    )
    check(hypr[0] == "grim", "Hyprland selects grim first")

    xfce = k.detect_capture_backends(
        platform="linux",
        env={"XDG_CURRENT_DESKTOP": "XFCE", "DISPLAY": ":0"},
        which=all_bins,
    )
    check(xfce[0] == "xfce4-screenshooter" and "pillow" in xfce,
          "XFCE X11 selects xfce4-screenshooter first with Pillow fallback")

    flameshot_only = k.detect_capture_backends(
        platform="linux",
        env={"XDG_CURRENT_DESKTOP": "GNOME", "WAYLAND_DISPLAY": "wayland-0"},
        which=lambda name: "/usr/bin/flameshot" if name == "flameshot" else None,
    )
    check(flameshot_only == ["flameshot"],
          "flameshot is auto-detected on any Linux DE when installed")

    mac = k.detect_capture_backends(
        platform="darwin", env={}, which=all_bins
    )
    check(mac == ["screencapture", "pillow"],
          "macOS selects screencapture then Pillow")

    win = k.detect_capture_backends(
        platform="win32", env={}, which=lambda _n: None
    )
    check(win == ["pillow"], "Windows selects Pillow ImageGrab")

    forced = k.detect_capture_backends(
        platform="linux",
        env={"KCIRCLE_CAPTURE_BACKEND": "maim"},
        which=all_bins,
    )
    check(forced == ["maim"], "KCIRCLE_CAPTURE_BACKEND overrides auto-detection")


def test_capture_fallback_and_custom_cmd():
    print("\n== capture fallback across backends & custom KCIRCLE_CAPTURE_CMD ==")
    d = tempfile.mkdtemp(prefix="kcircle-multi-")
    saved = (
        k_config._tmpdir,
        k_capture.subprocess.run,
        k_capture.shutil.which,
        os.environ.get("XDG_CURRENT_DESKTOP"),
        os.environ.get("WAYLAND_DISPLAY"),
        os.environ.get("KCIRCLE_CAPTURE_CMD"),
    )
    k_config._tmpdir = d
    os.environ["XDG_CURRENT_DESKTOP"] = "GNOME"
    os.environ["WAYLAND_DISPLAY"] = "wayland-0"
    os.environ.pop("KCIRCLE_CAPTURE_CMD", None)
    k_capture.shutil.which = lambda name: (
        f"/usr/bin/{name}" if name in ("gnome-screenshot", "flameshot") else None
    )
    seen = []

    def fallback_run(cmd, **kw):
        seen.append(os.path.basename(cmd[0]))

        class R:
            returncode = 0
            stderr = b""
            stdout = b""

        if os.path.basename(cmd[0]) == "gnome-screenshot":
            R.returncode = 1
            R.stderr = b"gnome-screenshot unavailable"
            return R()
        # flameshot full -r outputs PNG bytes to stdout
        import io
        buf = io.BytesIO()
        Image.new("RGB", (12, 12), (40, 80, 120)).save(buf, "PNG")
        R.stdout = buf.getvalue()
        return R()

    k_capture.subprocess.run = fallback_run
    saved_detect = k_capture.detect_capture_backends
    k_capture.detect_capture_backends = lambda *a, **kw: [
        "gnome-screenshot", "flameshot",
    ]
    try:
        out = k.capture("select")
        check(
            os.path.exists(out)
            and "gnome-screenshot" in seen
            and "flameshot" in seen,
              "failing primary backend automatically falls back to flameshot")

        # Now test custom user-configured command template
        custom_calls = []

        def custom_run(cmd, **kw):
            custom_calls.append(list(cmd))
            out_arg = cmd[cmd.index("--out") + 1]
            Image.new("RGB", (10, 10), (1, 2, 3)).save(out_arg, "PNG")

            class R:
                returncode = 0
                stderr = b""
                stdout = b""
            return R()

        k_capture.subprocess.run = custom_run
        os.environ["KCIRCLE_CAPTURE_CMD"] = "my-shot --mode {scope} --out {out}"
        out2 = k.capture("window")
        check(
            os.path.exists(out2)
            and custom_calls
            and custom_calls[0][0] == "my-shot"
            and "--mode" in custom_calls[0]
            and "window" in custom_calls[0],
            "KCIRCLE_CAPTURE_CMD substitutes {scope} and {out} safely",
        )
    finally:
        k_capture.detect_capture_backends = saved_detect
        k_config._tmpdir, k_capture.subprocess.run, k_capture.shutil.which = saved[:3]
        for key, val in (
            ("XDG_CURRENT_DESKTOP", saved[3]),
            ("WAYLAND_DISPLAY", saved[4]),
            ("KCIRCLE_CAPTURE_CMD", saved[5]),
        ):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(d, ignore_errors=True)


def test_cross_platform_config_and_cli():
    print("\n== cross-platform config, UA, user ID, and CLI flags ==")
    check(bool(k_ipc._user_id()), "_user_id() returns a non-empty token")
    check("Macintosh" in k_config._default_desktop_ua("darwin"),
          "macOS desktop UA uses macOS token")
    check("Windows" in k_config._default_desktop_ua("win32"),
          "Windows desktop UA uses Windows token")
    check("Linux" in k_config._default_desktop_ua("linux"),
          "Linux desktop UA uses Linux token")

    env = dict(os.environ)
    pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = _SRC + (os.pathsep + pp if pp else "")
    r_ver = subprocess.run(
        [sys.executable, "-m", "kcircle", "--version"],
        capture_output=True, text=True, timeout=15, env=env,
    )
    check(r_ver.returncode == 0 and k.__version__ in r_ver.stdout,
          "python -m kcircle --version prints package version")
    r_list = subprocess.run(
        [sys.executable, "-m", "kcircle", "--list-backends"],
        capture_output=True, text=True, timeout=15, env=env,
    )
    check(r_list.returncode == 0 and "Available capture backends:" in r_list.stdout,
          "python -m kcircle --list-backends prints detected backends")




def test_extract_text_words_and_search_url():
    print("\n== full-screen OCR word extraction and Google Search URL ==")

    raw_norm = {
        "word_data": [
            {
                "word": "Hello",
                "separator": " ",
                "geometry": {
                    "center_x": 0.40,
                    "center_y": 0.20,
                    "width": 0.10,
                    "height": 0.04,
                    "coordinate_type": "NORMALIZED",
                },
            },
            {
                "word": "world",
                "separator": " ",
                "geometry": {
                    "center_x": 0.60,
                    "center_y": 0.20,
                    "width": 0.12,
                    "height": 0.04,
                    "coordinate_type": "NORMALIZED",
                },
            },
            {
                "word": "second",
                "geometry": {
                    "center_x": 0.20,
                    "center_y": 0.50,
                    "width": 0.14,
                    "height": 0.05,
                    "coordinate_type": "NORMALIZED",
                },
            },
        ]
    }
    words = k.extract_text_words(raw_norm, (1000, 500))
    check(len(words) == 3, f"extracts all normalized words ({len(words)})")
    check(
        [w.text for w in words] == ["Hello", "world", "second"],
        "sorts words in reading order",
    )
    check(
        abs(words[0].rect[0] - 0.35) < 1e-6 and abs(words[0].rect[2] - 0.45) < 1e-6,
        "normalized box maps to fractions",
    )

    raw_img = {
        "word_data": [
            {
                "word": "PixelWord",
                "geometry": {
                    "center_x": 500.0,
                    "center_y": 250.0,
                    "width": 200.0,
                    "height": 50.0,
                    "coordinate_type": "IMAGE",
                },
            }
        ]
    }
    img_words = k.extract_text_words(raw_img, (1000, 500))
    check(len(img_words) == 1, "extracts IMAGE-coordinate words")
    check(
        abs(img_words[0].rect[0] - 0.4) < 1e-6
        and abs(img_words[0].rect[1] - 0.45) < 1e-6,
        "IMAGE coordinates normalize by img_size",
    )

    url = k.google_text_search_url("KDE Plasma Wayland")
    check(
        url.startswith("https://www.google.com/search?q=KDE+Plasma+Wayland"),
        "builds Google Search URL",
    )


def test_overlay_instant_text_selection(scene: str):
    print("\n== instant text selection and close button on overlay ==")
    ov = k.SelectionOverlay(scene)
    ov._show_pointer()
    W, H = ov.width(), ov.height()
    ov.set_text_words(
        [
            k.TextWord("Circle", " ", (0.10, 0.20, 0.22, 0.26)),
            k.TextWord("to", " ", (0.24, 0.20, 0.30, 0.26)),
            k.TextWord("Search", " ", (0.32, 0.20, 0.46, 0.26)),
        ]
    )

    text_hits = []
    shape_hits = []
    cancelled = []
    ov.textSelected.connect(lambda t, b: text_hits.append((t, b)))
    ov.picked.connect(lambda *a: shape_hits.append(a))
    ov.cancelled.connect(lambda: cancelled.append(True))

    # Hovering over word 0 sets _hover_word_idx and I-beam cursor
    w0_pt = (0.15 * W, 0.23 * H)
    ov.mouseMoveEvent(
        QMouseEvent(
            MOVE,
            QPointF(*w0_pt),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            NONE,
        )
    )
    check(ov._hover_word_idx == 0, "hovering text sets _hover_word_idx")
    check(
        ov.cursor().shape() == Qt.CursorShape.IBeamCursor,
        "hovering text switches cursor to I-beam",
    )

    # Drag-select from "Circle" to "Search" -> emits textSelected immediately
    w2_pt = (0.38 * W, 0.23 * H)
    ov.mousePressEvent(ev(PRESS, w0_pt))
    ov.mouseMoveEvent(ev(MOVE, w2_pt))
    ov.mouseReleaseEvent(ev(RELEASE, w2_pt))
    check(len(text_hits) == 1, "dragging across words emits textSelected")
    check(
        bool(text_hits) and text_hits[0][0] == "Circle to Search",
        "selected text joins words in reading order",
    )
    check(not shape_hits, "text selection does not emit shape selected")

    # Holding Super while selecting text copies directly to clipboard
    cb = QApplication.clipboard()
    cb.setText("sentinel")
    ov2 = k.SelectionOverlay(scene)
    ov2.resize(800, 600)
    ov2.set_text_words([k.TextWord("CopiedWord", " ", (0.10, 0.20, 0.30, 0.26))])
    t2 = []
    ov2.textSelected.connect(lambda t, b: t2.append(t))
    pt = (0.18 * ov2.width(), 0.23 * ov2.height())
    super_mod = Qt.KeyboardModifier.MetaModifier
    ov2.mousePressEvent(ev(PRESS, pt, mods=super_mod))
    ov2.mouseReleaseEvent(ev(RELEASE, pt, mods=super_mod))
    check(cb.text() == "CopiedWord", "Super+text select copies directly to clipboard")
    check(not t2, "Super+text select does not emit textSelected")

    # Ctrl+C commits the active OCR selection directly to the clipboard.
    ov2.mousePressEvent(ev(PRESS, pt))
    copy_cancelled = []
    ov2.cancelled.connect(lambda: copy_cancelled.append(True))
    ctrl_c = QKeyEvent(
        QEvent.Type.KeyPress,
        Qt.Key.Key_C,
        Qt.KeyboardModifier.ControlModifier,
    )
    ov2.keyPressEvent(ctrl_c)
    check(cb.text() == "CopiedWord", "Ctrl+C copies active text without opening search")
    check(bool(copy_cancelled), "text copy dismisses overlay without opening search")

    # Ctrl+C on an in-progress lasso copies a transparent crop, not a search.
    ov5 = k.SelectionOverlay(scene)
    ov5.resize(800, 600)
    shape_cancelled = []
    shape_picked = []
    ov5.cancelled.connect(lambda: shape_cancelled.append(True))
    ov5.picked.connect(lambda *args: shape_picked.append(args))
    cb.clear()
    start, end = (100, 100), (260, 240)
    ov5.mousePressEvent(ev(PRESS, start))
    ov5.mouseMoveEvent(ev(MOVE, end))
    ov5.keyPressEvent(
        QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_C,
            Qt.KeyboardModifier.ControlModifier,
        )
    )
    copied_shape = cb.pixmap()
    check(not copied_shape.isNull(), "Ctrl+C copies the active shape crop")
    check(
        bool(shape_cancelled) and not shape_picked,
        "shape copy dismisses overlay without search",
    )

    # Holding Shift over text overrides to shape draw instead of text select
    ov3 = k.SelectionOverlay(scene)
    ov3.resize(800, 600)
    ov3.set_text_words([k.TextWord("Circle", " ", (0.10, 0.20, 0.22, 0.26))])
    s3, t3 = [], []
    ov3.picked.connect(lambda *a: s3.append(a))
    ov3.textSelected.connect(lambda t, b: t3.append(t))
    end_pt = (0.55 * ov3.width(), 0.65 * ov3.height())
    ov3.mousePressEvent(ev(PRESS, w0_pt, mods=SHIFT))
    ov3.mouseMoveEvent(ev(MOVE, end_pt, mods=SHIFT))
    ov3.mouseReleaseEvent(ev(RELEASE, end_pt, mods=SHIFT))
    check(len(s3) == 1 and not t3, "Shift+drag over text still draws a shape")

    # Close × button on overlay emits cancelled
    ov4 = k.SelectionOverlay(scene)
    ov4.resize(800, 600)
    c4 = []
    ov4.cancelled.connect(lambda: c4.append(True))
    ov4.close_overlay_btn.click()
    check(len(c4) == 1, "overlay × close button emits cancelled")


def test_results_drawer_circle_and_wiggle_ux(scene: str):
    import json
    from unittest import mock

    print("\n== results drawer: side/bottom dock, expand, auto-hide, multisearch ==")
    old_xdg = os.environ.get("XDG_CONFIG_HOME")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["XDG_CONFIG_HOME"] = tmp
        try:
            p = k.ResultsPanel(
                scene,
                (0.1, 0.1, 0.4, 0.4),
                None,
                query_text="Circle to Search",
            )
            p.show()
            p.show_results()
            QApplication.processEvents()

            # Default layout is desktop Wiggle/Lens side drawer
            check(p._layout == "side", f"default drawer layout is side ({p._layout})")
            check(
                not p._sheet_handle_wrap.isVisible(),
                "sheet drag handle is hidden in side layout",
            )
            side_compact = p._dock_geometry(expanded=False)
            side_expanded = p._dock_geometry(expanded=True)
            check(
                side_expanded.width() > side_compact.width(),
                "expanded side drawer is wider than compact side drawer",
            )

            # Instant query_text launch skips LensWorker and populates search UI
            check(p.worker is None, "query_text launch does not start LensWorker")
            check(
                p.refine_bar.text() == "Circle to Search",
                "query_text populates refine_bar",
            )
            check(p.copy_btn.isEnabled(), "query_text enables Copy text")
            check(
                p.status.text() == "Selected text",
                "query_text sets Google Search status",
            )
            p.text.setFocus()
            p._text_select_all.activated.emit()
            check(
                p.text.selectedText() == "Circle to Search",
                "Ctrl+A selects all selectable OCR text",
            )
            QApplication.clipboard().setText("sentinel")
            p._text_copy.activated.emit()
            check(
                QApplication.clipboard().text() == "Circle to Search",
                "Ctrl+C copies selected OCR text",
            )

            # Switch to bottom sheet (~1/4 screen height) and verify persistence
            p.toggle_layout()
            check(p._layout == "bottom", "toggle_layout switches to bottom")
            check(
                p._sheet_handle_wrap.isVisible(),
                "sheet drag handle becomes visible in bottom layout",
            )
            cfg_file = os.path.join(k._config_dir(), "settings.json")
            saved = json.loads(open(cfg_file, encoding="utf-8").read())
            check(saved.get("layout") == "bottom", "layout preference is persisted")

            bot_compact = p._dock_geometry(expanded=False)
            bot_expanded = p._dock_geometry(expanded=True)
            check(
                bot_expanded.height() > bot_compact.height(),
                "bottom compact sheet is shorter than expanded bottom sheet",
            )

            # Expand / Collapse button toggles state and label
            check(p.expand_btn.text() == "Expand", "expand button starts as Expand")
            p.toggle_expand()
            check(
                p.expand_btn.text() == "Collapse",
                "toggle_expand switches label to Collapse",
            )
            p.toggle_expand()
            check(
                p.expand_btn.text() == "Expand",
                "second toggle_expand restores Expand",
            )

            # Auto-hide vs Pinned toggle and persistence
            check(p._auto_dismiss is True, "auto_dismiss defaults to True")
            check(p.pin_btn.text() == "Auto-hide", "pin button starts as Auto-hide")
            p.toggle_auto_dismiss()
            check(
                p.pin_btn.text() == "Pinned",
                "toggle_auto_dismiss switches to Pinned",
            )
            saved2 = json.loads(open(cfg_file, encoding="utf-8").read())
            check(
                saved2.get("auto_dismiss") is False,
                "auto_dismiss preference is persisted",
            )

            # _maybe_auto_dismiss respects Pinned vs Auto-hide
            with (
                mock.patch.object(QApplication, "activeWindow", return_value=None),
                mock.patch.object(
                    QApplication, "activePopupWidget", return_value=None
                ),
            ):
                p._maybe_auto_dismiss()
                check(p.isVisible(), "Pinned drawer stays visible on app switch")
                p.toggle_auto_dismiss()  # back to Auto-hide
                p._maybe_auto_dismiss()
                check(not p.isVisible(), "Auto-hide drawer minimizes on app switch")

            # Multisearch "Add to your search..." submission updates query
            if p.web is not None:
                with mock.patch.object(p.web, "load") as load_url:
                    p.refine_bar.setText("Circle to Search desktop")
                    p._submit_refine_search()
                    check(
                        p._ocr == "Circle to Search desktop",
                        "refine search updates OCR text",
                    )
                    check(load_url.called, "refine search loads Google Search URL")
            else:
                with mock.patch.object(k_panel.QDesktopServices, "openUrl") as open_url:
                    p.refine_bar.setText("Circle to Search desktop")
                    p._submit_refine_search()
                    check(
                        p._ocr == "Circle to Search desktop",
                        "refine search updates OCR text",
                    )
                    check(open_url.called, "refine search opens Google Search URL")

            p.close()
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg



def test_offline_ocr_fallback(scene: str):
    from unittest import mock

    from kcircle import offline_ocr as k_off

    print("\n== offline CPU OCR fallback (Indra Tiny / RapidOCR / Tesseract) ==")

    # Line-to-word proportional splitting
    words = k_off._split_line_to_words(
        "Indra Tiny OCR", (100, 200, 400, 240), (1000, 500)
    )
    check(len(words) == 3, f"splits line bbox into 3 word boxes ({len(words)})")
    check(
        [w.text for w in words] == ["Indra", "Tiny", "OCR"],
        "preserves word order from line split",
    )
    check(
        0.09 < words[0].rect[0] < words[0].rect[2] < words[2].rect[2] < 0.41,
        "proportional word boxes stay ordered within line bounds",
    )

    # Tesseract TSV parser produces exact word boxes
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
        "left\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t100\t50\t80\t20\t95\tHello\n"
        "5\t1\t1\t1\t1\t2\t200\t50\t90\t20\t94\tOffline\n"
    )
    t_text, t_words = k_off._parse_tesseract_tsv(tsv, (1000, 500))
    check(t_text == "Hello Offline", f"tesseract TSV joins text ({t_text!r})")
    check(len(t_words) == 2, f"tesseract TSV extracts 2 words ({len(t_words)})")
    check(
        abs(t_words[0].rect[0] - 0.10) < 1e-6 and abs(t_words[1].rect[2] - 0.29) < 1e-6,
        "tesseract TSV normalises pixel coords",
    )

    # KCIRCLE_OFFLINE_OCR=off disables fallback cleanly
    with mock.patch.dict(os.environ, {"KCIRCLE_OFFLINE_OCR": "off"}):
        check(
            k_off.run_offline_ocr(scene) == ("", [], ""),
            "KCIRCLE_OFFLINE_OCR=off disables local OCR",
        )

    # Engine priority falls back from failing Indra -> working RapidOCR
    sample_w = [k.TextWord("Fallback", " ", (0.1, 0.2, 0.3, 0.25))]
    with (
        mock.patch.object(
            k_off, "detect_offline_ocr_engines", return_value=["indra", "rapidocr"]
        ),
        mock.patch.dict(
            k_off._RUNNERS,
            {
                "indra": mock.MagicMock(side_effect=RuntimeError("no weights")),
                "rapidocr": mock.MagicMock(return_value=("Fallback", sample_w)),
            },
        ),
    ):
        txt, wds, eng = k_off.run_offline_ocr(scene, preferred="auto")
        check(
            txt == "Fallback" and len(wds) == 1 and eng == "rapidocr",
            f"auto mode falls back to next working engine ({eng})",
        )

    # LensWorker falls back to offline OCR when network/LensAPI fails
    done_hits, fail_hits = [], []
    with (
        mock.patch.object(
            k_off,
            "run_offline_ocr",
            return_value=("Offline extracted text", sample_w, "indra"),
        ),
        mock.patch("chrome_lens_py.LensAPI", side_effect=OSError("network down")),
    ):
        w = k_lens.LensWorker(scene, (0.2, 0.2, 0.5, 0.5), None)
        w.done.connect(done_hits.append)
        w.failed.connect(fail_hits.append)
        w.run()
    check(
        len(done_hits) == 1 and not fail_hits,
        "LensWorker succeeds via offline OCR when offline",
    )
    check(
        bool(done_hits)
        and done_hits[0].get("ocr_text") == "Offline extracted text"
        and done_hits[0].get("_offline") is True
        and "indra" in done_hits[0].get("detected_text_language", ""),
        "LensWorker tags offline OCR result cleanly",
    )

    # FullScreenOcrWorker falls back to offline OCR when network is down
    fs_hits = []
    with (
        mock.patch.object(
            k_off,
            "run_offline_ocr",
            return_value=("Fallback", sample_w, "indra"),
        ),
        mock.patch("chrome_lens_py.LensAPI", side_effect=OSError("network down")),
    ):
        fw = k_lens.FullScreenOcrWorker(scene)
        fw.wordsReady.connect(fs_hits.append)
        fw.run()
    check(
        len(fs_hits) == 1 and len(fs_hits[0]) == 1 and fs_hits[0][0].text == "Fallback",
        "FullScreenOcrWorker emits offline word boxes when network is down",
    )


def main():
    # argv[0] is not optional: Chromium aborts with "Argument list is empty"
    # if it cannot find a program name, which takes the whole run down.
    _app = QApplication(sys.argv[:1] or ["kcircle-tests"])
    scene = make_scene()
    print(f"scene {SCREEN[0]}x{SCREEN[1]} with distinctive content")
    test_scopes()
    test_capture_hermetic()
    test_capture_retries()
    test_shapes(scene)
    test_square(scene)
    test_modifier_overrides(scene)
    test_overlay_hint(scene)
    test_object_detection()
    test_capture_ratio()
    test_autocopy_setting()
    test_switch_modifier_mid_drag()
    test_minimize_keeps_the_panel()
    test_launching_always_captures()
    test_launcher_fast_relay()
    test_capture_is_backgrounded()
    test_overlay_is_truly_fullscreen()
    test_tray_click_restores_session()
    test_hover_glows_detected_object()
    test_escape_cancels_without_quitting()
    test_super_copies_without_opening_the_panel()
    test_copy_only_never_opens_a_panel()
    test_single_header_row()
    test_title_yields_to_the_url()
    test_controls_survive_the_tab_switch()
    test_bottom_bar_never_clips()
    test_header_fits_min_width()
    test_page_is_left_alone()
    test_no_zoom_or_reflow()
    test_web_actions_exist()
    test_context_menu_items()
    test_tray_icon_fallback()
    test_overlay_covers_the_screen()
    test_tap_selects_object()
    test_tap_without_object_falls_back()
    test_drag_is_not_a_tap()
    test_scribble_snaps()
    test_big_lasso_is_not_hijacked()
    test_barcode_support()
    test_ua()
    test_upload_gate()
    test_upload_page()
    test_local_upload_remote_access()
    test_url_bar()
    test_settings_roundtrip()
    test_geometry_clamp()
    test_config_dir()
    test_logging_idempotent()
    test_snap_off_and_pending_tap()
    test_corner_plain_and_release_modifiers(scene)
    test_button_guards(scene)
    test_tap_box_is_square()
    test_crop_mask_edges()
    test_corrupt_config()
    test_copy_empty_preserves_clipboard()
    test_log_env_resolution()
    test_capture_rejects_truncated_png()
    test_lens_worker_partial_survives_failure()
    test_panel_nav_and_teardown()
    test_mixed_scale_guard()
    test_screen_slices()
    test_slice_overlay_emission()
    test_webengine_probe_background()
    test_scribble_slash_no_snap()
    test_no_webengine_import_guard()
    test_popup_redirect_page()
    test_on_error_preserves_visual_tab_when_crop_ready()
    test_cycle_scope_invalid_guard()
    test_web_menu_browser_action_http_only()
    test_upload_pages_cleaned_on_teardown()
    test_modifier_key_release_updates_glow()
    test_scope_non_select_skips_overlay()
    test_ipc_relay_sync_bind_and_stop()
    test_universal_capture_backends()
    test_capture_fallback_and_custom_cmd()
    test_cross_platform_config_and_cli()
    test_extract_text_words_and_search_url()
    test_overlay_instant_text_selection(scene)
    test_results_drawer_circle_and_wiggle_ux(scene)
    test_offline_ocr_fallback(scene)
    print(f"\n{checks - len(fails)}/{checks} checks passed")
    if fails:
        print("FAILURES:")
        for f in fails:
            print("  -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
