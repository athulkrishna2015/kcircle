"""Floating always-on-top results panel and chrome widgets."""

import json
import os

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QDesktopServices,
    QGuiApplication,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRegion,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import config, lens, screenshot


def rounded_mask(w: int, h: int, radius: int) -> QRegion:
    """Clip a frameless window to rounded corners."""
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w, h), radius, radius)
    return QRegion(path.toFillPolygon().toPolygon())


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

        x = int(self.pos * r.width())
        grad = QLinearGradient(x - 90, 0, x + 90, 0)
        grad.setColorAt(0.0, QColor(255, 255, 255, 0))
        grad.setColorAt(0.5, QColor(215, 230, 255, 55))
        grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(grad))
        p.drawRoundedRect(QRectF(0, 8, r.width(), 112), 8, 8)
        p.end()


class DragBar(QLabel):
    """Header strip that drags the frameless panel around."""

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
            return

        self._off = (
            e.globalPosition().toPoint() - win.frameGeometry().topLeft()
        )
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
        pen = QPen(QColor(config.MUTED))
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
            w, h = config.clamp_panel_size(
                self._size.width() + d.x(), self._size.height() + d.y()
            )
            self.panel.resize(w, h)

    def mouseReleaseEvent(self, _):
        self._pos = self._size = None


