"""Allow launching kcircle via ``python -m kcircle``."""

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
