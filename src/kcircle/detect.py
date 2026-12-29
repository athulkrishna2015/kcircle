"""Local heuristic object detection (XY-cut layout analysis) and geometry."""

import math

from PyQt6.QtCore import QThread, pyqtSignal

from . import config

# Work at a fraction of the capture: detection only needs to place a box around
# a subject, and a 1080p pass costs far more time for no extra accuracy.
OBJ_WORK_W = 480

# An "object" has to be big enough to be worth searching and small enough not to
# be the whole desktop. Both bounds are fractions of the screen area.
OBJ_MIN_AREA = 0.0015  # 0.15% - a small icon
OBJ_MAX_AREA = 0.45  # 45% - a photo, but not the page

# Ignore regions thinner than this many pixels at work scale.
OBJ_MIN_SIDE = 14

# Edge threshold on the 0..255 FIND_EDGES output.
OBJ_EDGE_T = 22

# Dilation radius in work pixels.
OBJ_DILATE = 2

# A row or column counts as a gutter when its ink count is at or below this
# fraction of the region's own peak, with an absolute floor underneath.
OBJ_QUIET_RATIO = 0.03
OBJ_QUIET_FLOOR = 1

# Minimum gutter width as a fraction of the region being cut.
OBJ_MIN_GAP_RATIO = 0.025

# Recursion cap for the gutter split.
OBJ_MAX_DEPTH = 7

# Hard cap on proposed regions.
OBJ_MAX_REGIONS = 64

# Minimum ink density for a leaf region.
OBJ_MIN_INK = 0.02

# Pad the detected box outward slightly.
OBJ_PAD = 0.004

# Scribble snapping thresholds.
OBJ_SNAP_COVERAGE = 0.55
OBJ_SNAP_MAX_FILL = 0.92
OBJ_SNAP_MAX_DRAWN = 0.30

# Text region classification thresholds.
OBJ_TEXT_MIN_ASPECT = 2.2
OBJ_TEXT_MAX_INK = 0.75

# Keep running QThread wrappers alive until finished fires.
_SCANNERS = set()


class ObjectBox:
    """One proposed object, in normalised 0..1 screen coordinates."""

    __slots__ = ("rect", "score", "kind")

    def __init__(self, rect, score, kind):
        self.rect = rect  # (x1, y1, x2, y2) normalised
        self.score = score  # 0..1, higher is more confident
        self.kind = kind  # "region" or "text"

    def contains(self, nx, ny, slack=0.0):
        x1, y1, x2, y2 = self.rect
        return (
            x1 - slack <= nx <= x2 + slack
            and y1 - slack <= ny <= y2 + slack
        )

    def area(self):
        x1, y1, x2, y2 = self.rect
        return max(0.0, x2 - x1) * max(0.0, y2 - y1)

    def iou(self, other):
        ax1, ay1, ax2, ay2 = self.rect
        bx1, by1, bx2, by2 = (
            other.rect if isinstance(other, ObjectBox) else other
        )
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
    """Reduce a screenshot to a small 1-bit 'ink' map of visual edges."""
    from PIL import Image, ImageChops, ImageFilter

    with Image.open(shot_path) as im:
        gray = im.convert("L")
        full_w, full_h = gray.size

    factor = max(1, full_w // OBJ_WORK_W)
    if factor > 1:
        gray = gray.reduce(factor)
    if gray.size[0] > OBJ_WORK_W * 3 // 2:
        gray = gray.resize(
            (
                OBJ_WORK_W,
                max(1, round(gray.size[1] * OBJ_WORK_W / float(gray.size[0]))),
            ),
            Image.Resampling.BOX,
        )

    edges = gray.filter(ImageFilter.FIND_EDGES)
    edges = edges.point(lambda v: 255 if v > OBJ_EDGE_T else 0, mode="L")

    w, h = edges.size
    for box in (
        (0, 0, w, 1),
        (0, h - 1, w, h),
        (0, 0, 1, h),
        (w - 1, 0, w, h),
    ):
        edges.paste(0, box)

    for _ in range(OBJ_DILATE):
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, 1, 0))
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, -1, 0))
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, 0, 1))
        edges = ImageChops.lighter(edges, ImageChops.offset(edges, 0, -1))

    w, h = edges.size
    for box in (
        (0, 0, w, OBJ_DILATE),
        (0, h - OBJ_DILATE, w, h),
        (0, 0, OBJ_DILATE, h),
        (w - OBJ_DILATE, 0, w, h),
    ):
        edges.paste(0, box)

    return edges, full_w, full_h


def _projection(mask, axis):
    """Count of ink pixels per column (axis=0) or per row (axis=1)."""
    from PIL import Image

    w, h = mask.size
    if w <= 0 or h <= 0:
        return []
    block = 128
    if axis == 0:  # per column
        counts = [0] * w
        for y0 in range(0, h, block):
            bh = min(block, h - y0)
            raw = (
                mask.crop((0, y0, w, y0 + bh))
                .resize((w, 1), Image.Resampling.BOX)
                .tobytes()
            )
            for i, b in enumerate(raw):
                counts[i] += (b * bh + 128) // 255
        return counts
    counts = [0] * h  # per row
    for x0 in range(0, w, block):
        bw = min(block, w - x0)
        raw = (
            mask.crop((x0, 0, x0 + bw, h))
            .resize((1, h), Image.Resampling.BOX)
            .tobytes()
        )
        for i, b in enumerate(raw):
            counts[i] += (b * bw + 128) // 255
    return counts


