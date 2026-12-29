#!/usr/bin/env python3
"""Compatibility launcher for running kcircle directly from a git checkout.

The implementation lives in the ``kcircle`` package under ``src/kcircle/``.
This thin shim keeps ``./kcircle`` and ``uv run kcircle.py`` working without
requiring an editable install.
"""

from __future__ import annotations

import importlib
import os
import sys

_SRC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if os.path.isdir(_SRC_DIR):
    if _SRC_DIR in sys.path:
        sys.path.remove(_SRC_DIR)
    sys.path.insert(0, _SRC_DIR)

if __name__ == "__main__":
    from kcircle.app import main

    sys.exit(main())
else:
    # If imported from the repo root where "" precedes src/ on sys.path,
    # replace this shim module entry with the real kcircle package.
    sys.modules.pop(__name__, None)
    _pkg = importlib.import_module("kcircle")
    sys.modules[__name__] = _pkg
