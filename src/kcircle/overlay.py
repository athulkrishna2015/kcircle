"""Fullscreen selection overlay and travelling glow trail."""

import os
import sys

from PyQt6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from . import config, detect, lens, screenshot


class GlowTrail:
    """The travelling light trail behind a Circle-to-Search stroke."""

    def __init__(self):
        self.path = QPainterPath()
        self.spark = QPointF()
        self.t = 0.0
        self.drawing = False

    def begin(self, at: QPointF):
        self.drawing = True
        self.t = 0.0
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
            self._paint_spark(p)
            p.restore()
            return
        head = min(length, self.t * length)

        for width, alpha, colour in (
            (26, 26, (150, 190, 255)),
            (14, 55, (120, 180, 255)),
            (7, 110, (90, 160, 255)),
        ):
            pen = QPen(QColor(*colour, alpha))
            pen.setWidth(width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(self.path)

        pen = QPen(QColor(255, 255, 255, 225))
        pen.setWidth(3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawPath(self.path)

        tail = QPainterPath()
        tail_start = max(0.0, head - 110.0)
        for i in range(41):
            d = tail_start + (head - tail_start) * i / 40.0
            pt = self.path.pointAtPercent(min(1.0, d / length))
            if i == 0:
                tail.moveTo(pt)
            else:
                tail.lineTo(pt)
        grad = QLinearGradient(
            self.path.pointAtPercent(tail_start / length),
            self.path.pointAtPercent(min(1.0, head / length)),
        )
        grad.setColorAt(0.0, QColor(255, 255, 255, 0))
        grad.setColorAt(1.0, QColor(255, 255, 255, 255))
        pen2 = QPen(grad, 5)
        pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen2)
        p.drawPath(tail)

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


class SelectionOverlay(QWidget):
    """Fullscreen, frameless. Shows the frozen screen; user drags a box."""

    picked = pyqtSignal(tuple)
    copyOnly = pyqtSignal(tuple)
    cancelled = pyqtSignal()
    missed = pyqtSignal()
    textSelected = pyqtSignal(str, tuple)

    def __init__(self, shot_path: str | None = None):
        super().__init__()
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.CustomizeWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        if sys.platform == "win32":
            flags |= Qt.WindowType.Tool
        elif sys.platform != "darwin":
            wayland = "wayland" in os.environ.get("QT_QPA_PLATFORM", "").lower()
            if os.environ.get("KCIRCLE_NO_BYPASS_WM") != "1" and not wayland:
                flags |= Qt.WindowType.BypassWindowManagerHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.BlankCursor)
        self.setMouseTracking(True)
        self._unblank = QTimer(self)
        self._unblank.setSingleShot(True)
        self._unblank.timeout.connect(self._show_pointer)

        self.shot_path = shot_path
        self.shot = QPixmap(shot_path) if shot_path else QPixmap()
        self.origin = None
        self.current = None
        self.path = []
        settings = config.load_settings()
        self.mode = settings.get("mode", config.DEFAULT_MODE)
        if self.mode not in config.SELECTION_MODES:
            self.mode = config.DEFAULT_MODE
        self._tmp_mode = None
        self._tmp_copy = False
        self._square = False
        self._circle = False
        self._last_mouse_pos = None
        self._last_move_mode = None
        self._scan_pending = False
        self._pending_tap = None
        self._hover_size = None
        self._hint_token = 0
        self._frac_origin = (0.0, 0.0)
        self._frac_extent = (1.0, 1.0)

        self.objects = []
        self.snap = bool(settings.get("snap", True))
        self._show_objects = bool(settings.get("hint", True))
        self._scanner = None
        if shot_path:
            self._start_object_scan(shot_path)

        desktop = screenshot._virtual_desktop()
        self.setGeometry(desktop)

        if os.environ.get("KCIRCLE_NO_SIZE_LOCK") != "1":
            self.setFixedSize(desktop.width(), desktop.height())

        if config.logg and shot_path:
            ratio = screenshot._capture_ratio(shot_path, desktop)
            config.logg.info(
                "overlay %dx%d logical, capture ratio %.3f "
                "(capture %dx%d device px)",
                desktop.width(),
                desktop.height(),
                ratio,
                int(desktop.width() * ratio),
                int(desktop.height() * ratio),
            )

        mode_label = {
            "rect": "rectangle",
            "corner": "corner to corner",
            "lasso": "free-form lasso",
            "ellipse": "ellipse",
            "circle": "circle",
        }.get(self.mode, "free-form lasso")

        shift_hint = (
            "hold Shift = square"
            if self.mode == "corner"
            else "hold Shift = rectangle"
        )
        tap_hint = "  ·  click an object" if self.snap else ""
        copy_key = (
            "Cmd" if sys.platform == "darwin"
            else "Win" if sys.platform == "win32"
            else "Super"
        )
        hint = QLabel(
            f"{mode_label}{tap_hint}  ·  {shift_hint}"
            f"  ·  Ctrl = ellipse  ·  Alt = circle  ·  {copy_key} = copy text"
            "  ·  Esc / right-click to cancel",
            self,
        )
        self._hint_text = hint.text()
        hint.setStyleSheet(
            "color:#f1f3f4; background:rgba(28, 27, 34, 215);"
            "border:1px solid rgba(255, 255, 255, 38); border-radius:16px;"
            "padding:7px 14px;"
        )
        hint.setFont(QFont("", 10))
        hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        hint.adjustSize()
        hint.move(24, 20)
        hint.raise_()

        self.close_overlay_btn = QPushButton("×", self)
        self.close_overlay_btn.setToolTip("Close Circle to Search (Esc)")
        self.close_overlay_btn.setFixedSize(34, 34)
        self.close_overlay_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_overlay_btn.setStyleSheet(
            "QPushButton{color:#f1f3f4; background:rgba(28, 27, 34, 220);"
            "border:1px solid rgba(255, 255, 255, 45); border-radius:17px;"
            "font-size:18px; font-weight:500; padding-bottom:2px;}"
            "QPushButton:hover{background:rgba(66, 133, 244, 220);"
            "border-color:rgba(138, 180, 248, 220);}"
        )
        self.close_overlay_btn.clicked.connect(self.cancelled.emit)
        self._place_overlay_chrome()

        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.glow = GlowTrail()
        self._glow_timer = QTimer(self)
        self._glow_timer.timeout.connect(self._glow_tick)
        self.hover_glow = GlowTrail()
        self._hover = None
        self._hover_timer = QTimer(self)
        self._hover_timer.timeout.connect(self._hover_tick)
        self._hint = hint

        # Instant on-overlay text selection (Circle to Search / Chrome Lens)
        self.text_words = []
        self._ocr_worker = None
        self._hover_word_idx = None
        self._text_sel_anchor = None
        self._text_sel_end = None
        self._pointer_shown = False

        # Subtle Google Circle to Search ambient rim glow on entry
        self._rim_phase = 0.0
        self._rim_alpha = 1.0
        self._rim_timer = QTimer(self)
        self._rim_timer.timeout.connect(self._rim_tick)

    def set_shot(
        self, shot_path: str, scan: bool = True, slice_dev=None
    ) -> bool:
        """Install the frozen frame after the overlay is constructed."""
        pix = QPixmap(shot_path)
        if pix.isNull() or pix.width() <= 0 or pix.height() <= 0:
            if config.logg:
                config.logg.error(
                    "capture %s could not be decoded as an image", shot_path
                )
            return False
        w, h = max(1, self.width()), max(1, self.height())
        screen_aspect = w / float(h)
        if slice_dev is not None:
            sx, sy, sw, sh = (int(v) for v in slice_dev)
            if (
                sw <= 0
                or sh <= 0
                or sx < 0
                or sy < 0
                or sx + sw > pix.width()
                or sy + sh > pix.height()
            ):
                if config.logg:
                    config.logg.error(
                        "capture slice %s outside capture %dx%d",
                        slice_dev,
                        pix.width(),
                        pix.height(),
                    )
                return False
            shot_pix = pix.copy(sx, sy, sw, sh)
            if shot_pix.isNull():
                return False
            slice_aspect = sw / float(sh)
            if abs(slice_aspect - screen_aspect) / screen_aspect > 0.02:
                if config.logg:
                    config.logg.error(
                        "capture slice %dx%d aspect %.3f does not "
                        "match screen %dx%d aspect %.3f",
                        sw,
                        sh,
                        slice_aspect,
                        w,
                        h,
                        screen_aspect,
                    )
                return False
            self._frac_origin = (
                sx / float(pix.width()),
                sy / float(pix.height()),
            )
            self._frac_extent = (
                sw / float(pix.width()),
                sh / float(pix.height()),
            )
            self.shot = shot_pix
        else:
            shot_aspect = pix.width() / float(pix.height())
            if abs(shot_aspect - screen_aspect) / screen_aspect > 0.02:
                if config.logg:
                    config.logg.error(
                        "capture %dx%d aspect %.3f does not match the "
                        "screen geometry %dx%d aspect %.3f; refusing "
                        "to stretch it across every output",
                        pix.width(),
                        pix.height(),
                        shot_aspect,
                        w,
                        h,
                        screen_aspect,
                    )
                return False
            self._frac_origin = (0.0, 0.0)
            self._frac_extent = (1.0, 1.0)
            self.shot = pix
        self.shot_path = shot_path
        if scan:
            self._start_object_scan(shot_path)
            self._start_text_scan(shot_path)
        self.update()
        return True


    def _place_overlay_chrome(self):
        btn = getattr(self, "close_overlay_btn", None)
        if btn is not None:
            btn.move(max(12, self.width() - btn.width() - 20), 18)
            btn.raise_()


    def set_text_words(self, words) -> None:
        """Install selectable OCR word boxes (normalised [0..1] rects)."""
        self.text_words = list(words or [])
        self._hover_word_idx = None
        self._text_sel_anchor = None
        self._text_sel_end = None
        self.update()

    def _start_text_scan(self, shot_path: str) -> None:
        if os.environ.get("KCIRCLE_NO_OVERLAY_OCR") == "1":
            return
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return
        old = getattr(self, "_ocr_worker", None)
        if old is not None:
            try:
                old.wordsReady.disconnect(self.set_text_words)
            except (TypeError, RuntimeError):
                pass
        worker = lens.FullScreenOcrWorker(shot_path)
        detect._SCANNERS.add(worker)
        worker.finished.connect(lambda w=worker: detect._SCANNERS.discard(w))
        worker.wordsReady.connect(self.set_text_words)
        self._ocr_worker = worker
        worker.start()

    def attach_ocr_worker(self, worker) -> None:
        """Share an already-started FullScreenOcrWorker across per-screen overlays."""
        if worker is None:
            return
        old = getattr(self, "_ocr_worker", None)
        if old is not None:
            try:
                old.wordsReady.disconnect(self.set_text_words)
            except (TypeError, RuntimeError):
                pass
        self._ocr_worker = worker
        worker.wordsReady.connect(self.set_text_words)

    def _word_index_at(self, pos, pad_px: float = 4.0):
        """Return index into self.text_words under widget point `pos`, or None."""
        if not self.text_words:
            return None
        px, py = float(pos.x()), float(pos.y())
        for idx, word in enumerate(self.text_words):
            r = self._local_px_rect(word.rect)
            if (
                r.left() - pad_px <= px <= r.right() + pad_px
                and r.top() - pad_px <= py <= r.bottom() + pad_px
            ):
                return idx
        return None

    def _nearest_word_index(self, pos):
        """Return closest word index to widget point `pos` during text drag."""
        exact = self._word_index_at(pos, pad_px=8.0)
        if exact is not None:
            return exact
        if not self.text_words:
            return None
        px, py = float(pos.x()), float(pos.y())
        best_idx = None
        best_dist = float("inf")
        for idx, word in enumerate(self.text_words):
            r = self._local_px_rect(word.rect)
            cx = max(r.left(), min(px, r.right()))
            cy = max(r.top(), min(py, r.bottom()))
            d = (px - cx) ** 2 + (py - cy) ** 2
            if d < best_dist:
                best_dist = d
                best_idx = idx
        return best_idx

    def _selected_text_payload(self):
        """Return (joined_text, normalised_bbox) for active text selection."""
        if self._text_sel_anchor is None or self._text_sel_end is None:
            return "", None
        lo = min(self._text_sel_anchor, self._text_sel_end)
        hi = max(self._text_sel_anchor, self._text_sel_end)
        span = self.text_words[lo : hi + 1]
        if not span:
            return "", None
        parts = []
        for i, w in enumerate(span):
            parts.append(w.text)
            if i + 1 < len(span):
                parts.append(w.separator or " ")
        text = "".join(parts).strip()
        x1 = min(w.rect[0] for w in span)
        y1 = min(w.rect[1] for w in span)
        x2 = max(w.rect[2] for w in span)
        y2 = max(w.rect[3] for w in span)
        return text, (x1, y1, x2, y2)

    def _rim_tick(self):
        self._rim_phase = (self._rim_phase + 0.03) % 1.0
        self._rim_alpha = max(0.32, self._rim_alpha - 0.012)
        self.update()
        if self._rim_alpha <= 0.32 and self._rim_timer.isActive():
            self._rim_timer.stop()

    def _paint_rim_glow(self, p: QPainter):
        if self._rim_alpha <= 0.02:
            return
        w, h = float(self.width()), float(self.height())
        if w <= 2 or h <= 2:
            return
        grad = QLinearGradient(0.0, 0.0, w, h)
        shift = self._rim_phase
        colors = (
            (0.0, QColor(66, 133, 244, int(150 * self._rim_alpha))),
            (0.28, QColor(197, 138, 249, int(145 * self._rim_alpha))),
            (0.55, QColor(234, 67, 53, int(120 * self._rim_alpha))),
            (0.78, QColor(251, 188, 4, int(120 * self._rim_alpha))),
            (1.0, QColor(52, 168, 83, int(135 * self._rim_alpha))),
        )
        for stop, col in colors:
            grad.setColorAt((stop + shift) % 1.0, col)
        p.save()
        pen = QPen(QBrush(grad), 6.0)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(QRectF(3.0, 3.0, w - 6.0, h - 6.0))
        p.restore()

    def attach_scanner(self, scanner) -> None:
        """Share an already-started ObjectWorker across per-screen overlays."""
        if scanner is None or not (self.snap or self._show_objects):
            return
        old = getattr(self, "_scanner", None)
        if old is not None:
            try:
                old.found.disconnect(self._on_objects)
            except (TypeError, RuntimeError):
                pass
        self._scanner = scanner
        self._scan_pending = True
        scanner.found.connect(self._on_objects)

    # -- slice coordinate transforms (widget px <-> capture fractions) ----
    def _to_global_frac(self, lx, ly):
        (ox, oy), (ex, ey) = self._frac_origin, self._frac_extent
        return (ox + lx * ex, oy + ly * ey)

    def _to_local_frac(self, gx, gy):
        (ox, oy), (ex, ey) = self._frac_origin, self._frac_extent
        return (
            ((gx - ox) / ex if ex else 0.0),
            ((gy - oy) / ey if ey else 0.0),
        )

    def _global_from_point(self, pt):
        return self._to_global_frac(
            pt.x() / float(max(1, self.width())),
            pt.y() / float(max(1, self.height())),
        )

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
            return
        old = getattr(self, "_scanner", None)
        if old is not None:
            try:
                old.found.disconnect(self._on_objects)
            except (TypeError, RuntimeError):
                pass
        self._scanner = detect.ObjectWorker(shot_path)
        detect._SCANNERS.add(self._scanner)
        self._scanner.finished.connect(
            lambda w=self._scanner: detect._SCANNERS.discard(w)
        )
        self._scanner.found.connect(self._on_objects)
        self._scan_pending = True
        self._scanner.start()

    def _show_pointer(self):
        self._pointer_shown = True
        if self._hover_word_idx is not None:
            self.setCursor(Qt.CursorShape.IBeamCursor)
        else:
            self.setCursor(Qt.CursorShape.CrossCursor)

    def showEvent(self, e):
        super().showEvent(e)
        self._place_overlay_chrome()
        self._unblank.start(config.POINTER_REVEAL_MS)
        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            self._rim_alpha = 1.0
            self._rim_timer.start(30)

    def _glow_tick(self):
        self.glow.t = (self.glow.t + 0.022) % 1.0
        self.update()

    def _hover_tick(self):
        self.hover_glow.t = (self.hover_glow.t + 0.022) % 1.0
        self.update()

    # hover -------------------------------------------------------------
    def _update_hover(self, pos):
        w_idx = self._word_index_at(pos) if self.origin is None else None
        if w_idx != self._hover_word_idx:
            self._hover_word_idx = w_idx
            if self._pointer_shown:
                self.setCursor(
                    Qt.CursorShape.IBeamCursor
                    if w_idx is not None
                    else Qt.CursorShape.CrossCursor
                )
            self.update()
        if w_idx is not None:
            self._set_hover(None)
            return
        obj = None
        if (
            self.origin is None
            and self._show_objects
            and self.snap
            and self.objects
        ):
            gx, gy = self._global_from_point(pos)
            obj = self.object_at(gx, gy)
        self._set_hover(obj, pos)

    def _set_hover(self, obj, pos=None):
        if obj is None:
            if self._hover is None and not self.hover_glow.drawing:
                return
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
            return
        self._hover = obj
        self._hover_size = (w, h)
        self.hover_glow.drawing = True
        local = self._local_px_rect(obj.rect)
        if pos is None:
            self.hover_glow.spark = local.center()
        path = QPainterPath()
        path.addRoundedRect(local, 4, 4)
        self.hover_glow.path = path
        self.update()
        if not self._hover_timer.isActive():
            self._hover_timer.start(16)

    # tap targets -------------------------------------------------------
    def _on_objects(self, boxes):
        self.objects = boxes
        self._scan_pending = False
        if self._pending_tap is not None:
            nx, ny, copy = self._pending_tap
            self._pending_tap = None
            self._resolve_tap(nx, ny, copy)
            return
        if self.origin is None and self._last_mouse_pos is not None:
            self._update_hover(self._last_mouse_pos)
        self.update()

    def object_at(self, nx, ny):
        best, best_area = None, None
        for box in self.objects:
            if not box.contains(nx, ny):
                continue
            area = box.area()
            if best_area is None or area < best_area:
                best, best_area = box, area
        return best

    def _tap_size(self):
        return max(48, int(min(self.width(), self.height()) * 0.08))

    def _tap_rect(self, nx, ny):
        lx, ly = self._to_local_frac(nx, ny)
        hlx = self._tap_size() / 2.0 / float(max(1, self.width()))
        hly = self._tap_size() / 2.0 / float(max(1, self.height()))
        gx1, gy1 = self._to_global_frac(max(0.0, lx - hlx), max(0.0, ly - hly))
        gx2, gy2 = self._to_global_frac(min(1.0, lx + hlx), min(1.0, ly + hly))
        return (
            min(1.0, max(0.0, gx1)),
            min(1.0, max(0.0, gy1)),
            min(1.0, max(0.0, gx2)),
            min(1.0, max(0.0, gy2)),
        )

    def object_for_stroke(self, rect, poly=None):
        rx1, ry1, rx2, ry2 = rect
        drawn = max(1e-6, (rx2 - rx1) * (ry2 - ry1))
        if drawn > detect.OBJ_SNAP_MAX_DRAWN:
            return None
        if poly:
            drawn = max(1e-6, detect._polygon_area(poly))
            if drawn > detect.OBJ_SNAP_MAX_DRAWN:
                return None
        hits = []
        for box in self.objects:
            ix1, iy1 = max(box.rect[0], rx1), max(box.rect[1], ry1)
            ix2, iy2 = min(box.rect[2], rx2), min(box.rect[3], ry2)
            if ix2 <= ix1 or iy2 <= iy1:
                continue
            inter = (ix2 - ix1) * (iy2 - iy1)
            coverage = inter / max(1e-6, box.area())
            if coverage < detect.OBJ_SNAP_COVERAGE:
                continue
            if poly and not detect._mostly_inside(box.rect, poly):
                continue
            hits.append(box)
        if len(hits) != 1:
            return None
        box = hits[0]
        if box.area() > detect.OBJ_SNAP_MAX_FILL * drawn:
            return None
        return box

    def resizeEvent(self, e):
        self._place_overlay_chrome()
        super().resizeEvent(e)
        hover = getattr(self, "_hover", None)
        if hover is not None:
            self._set_hover(hover, getattr(self, "_last_mouse_pos", None))

    # painting ---------------------------------------------------------
    def _effective_mode(self, mods):
        if mods & Qt.KeyboardModifier.AltModifier:
            return "circle"
        if mods & Qt.KeyboardModifier.ControlModifier:
            return "ellipse"
        if mods & Qt.KeyboardModifier.ShiftModifier:
            if self.mode == "corner":
                return "corner"
            return "rect"
        return self.mode

    @staticmethod
    def _is_copy_only(mods) -> bool:
        return bool(mods & Qt.KeyboardModifier.MetaModifier)

    def _shape_rect(self):
        rect = QRect(self.origin, self.current).normalized()
        if self._square:
            side = max(rect.width(), rect.height())
            ax, ay = self.origin.x(), self.origin.y()
            left = ax if self.current.x() >= ax else ax - side
            top = ay if self.current.y() >= ay else ay - side
            rect = QRect(left, top, side, side)
        elif self._circle:
            side = max(rect.width(), rect.height())
            cx, cy = rect.center().x(), rect.center().y()
            rect = QRect(cx - side // 2, cy - side // 2, side, side)
        return rect.intersected(self.rect())

    def _apply_modifiers(self, mods):
        self._tmp_mode = self._effective_mode(mods)
        self._square = self._tmp_mode == "corner" and bool(
            mods & Qt.KeyboardModifier.ShiftModifier
        )
        self._circle = self._tmp_mode == "circle"

    def _sync_stroke_glow(self, appended=False, pos=None):
        """Keep GlowTrail's path aligned with the active stroke shape."""
        if self._tmp_mode == "lasso":
            if getattr(self, "_last_move_mode", None) != "lasso":
                if self.path:
                    self.glow.path = QPainterPath(QPointF(self.path[0]))
                    for pt in self.path[1:]:
                        self.glow.path.lineTo(QPointF(pt))
                else:
                    self.glow.path = QPainterPath()
            elif appended and pos is not None:
                self.glow.path.lineTo(QPointF(pos))
        else:
            self.glow.path = self._shape() or QPainterPath()
        self._last_move_mode = self._tmp_mode

    def _clamp_point(self, pt):
        return QPoint(
            min(max(pt.x(), 0), max(0, self.width() - 1)),
            min(max(pt.y(), 0), max(0, self.height() - 1)),
        )

    def _flash_hint(self, message):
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
            pen = QPen(QColor(255, 255, 255, 46))
            pen.setWidth(1)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for box in self.objects:
                if box is self._hover:
                    continue
                p.drawRoundedRect(self._local_px_rect(box.rect), 4, 4)

        if shape is not None:
            p.save()
            p.setClipPath(shape, Qt.ClipOperation.IntersectClip)
            p.drawPixmap(self.rect(), self.shot)
            p.restore()

        # Instant on-overlay text highlights (hovered word & active selection)
        if self.text_words:
            if (
                self._text_sel_anchor is not None
                and self._text_sel_end is not None
            ):
                lo = min(self._text_sel_anchor, self._text_sel_end)
                hi = max(self._text_sel_anchor, self._text_sel_end)
                p.save()
                p.setPen(QPen(QColor(138, 180, 248, 220), 1.2))
                p.setBrush(QColor(66, 133, 244, 118))
                for word in self.text_words[lo : hi + 1]:
                    r = self._local_px_rect(word.rect).adjusted(-2, -1, 2, 1)
                    p.drawRoundedRect(r, 4, 4)
                p.restore()
            elif (
                self._hover_word_idx is not None
                and 0 <= self._hover_word_idx < len(self.text_words)
            ):
                p.save()
                p.setPen(QPen(QColor(138, 180, 248, 140), 1.0))
                p.setBrush(QColor(66, 133, 244, 52))
                r = self._local_px_rect(
                    self.text_words[self._hover_word_idx].rect
                ).adjusted(-2, -1, 2, 1)
                p.drawRoundedRect(r, 4, 4)
                p.restore()

        self.glow.paint(p)
        if self._hover is not None and self.hover_glow.drawing:
            self.hover_glow.paint(p)
        self._paint_rim_glow(p)
        p.end()

    def _shape(self):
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
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        if self.origin is not None:
            return
        pos = self._clamp_point(e.position().toPoint())
        mods = e.modifiers()
        shape_mod = bool(
            mods
            & (
                Qt.KeyboardModifier.ShiftModifier
                | Qt.KeyboardModifier.ControlModifier
                | Qt.KeyboardModifier.AltModifier
            )
        )
        word_idx = None if shape_mod else self._word_index_at(pos)
        if word_idx is not None:
            self._tmp_copy = self._is_copy_only(mods)
            self._set_hover(None)
            self._text_sel_anchor = word_idx
            self._text_sel_end = word_idx
            self._last_mouse_pos = pos
            self.update()
            return
        self._apply_modifiers(mods)
        self._tmp_copy = self._is_copy_only(mods)
        self._set_hover(None)
        self._last_move_mode = None
        self.path = [pos]
        self.origin = pos
        self.current = pos
        self._last_mouse_pos = pos
        self.glow.begin(QPointF(pos))
        self._glow_timer.start(16)
        self.update()

    def mouseMoveEvent(self, e):
        pos = self._clamp_point(e.position().toPoint())
        self._last_mouse_pos = pos
        if self._text_sel_anchor is not None:
            if not (e.buttons() & Qt.MouseButton.LeftButton):
                self._text_sel_anchor = None
                self._text_sel_end = None
                self.update()
                return
            idx = self._nearest_word_index(pos)
            if idx is not None and idx != self._text_sel_end:
                self._text_sel_end = idx
                self.update()
            return
        if self.origin is not None and not (
            e.buttons() & Qt.MouseButton.LeftButton
        ):
            self._reset()
        if self.origin is None:
            self._update_hover(pos)
            return
        self._apply_modifiers(e.modifiers())
        if self._is_copy_only(e.modifiers()):
            self._tmp_copy = True
        self.current = pos
        self.glow.spark = QPointF(pos)
        appended = False
        if not self.path:
            self.path = [self.origin]
            appended = True
        elif (pos - self.path[-1]).manhattanLength() >= 2:
            self.path.append(pos)
            appended = True
        self._sync_stroke_glow(appended=appended, pos=pos)
        self.update()

    def leaveEvent(self, e):
        self._set_hover(None)
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        if self._text_sel_anchor is not None:
            text, bbox = self._selected_text_payload()
            copy_only = self._tmp_copy or self._is_copy_only(e.modifiers())
            self._text_sel_anchor = None
            self._text_sel_end = None
            self._tmp_copy = False
            self.update()
            if text and bbox is not None:
                if copy_only:
                    QApplication.clipboard().setText(text)
                    self.cancelled.emit()
                else:
                    self.textSelected.emit(text, bbox)
            return
        if self.origin is None:
            return
        if self.width() <= 0 or self.height() <= 0:
            self._reset()
            return
        self.current = self._clamp_point(e.position().toPoint())
        self._apply_modifiers(e.modifiers())
        mode = self._tmp_mode or self.mode
        copy_only = self._tmp_copy or self._is_copy_only(e.modifiers())
        self._tmp_mode = None
        self._tmp_copy = False
        self._glow_timer.stop()
        w = max(1, self.width())
        h = max(1, self.height())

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
            if config.logg:
                config.logg.info(
                    "lasso: %d points, bbox %.3f,%.3f-%.3f,%.3f",
                    len(poly),
                    *rect,
                )

            if self.snap and self.objects:
                snapped = self.object_for_stroke(rect, poly)
                if snapped is not None:
                    if config.logg:
                        config.logg.info(
                            "scribble snapped to object %s", snapped.rect
                        )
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
        _gx1, _gy1 = self._to_global_frac(rect.left() / w, rect.top() / h)
        _gx2, _gy2 = self._to_global_frac(
            (rect.right() + 1) / w, (rect.bottom() + 1) / h
        )
        norm = (
            min(1.0, max(0.0, _gx1)),
            min(1.0, max(0.0, _gy1)),
            min(1.0, max(0.0, _gx2)),
            min(1.0, max(0.0, _gy2)),
        )
        poly = None
        if mode in ("ellipse", "circle"):
            poly = detect._ellipse_poly(norm)
        self._reset()
        self._emit((norm, poly), copy_only)

    def _is_tap(self, e):
        mods = e.modifiers()
        if mods & (
            Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
        ):
            return False
        if self.origin is None or self.current is None:
            return False
        moved = (self.current - self.origin).manhattanLength()
        return moved <= config.TAP_SLOP

    def _emit(self, payload, copy=None):
        if copy if copy is not None else getattr(self, "_tmp_copy", False):
            self.copyOnly.emit(payload)
        else:
            self.picked.emit(payload)

    def _handle_tap(self, copy=False):
        nx, ny = self._global_from_point(self.current)
        if self._scan_pending and self.snap:
            self._pending_tap = (nx, ny, copy)
            self._reset()
            return
        self._resolve_tap(nx, ny, copy)

    def _resolve_tap(self, nx, ny, copy=False):
        box = self.object_at(nx, ny) if self.snap else None
        self._reset()
        if box is not None:
            if config.logg:
                config.logg.info(
                    "tap selected object %s (score %.2f)",
                    box.rect,
                    box.score,
                )
            self._emit((box.rect, None), copy)
            return
        if config.logg:
            config.logg.info(
                "tap hit no object; using a small box at %.3f,%.3f", nx, ny
            )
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
        if (
            e.key() == Qt.Key.Key_C
            and e.modifiers() & Qt.KeyboardModifier.ControlModifier
            and not e.isAutoRepeat()
        ):
            if self._text_sel_anchor is not None:
                text, _bbox = self._selected_text_payload()
                if text:
                    QApplication.clipboard().setText(text)
                    self._text_sel_anchor = None
                    self._text_sel_end = None
                    self._tmp_copy = False
                    self.update()
                    self.cancelled.emit()
                    e.accept()
                    return
            elif self.origin is not None and self.current is not None:
                self.current = self._clamp_point(self.current)
                mode = self._tmp_mode or self.mode
                if mode == "lasso" and len(self.path) >= 3:
                    xs = [point.x() for point in self.path]
                    ys = [point.y() for point in self.path]
                    bounds = QRect(
                        min(xs),
                        min(ys),
                        max(xs) - min(xs) + 1,
                        max(ys) - min(ys) + 1,
                    )
                    rect = QRectF(bounds.intersected(self.rect()))
                else:
                    rect = QRectF(self._shape_rect())
                if mode in ("ellipse", "circle"):
                    path = QPainterPath()
                    path.addEllipse(rect)
                elif mode == "lasso" and len(self.path) >= 3:
                    path = QPainterPath(QPointF(self.path[0]))
                    for point in self.path[1:]:
                        path.lineTo(QPointF(point))
                    path.closeSubpath()
                else:
                    path = QPainterPath()
                    path.addRect(rect)
                image = self.shot.copy(
                    max(0, rect.toAlignedRect().x()),
                    max(0, rect.toAlignedRect().y()),
                    min(self.width(), rect.toAlignedRect().right() + 1)
                    - max(0, rect.toAlignedRect().x()),
                    min(self.height(), rect.toAlignedRect().bottom() + 1)
                    - max(0, rect.toAlignedRect().y()),
                )
                if not image.isNull():
                    masked = QPixmap(image.size())
                    masked.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(masked)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    offset = rect.toAlignedRect().topLeft()
                    path.translate(-offset.x(), -offset.y())
                    painter.setClipPath(path)
                    painter.drawPixmap(0, 0, image)
                    painter.end()
                    QApplication.clipboard().setPixmap(masked)
                    self._tmp_copy = False
                    self._reset()
                    self.cancelled.emit()
                    e.accept()
                    return
            e.accept()
            return
        if (
            self.origin is not None
            and not e.isAutoRepeat()
            and e.key()
            in (
                Qt.Key.Key_Shift,
                Qt.Key.Key_Control,
                Qt.Key.Key_Alt,
                Qt.Key.Key_Meta,
            )
        ):
            self._apply_modifiers(e.modifiers())
            if self._is_copy_only(e.modifiers()):
                self._tmp_copy = True
            self._sync_stroke_glow()
            self.update()
            return
        super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if (
            self.origin is not None
            and not e.isAutoRepeat()
            and e.key()
            in (
                Qt.Key.Key_Shift,
                Qt.Key.Key_Control,
                Qt.Key.Key_Alt,
                Qt.Key.Key_Meta,
            )
        ):
            self._apply_modifiers(e.modifiers())
            self._sync_stroke_glow()
            self.update()
            return
        super().keyReleaseEvent(e)

    def closeEvent(self, e):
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