def _split_region(prof, lo, hi, min_side):
    """The widest quiet band inside prof[lo:hi], as (start, end), or None."""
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
        if (
            (j - i) >= min_run
            and (i - lo) >= min_side
            and (hi - j) >= min_side
        ):
            if best is None or (j - i) > (best[1] - best[0]):
                best = (i, j)
        i = j
    return best


def _xy_cut(mask, x0, y0, x1, y1, depth, out):
    """Recursively split on the widest ink-free gutter until regions stop."""
    if len(out) >= OBJ_MAX_REGIONS:
        return
    w_region, h_region = x1 - x0, y1 - y0
    if (
        depth >= OBJ_MAX_DEPTH
        or w_region < OBJ_MIN_SIDE * 2
        or h_region < OBJ_MIN_SIDE * 2
    ):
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
    """Label a region 'text' or 'object', for display and snap preference."""
    wide = bw / float(max(1, bh))
    if wide >= OBJ_TEXT_MIN_ASPECT and ink < OBJ_TEXT_MAX_INK:
        return "text"
    return "object"


def _tighten(mask, box):
    """Shrink a region to the bounding box of its own ink."""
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


def rect_area(rect):
    return max(0.0, rect[2] - rect[0]) * max(0.0, rect[3] - rect[1])


def _merge_overlapping(boxes, iou_limit=0.45):
    """Collapse near-duplicate proposals, keeping the larger/higher-scoring."""
    kept = []
    for box in boxes:
        merged = False
        for idx, other in enumerate(kept):
            if box.iou(other) >= iou_limit:
                if rect_area(box.rect) > rect_area(other.rect) or (
                    rect_area(box.rect) == rect_area(other.rect)
                    and box.score > other.score
                ):
                    kept[idx] = box
                merged = True
        if not merged:
            kept.append(box)
    return kept


def _ellipse_poly(norm, segments=64):
    """Normalised polygon approximating the ellipse inscribed in `norm`."""
    x1, y1, x2, y2 = norm
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    rx, ry = (x2 - x1) / 2.0, (y2 - y1) / 2.0
    return [
        (
            cx + rx * math.cos(2.0 * math.pi * i / segments),
            cy + ry * math.sin(2.0 * math.pi * i / segments),
        )
        for i in range(segments)
    ]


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
    """True when at least 7 of a rect's 9 probe points lie inside `poly`."""
    x1, y1, x2, y2 = rect
    mx = (x1 + x2) / 2.0
    my = (y1 + y2) / 2.0
    ix = x1 + (x2 - x1) * 0.1
    iy = y1 + (y2 - y1) * 0.1
    jx = x2 - (x2 - x1) * 0.1
    jy = y2 - (y2 - y1) * 0.1
    probes = (
        (ix, iy), (mx, iy), (jx, iy),
        (ix, my), (mx, my), (jx, my),
        (ix, jy), (mx, jy), (jx, jy),
    )
    inside = sum(1 for px, py in probes if _point_in_polygon(px, py, poly))
    return inside >= 7


def _normalise(x0, y0, x1, y1, w, h):
    """Work-pixel box -> padded normalised screen rect."""
    x1n, y1n = x0 / float(w), y0 / float(h)
    x2n, y2n = x1 / float(w), y1 / float(h)
    return (
        max(0.0, x1n - OBJ_PAD),
        max(0.0, y1n - OBJ_PAD),
        min(1.0, x2n + OBJ_PAD),
        min(1.0, y2n + OBJ_PAD),
    )


def detect_objects(shot_path):
    """Propose tap targets for a frozen screenshot via XY-cut layout analysis."""
    try:
        mask, W, H = _ink_map(shot_path)
    except Exception as exc:  # noqa: BLE001
        if config.logg:
            config.logg.debug(
                "object detection could not read %s: %s", shot_path, exc
            )
        return []

    w, h = mask.size
    if w < 8 or h < 8:
        return []
    if max(_projection(mask, 0)) <= 0:
        return []  # blank screen

    regions = []
    _xy_cut(mask, 0, 0, w, h, 0, regions)

    proposals = []
    for x0, y0, x1, y1 in regions:
        bw, bh = x1 - x0, y1 - y0
        if bw < OBJ_MIN_SIDE or bh < OBJ_MIN_SIDE:
            continue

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
            ObjectBox(
                _normalise(x0, y0, x1, y1, w, h),
                score,
                _classify(bw, bh, ink),
            )
        )

    if not proposals:
        return []

    proposals = _merge_overlapping(proposals)
    proposals.sort(key=lambda b: (-b.score, rect_area(b.rect)))
    proposals = proposals[:OBJ_MAX_REGIONS]
    if config.logg:
        config.logg.debug(
            "object detection: %d proposals from %dx%d in %d regions",
            len(proposals),
            W,
            H,
            len(regions),
        )
        for b in proposals[:6]:
            config.logg.debug("  %r", b)
    return proposals


class ObjectWorker(QThread):
    """Runs detect_objects off the GUI thread."""

    found = pyqtSignal(list)

    def __init__(self, shot_path):
        super().__init__()
        self.shot_path = shot_path

    def run(self):
        boxes = []
        try:
            boxes = detect_objects(self.shot_path)
        except Exception:  # noqa: BLE001
            if config.logg:
                config.logg.debug("object detection failed", exc_info=True)
        self.found.emit(boxes)
