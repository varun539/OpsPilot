"""Tenant scope for offline evaluation.

Evaluation runs over fixture or temporary ChromaDB corpora that contain no
production knowledge, so they use an explicit evaluation tenant and an open
isolation gate. Production assembly never imports this module.
"""

from __future__ import annotations

from backend.app.auth.models import TenantContext

EVALUATION_TENANT = TenantContext(
    tenant_id="evaluation", actor_subject="offline-evaluation"
)

__all__ = ["EVALUATION_TENANT"]
