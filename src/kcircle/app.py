"""Application lifecycle, tray integration, single-instance IPC, and main()."""

import os
import signal
import sys
import time

from PyQt6.QtCore import QSharedMemory, Qt, QTimer
from PyQt6.QtGui import (
    QCursor,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPixmap,
    QShortcut,
)
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from . import config, detect, ipc, lens, offline_ocr, overlay, panel, screenshot


def _tray_icon() -> QIcon:
    """App icon for the tray, if we can find one.

    Prefers the installed themed icon so the tray entry looks like everything
    else in the panel, and falls back to the bundled copy in the repo or
    installed shared-data directory.
    """
    themed = QIcon.fromTheme("kcircle")
    if not themed.isNull():
        return themed
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        here,
        os.path.dirname(os.path.dirname(here)),
        os.path.join(sys.prefix, "share", "icons", "hicolor", "scalable", "apps"),
        os.path.dirname(os.path.abspath(sys.executable)),
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, meipass)
    for directory in candidates:
        for name in ("kcircle.svg", "kcircle.png"):
            path = os.path.join(directory, name)
            if os.path.exists(path):
                return QIcon(path)
    return QIcon()


def main():
    args = sys.argv[1:]
    if "--probe-webengine" in args:
        sys.exit(config._run_webengine_probe_entrypoint())
    if "--version" in args or "-V" in args:
        print(f"kcircle {config.__version__}")
        return 0
    if "--list-backends" in args:
        backends = screenshot.detect_capture_backends()
        print("Available capture backends:", ", ".join(backends) or "(none)")
        ocr_engines = offline_ocr.detect_offline_ocr_engines()
        print(
            "Available offline OCR engines:",
            ", ".join(ocr_engines) or "(none)",
        )
        return 0
    if "--help" in args or "-h" in args:
        print(
            f"kcircle {config.__version__} — Circle to Search "
            "(Linux, macOS, Windows)\n"
            "Usage: kcircle [--version] [--list-backends] [--help]\n"
            "Env: KCIRCLE_TRANSLATE=<lang>, "
            "KCIRCLE_CAPTURE_BACKEND=<backend>,\n"
            "     KCIRCLE_CAPTURE_CMD='<cmd> {out}', KCIRCLE_LOG=<level|path>"
        )
        return 0

    if (
        sys.platform.startswith("linux")
        and not os.environ.get("QT_QPA_PLATFORM")
        and os.environ.get("WAYLAND_DISPLAY")
    ):
        os.environ["QT_QPA_PLATFORM"] = "wayland;xcb"
    config.logg = config.setup_logging()
    _translate_raw = (os.environ.get("KCIRCLE_TRANSLATE") or "").strip().lower()
    translate_to = _translate_raw.replace("_", "-") or None

    uid = ipc._user_id()
    _ipc_name = f"kcircle-ipc-{uid}"
    _shm_key = f"kcircle-{uid}-single-instance"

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

    _shm = QSharedMemory(_shm_key)
    _deadline = time.monotonic() + 3.0
    _claimed = False
    while time.monotonic() < _deadline:
        if _try_handoff("kcircle-single-instance", "kcircle-ipc") or _try_handoff(
            _shm_key, _ipc_name
        ):
            sys.exit(0)
        if _shm.create(1):
            _claimed = True
            break
        time.sleep(0.05)
    if not _claimed:
        if _try_handoff(_shm_key, _ipc_name):
            sys.exit(0)
        config.logg.error("could not claim the single-instance marker")
        sys.exit(1)
    ipc._start_relay_socket()

    config.logg.info(
        "kcircle start (translate=%s, webengine=%s, setting keys=%s)",
        translate_to or "off",
        config.HAVE_WEBENGINE,
        sorted(config.load_settings().keys()),
    )

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    state = {"panel": None, "overlays": []}

    def restore_panel(*_):
        """Restore the one resident session without starting another capture."""
        overlays = state.get("overlays") or []
        if overlays:
            for ov in overlays:
                ov.raise_()
                ov.activateWindow()
            return
        cur_panel = state["panel"]
        if cur_panel is None or cur_panel._closing:
            return
        cur_panel.restore()

    tray = QSystemTrayIcon(_tray_icon(), app)
    tray.setToolTip("Circle to Search — click to search, right-click for more")
    tray_menu = QMenu()
    tray_menu.addAction("Restore panel", restore_panel)
    tray_menu.addAction("New search", lambda: begin_capture())
    tray_menu.addSeparator()

    def quit_app():
        state["quitting"] = True
        cur_panel = state["panel"]
        if cur_panel is not None:
            cur_panel._destroying = True
        app.quit()

    tray_menu.addAction("Quit", quit_app)
    tray.setContextMenu(tray_menu)

    def on_tray_activated(reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            begin_capture()

    tray.activated.connect(on_tray_activated)
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray.show()
    else:
        if config.logg:
            config.logg.info(
                "no system tray: a minimized panel cannot be restored"
            )

    def begin_capture():
        old_overlays = state.get("overlays") or []
        if old_overlays:
            state["overlays"] = []
            for old_ov in old_overlays:
                old_ov.close()
            if config.logg:
                config.logg.info(
                    "restarting the active selection from a relaunch"
                )
        cur_panel = state["panel"]
        if cur_panel is not None:
            cur_panel.hide()
        scope = config.load_settings().get("scope", "select")
        if scope not in config.CAPTURE_SCOPES:
            scope = "select"
        screens = QGuiApplication.screens()
        legacy = os.environ.get("KCIRCLE_ALLOW_MIXED_DPI") == "1"
        per_screen = scope == "select" and len(screens) > 1 and not legacy
        overlays = []
        if per_screen:
            for scr in screens:
                ov = overlay.SelectionOverlay()
                g = scr.geometry()
                ov.setGeometry(g)
                if os.environ.get("KCIRCLE_NO_SIZE_LOCK") != "1":
                    ov.setFixedSize(g.width(), g.height())
                handle = ov.windowHandle()
                if handle is not None:
                    handle.setScreen(scr)
                overlays.append(ov)
        else:
            overlays = [overlay.SelectionOverlay()]
        state["overlays"] = overlays
        shot = None

        def close_overlays():
            if state.get("overlays") is overlays:
                state["overlays"] = []
            for o in overlays:
                o.close()

        def on_capture_failed(message):
            if state.get("overlays") is not overlays:
                return
            close_overlays()
            config.logg.error("capture failed: %s", message)
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.showMessage(
                    "Circle to Search",
                    "Capture failed; still running in the tray",
                    QSystemTrayIcon.MessageIcon.Warning,
                    3000,
                )

        def _focus():
            if state.get("overlays") is not overlays or not overlays:
                return
            visible = [o for o in overlays if o.isVisible()]
            if not visible:
                return
            for o in visible:
                o.raise_()
                o.activateWindow()
                o.update()
            cursor_screen = QGuiApplication.screenAt(QCursor.pos())
            primary = next(
                (o for o in visible if o.screen() is cursor_screen), visible[0]
            )
            primary.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

        def on_captured(shot_path):
            if state.get("overlays") is not overlays:
                return
            nonlocal shot
            shot = shot_path
            config.logg.info("captured scope=%s -> %s", scope, shot_path)
            if scope != "select":
                close_overlays()
                show_panel(shot_path, (0.0, 0.0, 1.0, 1.0), None)
                return
            pix = QPixmap(shot_path)
            if pix.isNull() or pix.width() <= 0 or pix.height() <= 0:
                on_capture_failed("captured image could not be decoded")
                return
            if per_screen:
                slices = screenshot._compute_screen_slices(
                    screens, pix.width(), pix.height()
                )
                if slices is None:
                    reason = (
                        screenshot._mixed_scale_reason(screens)
                        or "capture size does not match the display layout"
                    )
                    on_capture_failed(
                        f"unsupported display layout: {reason}. "
                        "Set KCIRCLE_ALLOW_MIXED_DPI=1 to try the legacy "
                        "single-overlay mapping (selections may be "
                        "misaligned)."
                    )
                    return
                for idx, (ov, sl) in enumerate(
                    zip(overlays, slices, strict=True)
                ):
                    if not ov.set_shot(
                        shot_path, scan=(idx == 0), slice_dev=sl
                    ):
                        on_capture_failed(
                            "captured image does not match the screen "
                            "geometry"
                        )
                        return
                # Fan out the single full-desktop object & OCR scans to all outputs.
                shared_scanner = getattr(overlays[0], "_scanner", None)
                if shared_scanner is not None:
                    for ov in overlays[1:]:
                        ov.attach_scanner(shared_scanner)
                shared_ocr = getattr(overlays[0], "_ocr_worker", None)
                if shared_ocr is not None:
                    for ov in overlays[1:]:
                        ov.attach_ocr_worker(shared_ocr)
            elif not overlays[0].set_shot(shot_path, scan=True):
                on_capture_failed(
                    "captured image does not match the screen geometry"
                )
                return
            for ov in overlays:
                if (
                    os.environ.get("KCIRCLE_NO_FULLSCREEN") != "1"
                    and sys.platform not in ("darwin", "win32")
                ):
                    ov.show()
                    ov.showFullScreen()
                else:
                    ov.show()
                ov.raise_()
                ov.activateWindow()
            cursor_screen = QGuiApplication.screenAt(QCursor.pos())
            primary = next(
                (o for o in overlays if o.screen() is cursor_screen),
                overlays[0],
            )
            primary.setFocus()
            QTimer.singleShot(0, _focus)
            QTimer.singleShot(180, _focus)
            if config.logg:
                for ov in overlays:
                    scr = ov.screen()
                    config.logg.info(
                        "overlay shown: %dx%d at %d,%d state=%s "
                        "screen=%s avail=%s",
                        ov.width(),
                        ov.height(),
                        ov.x(),
                        ov.y(),
                        ov.windowState(),
                        scr.geometry() if scr else None,
                        scr.availableGeometry() if scr else None,
                    )

        def show_panel(shot_path, region, poly, query_text=None):
            if config.HAVE_WEBENGINE and config._webengine_verdict() is not True:
                config.logg.warning(
                    "QtWebEngine is installed but crashes on this system "
                    "(likely a PyQt6/Qt patch mismatch). Disabling the "
                    "Visual matches tab; OCR and translation still work."
                )
                config.HAVE_WEBENGINE = False
            old = state["panel"]
            if old is not None:
                old_worker = getattr(old, "worker", None)
                was_running = old_worker is not None and old_worker.isRunning()
                old._destroying = True
                old._teardown()
                if not was_running:
                    config._remove_tmp_file(getattr(old, "_crop", None))
                    config._remove_tmp_file(getattr(old, "shot_path", None))
                old.deleteLater()
            new = panel.ResultsPanel(
                shot_path, region, translate_to, poly, query_text=query_text
            )
            new._tray_available = QSystemTrayIcon.isSystemTrayAvailable()
            new.newCapture.connect(begin_capture)

            def on_minimized():
                if QSystemTrayIcon.isSystemTrayAvailable():
                    tray.showMessage(
                        "Circle to Search",
                        "Minimized - click the tray icon to restore",
                        QSystemTrayIcon.MessageIcon.Information,
                        3000,
                    )

            def on_finished(p=new):
                if state.get("panel") is p:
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
            config.logg.info(
                "picked region=%.3f,%.3f-%.3f,%.3f poly=%s",
                *region,
                f"{len(poly)}pts" if poly else "none",
            )
            show_panel(shot, region, poly)

        def on_text_selected(text, region):
            if shot is None:
                return
            close_overlays()
            config.logg.info("overlay text selected (%d chars)", len(text))
            show_panel(shot, region, None, query_text=text)

        def on_copy_only(selection):
            if shot is None:
                return
            close_overlays()
            region, poly = selection
            config.logg.info(
                "copy-only region=%.3f,%.3f-%.3f,%.3f poly=%s",
                *region,
                f"{len(poly)}pts" if poly else "none",
            )
            worker = lens.LensWorker(shot, region, translate_to, poly)
            lens._ACTIVE_WORKERS.add(worker)
            worker.done.connect(lambda r: on_copied(r, worker))
            worker.failed.connect(lambda m: on_copy_failed(m, worker))
            worker.partial.connect(lambda r: on_copy_partial(r, worker))
            worker.finished.connect(
                lambda: lens._ACTIVE_WORKERS.discard(worker)
            )
            worker.start()

        def _cleanup_copy_files(worker, r=None):
            config._remove_tmp_file(getattr(worker, "shot_path", None))
            config._remove_tmp_file(
                (r or {}).get("_crop") or getattr(worker, "_crop_path", None)
            )

        def on_copy_partial(r, worker):
            if not r.get("_error") or getattr(worker, "_partial_copied", False):
                return
            payload = lens._result_payload(
                r.get("_barcodes"), "", "", labelled=True, sep="\n"
            )
            if not payload:
                return
            worker._partial_copied = True
            QApplication.clipboard().setText(payload)
            config.logg.info(
                "copy-only: decoded code copied despite search failure (%s)",
                r.get("_error"),
            )
            notify("Copied code", payload[:120].replace("\n", " "))
            _cleanup_copy_files(worker, r)

        def on_copied(r, worker):
            payload = lens._result_payload(
                r.get("_barcodes"),
                r.get("ocr_text"),
                r.get("translated_text"),
                labelled=True,
                sep="\n",
            )
            _cleanup_copy_files(worker, r)
            if not payload:
                notify("No text found", "Nothing readable in that selection.")
                return
            QApplication.clipboard().setText(payload)
            config.logg.info(
                "copy-only: %d characters to the clipboard", len(payload)
            )
            notify(
                f"Copied {len(payload)} characters",
                payload[:120].replace("\n", " "),
            )

        def on_copy_failed(message, worker):
            _cleanup_copy_files(worker)
            if getattr(worker, "_partial_copied", False):
                return
            config.logg.error("copy-only failed: %s", message)
            notify("Copy failed", str(message)[:160])

        def notify(title, body):
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.showMessage(
                    "Circle to Search",
                    f"{title}\n{body}",
                    QSystemTrayIcon.MessageIcon.Information,
                    2500,
                )
            else:
                config.logg.info("copy-only: %s - %s", title, body)

        def on_cancel():
            if state.get("overlays") is not overlays:
                return
            state["overlays"] = []
            config.logg.info("cancelled by user")
            for o in overlays:
                o.close()
            if QSystemTrayIcon.isSystemTrayAvailable():
                tray.show()
            return

        for ov in overlays:
            ov.picked.connect(on_pick)
            ov.textSelected.connect(on_text_selected)
            ov.copyOnly.connect(on_copy_only)
            ov.cancelled.connect(on_cancel)
            ov.hide()
            esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), ov)
            esc.setContext(Qt.ShortcutContext.ApplicationShortcut)
            esc.activated.connect(on_cancel)
            ov._esc_shortcut = esc

        capture_worker = screenshot.CaptureWorker(scope)
        capture_worker.captured.connect(on_captured)
        capture_worker.failed.connect(on_capture_failed)
        detect._SCANNERS.add(capture_worker)
        capture_worker.finished.connect(
            lambda: detect._SCANNERS.discard(capture_worker)
        )
        capture_worker.start()

    def _poll_relaunch():
        if not ipc._RELAUNCH_REQUESTS.empty():
            ipc._RELAUNCH_REQUESTS.get_nowait()
            begin_capture()

    relay_timer = QTimer()
    relay_timer.setInterval(20)
    relay_timer.timeout.connect(_poll_relaunch)
    relay_timer.start()

    _srv = QLocalServer()
    _srv.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    _srv.removeServer(_ipc_name)
    if not _srv.listen(_ipc_name):
        config.logg.warning(
            "IPC server failed to listen on %s: %s",
            _ipc_name,
            _srv.errorString(),
        )

    def _ipc_data(conn):
        try:
            data = bytes(conn.readAll())
        except Exception:  # noqa: BLE001
            data = b""
        if b"new-search" in data:
            QTimer.singleShot(0, begin_capture)
        conn.disconnectFromServer()

    def _on_ipc():
        while _srv.hasPendingConnections():
            conn = _srv.nextPendingConnection()
            if conn is None:
                break
            conn.readyRead.connect(lambda c=conn: _ipc_data(c))
            conn.disconnected.connect(lambda c=conn: c.deleteLater())
            if conn.bytesAvailable():
                _ipc_data(conn)

    _srv.newConnection.connect(_on_ipc)

    def _on_signal(*_args):
        QTimer.singleShot(0, quit_app)

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass

    config._start_webengine_probe()
    QTimer.singleShot(60, begin_capture)
    sys.exit(app.exec())
