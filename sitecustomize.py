"""Site customization for OpsPilot test runs.

Disables ChromaDB anonymized telemetry before any test module imports
chromadb.  ChromaDB 1.5.9 attempts network telemetry on import, which can
block indefinitely in sandboxed CI environments.  Setting
``ANONYMIZED_TELEMETRY=False`` before ``import chromadb`` avoids this.

This file is only on ``sys.path`` when running pytest from the repository
root (``pythonpath = ["."]`` in pyproject.toml).  It is not loaded by
production deployments, so production telemetry configuration is unaffected.
"""

import os

os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
