#!/usr/bin/env python
"""Compatibility wrapper for the Phase 26.2 tenant-ownership migration.

The canonical invocation is::

    python -m backend.app.storage.migrations --db-path /path/to/app.sqlite

This script adds no logic and no alternate defaults. It delegates directly to
``backend.app.storage.migrations.main`` so there is exactly one migration
implementation and one set of safety checks.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.storage.migrations import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
