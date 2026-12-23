#!/usr/bin/env python3
"""Runs from a checkout with nothing to install: the one dependency is a pure-Python wheel in vendor/."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), *map(str, (ROOT / "vendor").glob("stellarica_copilot-*.whl"))]

from companion.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
