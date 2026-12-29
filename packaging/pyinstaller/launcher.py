"""PyInstaller entry point.

PyInstaller runs its entry script as a top-level ``__main__`` with no
parent package, so ``src/kcircle/__main__.py`` (relative import) cannot
be used directly. This launcher uses an absolute import instead.
"""

import sys

from kcircle.app import main

if __name__ == "__main__":
    sys.exit(main())
