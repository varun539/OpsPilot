#!/usr/bin/env python
"""Compatibility wrapper for the Phase 26.2 tenant-ownership migration.

The canonical invocation is::

    python -m backend.app.storage.migrations --db-path /path/to/app.sqlite

This script exists only for operators who already have it in runbooks. It adds
no logic: it delegates directly to ``backend.app.storage.migrations.main``.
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
