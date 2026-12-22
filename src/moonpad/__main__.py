"""Allow running `python -m moonpad`."""

import sys

from moonpad.cli import main

if __name__ == "__main__":
    sys.exit(main())
