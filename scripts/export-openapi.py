#!/usr/bin/env python3
"""Export the OpsPilot FastAPI OpenAPI schema for frontend type generation."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

project_root = Path(__file__).resolve().parents[1]
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))


def main() -> None:
    from backend.app.main import create_app

    output = project_root / "frontend" / "openapi.json"
    # OpenAPI schema generation only needs route definitions; it does not
    # require the orchestration service or a migrated tenant registry.  Use a
    # temporary database path so the script never touches the production
    # application database, and defer service construction to the lifespan
    # handler to avoid fail-closed tenant registry validation at import time.
    with tempfile.TemporaryDirectory() as d:
        tmp_db = str(Path(d) / "app.sqlite")
        app = create_app(db_path=tmp_db, orchestration_service=None)
        schema = app.openapi()
    output.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