class ResultsPanel(QWidget):
    """Small always-on-top card that minimizes to the tray instead of closing."""

    finished = pyqtSignal()
    newCapture = pyqtSignal()
    minimized = pyqtSignal()

    def __init__(
        self,
        shot_path: str,
        region: tuple,
        translate_to: str | None,
        poly: list | None = None,
        query_text: str | None = None,
        layout: str | None = None,
    ):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setStyleSheet(f"background:{config.PANEL_BG}; color:{config.FG};")
        self.setMinimumSize(config.MIN_PANEL_W, config.MIN_PANEL_H)
        self.resize(config.PANEL_W, config.PANEL_H)
        self._restore_geometry()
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
        self._upload_pages = []
        self.worker = None
        self._query_text = (query_text or "").strip() or None
        self._expanded = False
        self._slide_anim = None
        self._explicit_layout = layout

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 6)
        outer.setSpacing(6)

        # Bottom-sheet drag pill handle (shown in "bottom" Circle to Search mode)
        self._sheet_handle_wrap = QWidget()
        sh_row = QHBoxLayout(self._sheet_handle_wrap)
        sh_row.setContentsMargins(0, 0, 0, 2)
        sh_row.addStretch(1)
        self._sheet_handle = QPushButton()
        self._sheet_handle.setFixedSize(44, 5)
        self._sheet_handle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sheet_handle.setToolTip("Expand / collapse results sheet")
        self._sheet_handle.setStyleSheet(
            "QPushButton{background:#5f5b6b; border:none; border-radius:2px;}"
            "QPushButton:hover{background:#8ab4f8;}"
        )
        self._sheet_handle.clicked.connect(self.toggle_expand)
        sh_row.addWidget(self._sheet_handle)
        sh_row.addStretch(1)
        outer.addWidget(self._sheet_handle_wrap)

        head_row = QHBoxLayout()
        head_row.setSpacing(3)
        self._head_row = head_row
        self.new_btn = QPushButton("+")
        self.new_btn.setToolTip("Start a new capture")
        self.min_btn = QPushButton("\u2013")
        self.min_btn.setToolTip("Minimize to the tray")
        self.min_btn.clicked.connect(self.minimize)
        self.close_btn = QPushButton("\u00d7")
        self.close_btn.setToolTip("Close results (Esc)")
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
        self.hist_btn.setPopupMode(
            QToolButton.ToolButtonPopupMode.InstantPopup
        )
        self.hist_btn.setStyleSheet(nav_qss)
        self.reload_btn = QPushButton("\u21bb")
        self.reload_btn.setToolTip("Reload")
        self.reload_btn.clicked.connect(lambda: self._nav("reload"))
        for b in (
            self.back_btn,
            self.fwd_btn,
            self.home_btn,
            self.reload_btn,
            self.hist_btn,
        ):
            b.setStyleSheet(nav_qss)
            b.setFixedWidth(30)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setEnabled(False)
        for b in (
            self.back_btn,
            self.fwd_btn,
            self.home_btn,
            self.hist_btn,
            self.reload_btn,
        ):
            head_row.addWidget(b)

        self.url_bar = QLineEdit()
        self.url_bar.setPlaceholderText("results URL")
        self.url_bar.setClearButtonEnabled(True)
        self.url_bar.setFixedHeight(24)
        self.url_bar.setMinimumWidth(46)
        self.url_bar.setStyleSheet(
            f"QLineEdit{{background:#1b1a20; color:{config.MUTED};"
            "border:1px solid #34313d; border-radius:5px;"
            "padding:0 6px; font-size:11px;}"
            f"QLineEdit:focus{{color:{config.FG}; border-color:#5a5470;}}"
        )
        self.url_bar.returnPressed.connect(self._url_go)
        self.url_bar.editingFinished.connect(self._url_revert)
        head_row.addWidget(self.url_bar, 1)

        self._title_text = "Circle to Search"
        title = DragBar(self._title_text)
        title.setStyleSheet(
            f"color:{config.ACCENT}; font-size:11px; font-weight:600; "
            "padding:0 4px;"
        )
        title.setFixedHeight(18)
        self.title = title
        title.setMinimumWidth(16)
        head_row.addWidget(title)
        head_row.addWidget(self.min_btn)
        head_row.addWidget(self.close_btn)
        outer.addLayout(head_row)

        # Multisearch / "Add to your search..." pill bar (Google Circle to Search)
        self.search_strip = QWidget()
        srow = QHBoxLayout(self.search_strip)
        srow.setContentsMargins(0, 0, 0, 0)
        srow.setSpacing(4)
        self.refine_bar = QLineEdit()
        self.refine_bar.setPlaceholderText("Add to your search…")
        self.refine_bar.setClearButtonEnabled(True)
        self.refine_bar.setFixedHeight(28)
        self.refine_bar.setStyleSheet(
            f"QLineEdit{{background:#1b1a20; color:{config.FG};"
            "border:1px solid #3b3746; border-radius:14px;"
            "padding:0 12px; font-size:12px;}"
            "QLineEdit:focus{border-color:#8ab4f8;}"
        )
        self.refine_bar.returnPressed.connect(self._submit_refine_search)
        if self._query_text:
            self.refine_bar.setText(self._query_text)
        srow.addWidget(self.refine_bar, 1)
        outer.addWidget(self.search_strip)

        self.stack = QStackedWidget()
        self.stack.setStyleSheet(
            "QStackedWidget{border:1px solid #34313d;border-radius:8px;}"
        )
        outer.addWidget(self.stack, 1)

        # ---- tab 1: native text
        text_page = QWidget()
        tp = QVBoxLayout(text_page)
        tp.setContentsMargins(12, 10, 12, 10)
        tp.setSpacing(8)

        self.status = QLabel("Working...")
        self.status.setStyleSheet(f"color:{config.MUTED};")
        tp.addWidget(self.status)

        self.preview = QLabel()
        self.preview.setFixedHeight(96)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setStyleSheet(
            f"background:{config.DARK}; border:1px solid #3a3742; "
            "border-radius:6px;"
        )
        tp.addWidget(self.preview)

        self.text = QLabel()
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.text.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._text_select_all = QShortcut(
            QKeySequence.StandardKey.SelectAll, self.text
        )
        self._text_select_all.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._text_select_all.activated.connect(self._select_all_text)
        self._text_copy = QShortcut(QKeySequence.StandardKey.Copy, self.text)
        self._text_copy.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._text_copy.activated.connect(self._copy_selected_text)
        self.text.setStyleSheet("font-size:13px;")
        tp.addWidget(self.text, 1)

        self.copy_btn = QPushButton("Copy text")
        self.copy_btn.setEnabled(False)
        self.copy_btn.clicked.connect(self.copy_text)
        self.mode_btn = QPushButton()
        self.mode_btn.clicked.connect(self.cycle_mode)
        self.mode_btn.setToolTip(
            "Selection style for the next search.\n\n"
            "lasso  - free-form loop, like Android Circle to Search\n"
            "ellipse- drag an ellipse\n"
            "circle - drag a constrained circle\n"
            "rect   - plain rectangle drag\n"
            "corner - drag corner to corner; hold Shift for a square\n\n"
            "Mid-drag overrides: Shift = rectangle (or square in corner mode), "
            "Ctrl = ellipse, Alt = circle, Super = copy text only."
        )
        self._settings0 = config.load_settings()
        self._mode = self._settings0.get("mode", config.DEFAULT_MODE)
        if self._mode not in config.SELECTION_MODES:
            self._mode = config.DEFAULT_MODE
        self._snap = bool(self._settings0.get("snap", True))
        self._autocopy = bool(self._settings0.get("autocopy", False))
        self._ua_mode = self._settings0.get("ua", "desktop")
        self._scope = self._settings0.get("scope", "select")
        saved_layout = self._explicit_layout or self._settings0.get(
            "layout", config.DEFAULT_PANEL_LAYOUT
        )
        self._layout = (
            saved_layout
            if saved_layout in config.PANEL_LAYOUTS
            else config.DEFAULT_PANEL_LAYOUT
        )
        self._auto_dismiss = bool(self._settings0.get("auto_dismiss", True))
        self._tab = self._settings0.get(
            "tab", 1 if config.HAVE_WEBENGINE else 0
        )
        if self._tab not in (0, 1) or (
            self._tab == 1 and not config.HAVE_WEBENGINE
        ):
            self._tab = 1 if config.HAVE_WEBENGINE else 0
        if self._scope not in config.CAPTURE_SCOPES:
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
            "When on, the screen is scanned while the overlay opens and "
            "objects are outlined:\n"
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
            "mobile  - mobile layout that reflows to narrow panel widths\n"
            "desktop - full desktop result layout\n\n"
            "Applies to the Visual matches tab."
        )
        self.expand_btn = QPushButton("Expand")
        self.expand_btn.clicked.connect(self.toggle_expand)
        self.expand_btn.setToolTip(
            "Toggle between compact overlay drawer and expanded reading view."
        )
        self.layout_btn = QPushButton()
        self.layout_btn.clicked.connect(self.toggle_layout)
        self.layout_btn.setToolTip(
            "Switch results drawer position:\n\n"
            "side   - Desktop Wiggle/Lens side drawer (default)\n"
            "bottom - Compact Circle to Search bottom sheet (~1/4 screen height)"
        )
        self._refresh_layout_btn()
        self.pin_btn = QPushButton()
        self.pin_btn.clicked.connect(self.toggle_auto_dismiss)
        self.pin_btn.setToolTip(
            "Auto-hide closes the results drawer automatically when you switch "
            "to another app. Switch to Pinned to keep it open side-by-side."
        )
        self._refresh_pin_btn()

        for b in (
            self.copy_btn,
            self.expand_btn,
            self.layout_btn,
            self.pin_btn,
            self.mode_btn,
            self.ua_btn,
            self.scope_btn,
            self.snap_btn,
            self.autocopy_btn,
        ):
            b.setStyleSheet(
                "QPushButton{background:#34313d; color:#e6e1e5;"
                "border:none; border-radius:5px; padding:7px 11px;}"
                "QPushButton:hover{background:#413d4d;}"
            )
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_mode_btn()
        self.stack.addWidget(text_page)

        # ---- tab 2: real Google Lens results
        self.web = None
        if config.HAVE_WEBENGINE and config.QWebEngineView is not None:
            web_page = QWidget()
            wp = QVBoxLayout(web_page)
            wp.setContentsMargins(0, 0, 0, 0)
            self.web = config.QWebEngineView()
            if lens._ExternalPage is not None:
                self.web.setPage(lens._ExternalPage(self.web.page().profile()))
            lens._allow_local_lens_upload(self.web.page())
            self.web.page().profile().setHttpUserAgent(
                config.UA_PRESETS.get(self._ua_mode, config.MOBILE_UA)
            )
            self.web.loadFinished.connect(self._on_web_loaded)
            self.web.urlChanged.connect(self._sync_url)
            self.web.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu
            )
            self.web.customContextMenuRequested.connect(self._web_menu)
            wp.addWidget(self.web, 1)
            self.web_status = QLabel("Loading Google Lens results...", self.web)
            self.web_status.setStyleSheet(
                f"color:{config.MUTED}; background:#232228cc; padding:3px 7px;"
                "border-radius:4px; font-size:11px;"
            )
            self.web_status.move(6, 6)
            self.web_status.raise_()
            self.stack.addWidget(web_page)
        else:
            self.stack.addWidget(QLabel("PyQt6-WebEngine not installed"))

        # --- bottom bar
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

        brow.addStretch(1)

        self._controls = [
            self.copy_btn,
            self.expand_btn,
            self.layout_btn,
            self.pin_btn,
            self.mode_btn,
            self.ua_btn,
            self.scope_btn,
            self.snap_btn,
            self.autocopy_btn,
        ]
        for b in self._controls:
            b.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            brow.addWidget(b)

        self._overflow = QToolButton()
        self._overflow.setText("\u00bb")
        self._overflow.setToolTip("More controls")
        self._overflow.setPopupMode(
            QToolButton.ToolButtonPopupMode.InstantPopup
        )
        self._overflow.setFixedWidth(28)
        self._overflow.setCursor(Qt.CursorShape.PointingHandCursor)
        self._overflow.setStyleSheet(
            "QToolButton{background:#34313d; color:#e6e1e5;"
            "border:none; border-radius:5px; font-size:13px; padding:4px;}"
            "QToolButton:hover{background:#413d4d;}"
        )
        self._overflow.setVisible(False)
        self._overflow_sig = None
        brow.addWidget(self._overflow)
        outer.addWidget(self.bottom)

        self.tab_text.setChecked(self._tab == 0)
        self.tab_visual.setChecked(self._tab == 1)
        self.tab_text.clicked.connect(lambda: self._set_tab(0))
        self.tab_visual.clicked.connect(lambda: self._set_tab(1))

        if self._tab == 1:
            self._select_visual()
        else:
            self.stack.setCurrentIndex(0)

        self._footer_default = "Esc minimize · drag title · corner resize"
        self.footer = QLabel(self._footer_default)
        self.footer.setStyleSheet(
            f"color:{config.MUTED}; font-size:11px; padding:0 2px;"
        )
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

        self._sheet_handle_wrap.setVisible(self._layout == "bottom")
        self.place_near_cursor()

        self._esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc.activated.connect(self._esc_pressed)

    def _esc_pressed(self):
        focused = QApplication.focusWidget()
        if focused is getattr(self, "url_bar", None):
            self.url_bar.clearFocus()
            self._url_revert()
            return
        if focused is getattr(self, "refine_bar", None):
            self.refine_bar.clearFocus()
            return
        self.minimize()

    def _dock_geometry(self, expanded: bool | None = None) -> QRect:
        """Compute target screen geometry for 'side' or 'bottom' overlay drawer."""
        if expanded is None:
            expanded = getattr(self, "_expanded", False)
        scr = (
            QGuiApplication.screenAt(QCursor.pos())
            or QGuiApplication.primaryScreen()
        )
        avail = scr.availableGeometry() if scr else QRect(0, 0, 1280, 720)
        margin = 12
        if getattr(self, "_layout", config.DEFAULT_PANEL_LAYOUT) == "bottom":
            w = max(config.MIN_PANEL_W, min(int(avail.width() * 0.62), 960))
            w = min(w, max(config.MIN_PANEL_W, avail.width() - 2 * margin))
            if expanded:
                h = max(
                    config.MIN_PANEL_H,
                    min(int(avail.height() * 0.78), avail.height() - 2 * margin),
                )
            else:
                # Compact ~1/4 screen height (desktop-friendly Circle to Search sheet)
                h = max(config.MIN_PANEL_H, min(int(avail.height() * 0.27), 340))
                h = min(h, max(config.MIN_PANEL_H, avail.height() - 2 * margin))
            x = avail.left() + (avail.width() - w) // 2
            y = avail.bottom() - h - margin + 1
            return QRect(x, y, w, h)
        # Default: "side" drawer (Chrome Lens / Chromebook Wiggle to Search)
        if expanded:
            w = max(config.MIN_PANEL_W, min(int(avail.width() * 0.58), 920))
        else:
            w = max(config.MIN_PANEL_W, min(int(avail.width() * 0.28), 520))
        w = min(w, max(config.MIN_PANEL_W, avail.width() - 2 * margin))
        h = max(config.MIN_PANEL_H, avail.height() - 2 * margin)
        x = avail.right() - w - margin + 1
        y = avail.top() + margin
        return QRect(x, y, w, h)

    def _animate_to(self, target: QRect, from_edge: bool = False) -> None:
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            self.setGeometry(target)
            return
        start = QRect(target)
        if from_edge:
            if getattr(self, "_layout", "side") == "bottom":
                start.moveTop(target.bottom() + 24)
            else:
                start.moveLeft(target.right() + 24)
        else:
            start = self.geometry()
        self.setGeometry(start)
        anim = QPropertyAnimation(self, b"geometry", self)
        anim.setDuration(210)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(start)
        anim.setEndValue(target)
        self._slide_anim = anim
        anim.start()

    def _refresh_layout_btn(self) -> None:
        self.layout_btn.setText(f"Dock: {self._layout}")
        if hasattr(self, "_sheet_handle_wrap"):
            self._sheet_handle_wrap.setVisible(self._layout == "bottom")

    def _refresh_pin_btn(self) -> None:
        self.pin_btn.setText("Auto-hide" if self._auto_dismiss else "Pinned")

    def toggle_expand(self) -> None:
        self._expanded = not getattr(self, "_expanded", False)
        self.expand_btn.setText("Collapse" if self._expanded else "Expand")
        self._animate_to(self._dock_geometry(self._expanded), from_edge=False)

    def toggle_layout(self) -> None:
        idx = config.PANEL_LAYOUTS.index(self._layout)
        self._layout = config.PANEL_LAYOUTS[(idx + 1) % len(config.PANEL_LAYOUTS)]
        self._settings0 = config._update_settings("layout", self._layout)
        self._refresh_layout_btn()
        self._animate_to(self._dock_geometry(self._expanded), from_edge=False)
        self._footer_flash(f"Drawer: {self._layout}")

    def toggle_auto_dismiss(self) -> None:
        self._auto_dismiss = not self._auto_dismiss
        self._settings0 = config._update_settings(
            "auto_dismiss", self._auto_dismiss
        )
        self._refresh_pin_btn()
        self._footer_flash(
            "Auto-hide on app switch: on"
            if self._auto_dismiss
            else "Drawer pinned open"
        )

    def _submit_refine_search(self) -> None:
        query = (self.refine_bar.text() or "").strip()
        if not query:
            return
        self._ocr = query
        self.text.setText(query)
        self.copy_btn.setEnabled(True)
        self.status.setText(f"Google Search: {query[:48]}")
        url = lens.google_text_search_url(query)
        if self.web is not None:
            self._ensure_visual()
            self.web_status.setText("Searching Google…")
            self.web_status.setVisible(True)
            self.web.load(QUrl(url))
        else:
            QDesktopServices.openUrl(QUrl(url))

    def changeEvent(self, e):
        super().changeEvent(e)
        if (
            e is not None
            and e.type() == QEvent.Type.ActivationChange
            and getattr(self, "_auto_dismiss", True)
            and self.isVisible()
            and not getattr(self, "_closing", False)
            and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
        ):
            # Delay briefly so opening a context menu or history dropdown
            # inside the panel does not falsely trigger auto-dismiss.
            QTimer.singleShot(120, self._maybe_auto_dismiss)

    def _maybe_auto_dismiss(self) -> None:
        if (
            not getattr(self, "_auto_dismiss", True)
            or not self.isVisible()
            or getattr(self, "_closing", False)
        ):
            return
        if (
            QApplication.activeWindow() is None
            and QApplication.activePopupWidget() is None
        ):
            self.minimize()

    def show_results(self):
        """Kick off the search (instant text search or Lens crop) and slide open."""
        if getattr(self, "_started", False):
            return
        self._started = True
        target = self._dock_geometry(self._expanded)
        self._animate_to(target, from_edge=True)
        if self._query_text:
            self.shimmer.stop()
            self.shimmer.hide()
            self._ocr = self._query_text
            self.text.setText(self._query_text)
            self.copy_btn.setEnabled(True)
            self.status.setText("Selected text")
            if self._autocopy:
                QApplication.clipboard().setText(self._query_text)
            if self.web is not None:
                self._ensure_visual()
                self.web_status.setText("Searching Google…")
                self.web_status.setVisible(True)
                self.web.load(QUrl(lens.google_text_search_url(self._query_text)))
        else:
            self.worker = lens.LensWorker(
                self.shot_path, self.region, self._translate_to, self._poly
            )
            self.worker.done.connect(self.on_result)
            self.worker.failed.connect(self.on_error)
            self.worker.partial.connect(self._on_partial)
            lens._ACTIVE_WORKERS.add(self.worker)
            self.worker.finished.connect(
                lambda w=self.worker: lens._ACTIVE_WORKERS.discard(w)
            )
            self.worker.start()
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def minimize(self):
        if getattr(self, "_closing", False) or not self.isVisible():
            return
        if getattr(self, "_tray_available", True) is False:
            self._destroying = True
            self.close()
            return
        self._save_geometry()
        self.hide()
        self.minimized.emit()
        if config.logg:
            config.logg.info("panel minimized")

    def restore(self):
        if self._closing:
            return
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _apply_mask(self):
        self.setMask(rounded_mask(self.width(), self.height(), 14))

    def _cfg_path(self):
        return os.path.join(config._config_dir(), "geometry.json")

    def _restore_geometry(self):
        try:
            with open(self._cfg_path()) as fh:
                g = json.load(fh)
        except Exception:  # noqa: BLE001
            return
        if not isinstance(g, dict):
            return
        w, h = config.clamp_panel_size(
            g.get("w", config.PANEL_W), g.get("h", config.PANEL_H)
        )
        self.resize(w, h)
        x = config._safe_int(g.get("x"), None)
        y = config._safe_int(g.get("y"), None)
        if x is not None and y is not None:
            self.move(x, y)
            self._restored_pos = True

    def _save_geometry(self):
        try:
            config._write_json_atomic(
                self._cfg_path(),
                {
                    "w": self.width(),
                    "h": self.height(),
                    "x": self.x(),
                    "y": self.y(),
                },
            )
        except Exception:  # noqa: BLE001
            pass

    def _place_shimmer(self):
        sh = getattr(self, "shimmer", None)
        if sh is None:
            return
        w = max(160, min(self.width() - 40, 300))
        h = max(96, min(self.height() - 200, 132))
        sh.setGeometry(20, 60, w, h)

    def resizeEvent(self, e):
        grip = getattr(self, "grip", None)
        if grip is not None:
            grip.move(
                self.width() - grip.width() - 4,
                self.height() - grip.height() - 4,
            )
            grip.raise_()
        self._place_shimmer()
        self._apply_mask()
        self._fit_bottom_bar()
        self._fit_header()
        timer = getattr(self, "_geom_timer", None)
        if timer is not None:
            timer.start()
        super().resizeEvent(e)

    def _fit_header(self):
        """Drop the title text before the header runs out of room."""
        title = getattr(self, "title", None)
        head_row = getattr(self, "_head_row", None)
        if title is None or head_row is None:
            return
        gap = head_row.spacing()
        outer = self.layout()
        margins = (
            outer.contentsMargins().left() + outer.contentsMargins().right()
            if outer is not None
            else 0
        )
        glyphs = (
            self.new_btn,
            self.back_btn,
            self.fwd_btn,
            self.home_btn,
            self.hist_btn,
            self.reload_btn,
            self.min_btn,
            self.close_btn,
        )
        fixed = sum(g.maximumWidth() for g in glyphs)
        # 10 widgets in head_row (8 buttons + url_bar + title) => 9 gaps.
        slack = (
            self.width()
            - margins
            - fixed
            - gap * (len(glyphs) + 1)
            - self.url_bar.minimumWidth()
            - title.minimumWidth()
        )
        needed = title.fontMetrics().horizontalAdvance(self._title_text) + 8
        want = self._title_text if slack >= needed else ""
        if title.text() != want:
            title.setText(want)
            title.setToolTip(self._title_text if not want else "")

    def _fit_bottom_bar(self):
        """Move capture controls into the '»' menu until the bar fits."""
        if not hasattr(self, "_controls"):
            return

        layout = self.bottom.layout()
        gap = layout.spacing()

        def needed():
            items = 2
            total = (
                self.tab_text.sizeHint().width()
                + self.tab_visual.sizeHint().width()
            )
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
        screens = QGuiApplication.screens()
        if screens:
            g = QRect(screens[0].availableGeometry())
            for scr in screens[1:]:
                g = g.united(scr.availableGeometry())
        else:
            g = screenshot._virtual_desktop()

        def clamp_axis(v, lo, hi):
            return max(lo, min(v, max(lo, hi)))

        if getattr(self, "_restored_pos", False):
            x = clamp_axis(self.x(), g.left() + 8, g.right() - self.width() - 8)
            y = clamp_axis(
                self.y(), g.top() + 8, g.bottom() - self.height() - 8
            )
            self.move(x, y)
        else:
            x = min(g.right() - self.width() - 24, g.left() + g.width() // 2)
            y = min(g.bottom() - self.height() - 24, g.top() + g.height() // 3)
            self.move(max(g.left() + 24, x), max(g.top() + 24, y))

        self.show()
        self.raise_()

    @staticmethod
    def _load_preview(crop, pw, ph):
        try:
            from PyQt6.QtGui import QImageReader

            reader = QImageReader(crop)
            if reader.canRead():
                size = reader.size()
                if size.isValid():
                    fit = size.scaled(
                        pw * 2, ph * 2, Qt.AspectRatioMode.KeepAspectRatio
                    )
                    reader.setScaledSize(fit)
                return reader.read()
        except Exception:  # noqa: BLE001
            pass
        return QImage(crop)

    def _on_partial(self, r):
        if getattr(self, "_closing", False):
            return
        crop = r.get("_crop")
        if crop:
            self._crop = crop
        barcodes = r.get("_barcodes") or []
        if barcodes:
            self._barcodes = barcodes
        if r.get("_error"):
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
                    pw,
                    ph,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )

        ocr = lens._as_text(r.get("ocr_text")).strip()
        barcodes = r.get("_barcodes") or []
        self._barcodes = barcodes
        self._ocr = ocr

        parts = []
        for fmt, value in barcodes:
            label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
            parts.append(f"[{label}]  {value}")
        if ocr:
            parts.append(ocr)
        tr = lens._as_text(r.get("translated_text")).strip()
        self._translated = ""
        if tr and tr.casefold() != ocr.casefold():
            self._translated = tr
            parts.append(f"— translated —\n{tr}")

        self.text.setText("\n\n".join(parts) if parts else "No text found here.")
        status = (
            f"done · {lens._as_text(r.get('detected_language')).strip() or 'unknown'}"
        )
        if getattr(self, "_translate_to", None) and not tr:
            status += " · translation unavailable"
        self.status.setText(status)
        self.copy_btn.setEnabled(bool(self._copy_payload()))
        self._auto_copy()

        if self.stack.currentIndex() == 1:
            self._load_results()

    def on_error(self, msg):
        if getattr(self, "_closing", False) or not hasattr(self, "shimmer"):
            return
        self.shimmer.stop()
        self.shimmer.hide()
        self.status.setText("Lens request failed")
        parts = []
        for fmt, value in getattr(self, "_barcodes", None) or []:
            label = fmt.replace("BarcodeFormat.", "") if fmt else "code"
            parts.append(f"[{label}]  {value}")
        parts.append(msg)
        self.text.setText("\n\n".join(parts))
        self.copy_btn.setEnabled(bool(self._copy_payload()))
        # Only report failure on the Visual tab (and disable UA toggle) when
        # the crop itself never arrived; if cropping succeeded, the Visual tab
        # can still upload independently of chrome-lens-py's OCR request.
        if not self._crop_ready:
            if (
                getattr(self, "web", None) is not None
                and hasattr(self, "web_status")
            ):
                self.web_status.setText("Lens request failed")
            self.ua_btn.setEnabled(False)
        if config.logg:
            config.logg.error("lens request failed: %s", msg)

    def _copy_payload(self):
        return lens._result_payload(
            getattr(self, "_barcodes", None),
            getattr(self, "_ocr", ""),
            getattr(self, "_translated", ""),
            labelled=False,
        )

    def _footer_flash(self, message):
        self._footer_token = getattr(self, "_footer_token", 0) + 1
        token = self._footer_token
        self.footer.setText(message)

        def restore():
            if getattr(self, "_footer_token", None) == token:
                self.footer.setText(
                    getattr(
                        self,
                        "_footer_default",
                        "Esc minimize · drag title · corner resize",
                    )
                )

        QTimer.singleShot(4000, restore)

    def copy_text(self):
        payload = self._copy_payload()
        if not payload:
            self._footer_flash("Nothing to copy")
            return
        QApplication.clipboard().setText(payload)
        self._footer_flash("Copied to clipboard")

    def _auto_copy(self):
        if not getattr(self, "_autocopy", False):
            return
        payload = self._copy_payload()
        if not payload:
            return
        QApplication.clipboard().setText(payload)
        self._footer_flash("Copied to clipboard automatically")
        if config.logg:
            config.logg.info("auto-copied %d characters", len(payload))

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
        order = ["lasso", "ellipse", "circle", "rect", "corner"]
        if self._mode not in order:
            self._mode = order[0]
        self._mode = order[(order.index(self._mode) + 1) % len(order)]
        self._settings0 = config._update_settings("mode", self._mode)
        self._refresh_mode_btn()
        self._footer_flash(f"Next selection: {self._mode}")

    def _refresh_scope_btn(self):
        names = {
            "select": "▣ select",
            "window": "▢ window",
            "screen": "▦ screen",
        }
        self.scope_btn.setText(names.get(self._scope, self._scope))

    def _refresh_autocopy_btn(self):
        self.autocopy_btn.setText("⧉ auto" if self._autocopy else "⧉")

    def toggle_autocopy(self):
        self._autocopy = not self._autocopy
        self._settings0 = config._update_settings("autocopy", self._autocopy)
        self._refresh_autocopy_btn()
        self._footer_flash("Auto-copy " + ("on" if self._autocopy else "off"))

    def _refresh_snap_btn(self):
        self.snap_btn.setText("◎ tap" if self._snap else "○ tap")

    def toggle_snap(self):
        self._snap = not self._snap
        self._settings0 = config._update_settings("snap", self._snap)
        self._refresh_snap_btn()
        self._footer_flash("Tap assist " + ("on" if self._snap else "off"))

    def cycle_scope(self):
        if self._scope not in config.CAPTURE_SCOPES:
            self._scope = config.CAPTURE_SCOPES[0]
        self._scope = config.CAPTURE_SCOPES[
            (config.CAPTURE_SCOPES.index(self._scope) + 1)
            % len(config.CAPTURE_SCOPES)
        ]
        self._settings0 = config._update_settings("scope", self._scope)
        self._refresh_scope_btn()
        self._footer_flash(f"Next capture: {self._scope}")

    def toggle_ua(self):
        if self.web is None:
            return
        self._ua_mode = "desktop" if self._ua_mode == "mobile" else "mobile"
        self._settings0 = config._update_settings("ua", self._ua_mode)

        self.ua_btn.setText(f"UA: {self._ua_mode}")
        self.web.page().profile().setHttpUserAgent(
            config.UA_PRESETS[self._ua_mode]
        )

        self._load_results(force=True)

    def _on_web_loaded(self, ok):
        if self.web is None:
            return
        self.web_status.setText("Google Lens results" if ok else "load failed")
        self.web_status.setVisible(not ok)
        if not ok:
            self._uploaded_crop = None
        self._nav_state()

    def _ensure_visual(self):
        stack = getattr(self, "stack", None)
        if stack is not None and stack.currentIndex() != 1:
            self._set_tab(1)

    def _url_go(self):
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
        if config.logg:
            config.logg.info("url bar: navigating to %s", QUrl(text).host())
        self.web.load(QUrl(text))

    def _url_revert(self):
        if self.web is None or getattr(self, "_pending_url", None):
            return
        u = self.web.url().toString()
        if u and u != "about:blank":
            self.url_bar.setText(u)
            self.url_bar.setCursorPosition(0)

    def _sync_url(self, url=None):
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
                if getattr(self, "_uploaded_crop", None):
                    self._load_results(force=True)
        except Exception as exc:  # noqa: BLE001
            if config.logg:
                config.logg.debug("nav %s failed: %s", action, exc)

    def _nav_state(self):
        if self.web is None:
            return
        hist = self.web.history()
        self.back_btn.setEnabled(hist.canGoBack())
        self.fwd_btn.setEnabled(hist.canGoForward())
        self.home_btn.setEnabled(bool(getattr(self, "_uploaded_crop", None)))
        self.reload_btn.setEnabled(True)
        self.hist_btn.setEnabled(True)
        self._fill_history_menu()

    def _fill_history_menu(self):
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
        except Exception as exc:  # noqa: BLE001
            if config.logg:
                config.logg.debug("history unavailable: %s", exc)
            entries = []
        if not entries:
            empty = menu.addAction("No history yet")
            empty.setEnabled(False)
            return
        current = None
        try:
            item = hist.currentItem()
            current = item.url().toString() if item is not None else None
        except Exception:  # noqa: BLE001
            current = None
        for title, url in reversed(entries[-25:]):
            action = menu.addAction(
                ("› " if url == current else "") + title[:70]
            )
            action.setToolTip(url)
            action.triggered.connect(
                lambda _checked=False, u=url: self._nav_go(u)
            )

    def _nav_go(self, url):
        if self.web is not None and url:
            self.web.load(QUrl(url))

    def _web_menu(self, pos):
        if self.web is None or config.QWebEnginePage is None:
            return
        page = self.web.page()
        menu = QMenu(self.web)
        act = page.triggerAction

        def add(action, label, enabled=True):
            item = menu.addAction(label)
            item.setEnabled(enabled)
            item.triggered.connect(lambda _c=False, a=action: act(a))

        wa = config.QWebEnginePage.WebAction
        add(wa.Back, "Back", self.back_btn.isEnabled())
        add(wa.Forward, "Forward", self.fwd_btn.isEnabled())
        add(wa.Reload, "Reload", self.reload_btn.isEnabled())
        menu.addSeparator()
        current_url = self.web.url()
        browser_item = menu.addAction("Open page in browser")
        browser_item.setEnabled(current_url.scheme() in ("http", "https"))
        browser_item.triggered.connect(
            lambda _c=False, u=current_url: QDesktopServices.openUrl(u)
        )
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
        self.tab_visual.setChecked(True)
        self.stack.setCurrentIndex(1)
        self._on_tab(1)

    def _set_tab(self, idx: int):
        self._tab = idx
        self._settings0 = config._update_settings("tab", idx)
        if idx == 1:
            self._select_visual()
        else:
            self.stack.setCurrentIndex(0)

    def _on_tab(self, idx):
        if idx == 1 and self.web is not None:
            self._load_results()

    @property
    def _crop_ready(self):
        c = getattr(self, "_crop", None)
        return bool(c) and c != self.shot_path and os.path.exists(c)

    def _load_results(self, force=False):
        if self.web is None:
            return
        if not self._crop_ready:
            self.web_status.setText("Waiting for the selection…")
            if config.logg:
                config.logg.debug(
                    "visual tab requested before the crop exists; "
                    "not uploading the full screenshot"
                )
            return
        if getattr(self, "_uploaded_crop", None) == self._crop and not force:
            return
        try:
            page = lens._upload_page(self._crop)
        except Exception as exc:  # noqa: BLE001
            self.web_status.setText("Could not prepare the Lens upload")
            self.web_status.setVisible(True)
            if config.logg:
                config.logg.error("upload page failed: %s", exc)
            return
        upload_pages = getattr(self, "_upload_pages", None)
        if upload_pages is not None:
            upload_pages.append(page)
        self._uploaded_crop = self._crop
        self.web_status.setText("Contacting Google Lens...")
        self.web_status.setVisible(True)
        if config.logg:
            config.logg.info("uploading selection: %s", self._crop)
        self.web.load(QUrl.fromLocalFile(page))

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.minimize()
            e.accept()
            return
        super().keyPressEvent(e)

    def _copy_selected_text(self):
        selected = self.text.selectedText()
        if selected:
            QApplication.clipboard().setText(selected)

    def _select_all_text(self):
        self.text.setSelection(0, len(self.text.text()))

    def _teardown(self, wait_worker=False):
        if getattr(self, "_torn_down", False):
            return
        self._torn_down = True
        self._closing = True
        if hasattr(self, "shimmer"):
            self.shimmer.stop()
        w = getattr(self, "worker", None)
        if w is not None:
            for sig, slot in (
                (w.done, self.on_result),
                (w.failed, self.on_error),
                (w.partial, self._on_partial),
            ):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            if wait_worker and w.isRunning():
                w.wait(1500)
        self.worker = None
        for up in getattr(self, "_upload_pages", ()):
            config._remove_tmp_file(up)
        if hasattr(self, "_upload_pages"):
            self._upload_pages.clear()
        tab = getattr(self, "_tab", None)
        if tab is not None:
            self._settings0 = config._update_settings("tab", tab)
        self._save_geometry()
        self.finished.emit()

    def closeEvent(self, e):
        if not getattr(self, "_destroying", False):
            e.ignore()
            self.minimize()
            return
        self._teardown(wait_worker=True)
        super().closeEvent(e)
