# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for standalone Linux, macOS, and Windows kcircle binaries."""

import os
import sys
import tomllib

ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
with open(os.path.join(ROOT, "pyproject.toml"), "rb") as _fh:
    VERSION = tomllib.load(_fh)["project"]["version"]

datas = [
    (os.path.join(ROOT, "kcircle.svg"), "."),
]
if sys.platform.startswith("linux"):
    datas.append((os.path.join(ROOT, "kcircle.desktop"), "."))

hiddenimports = [
    "kcircle",
    "kcircle.app",
    "kcircle.config",
    "kcircle.detect",
    "kcircle.ipc",
    "kcircle.lens",
    "kcircle.overlay",
    "kcircle.panel",
    "kcircle.screenshot",
    "PyQt6.QtCore",
    "PyQt6.QtGui",
    "PyQt6.QtNetwork",
    "PyQt6.QtWidgets",
    "PyQt6.QtWebEngineCore",
    "PyQt6.QtWebEngineWidgets",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.ImageFilter",
    "PIL.ImageGrab",
    "chrome_lens_py",
]

a = Analysis(
    [os.path.join(ROOT, "packaging", "pyinstaller", "launcher.py")],
    pathex=[os.path.join(ROOT, "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "test"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="kcircle",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="kcircle",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="kcircle.app",
        bundle_identifier="io.github.athulkrishna2015.kcircle",
        info_plist={
            "CFBundleName": "kcircle",
            "CFBundleDisplayName": "Circle to Search",
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "LSUIElement": True,
            "NSHighResolutionCapable": True,
            "NSScreenCaptureUsageDescription": (
                "Circle to Search needs Screen Recording permission to capture "
                "your screen region for OCR and Google Lens search."
            ),
        },
    )
