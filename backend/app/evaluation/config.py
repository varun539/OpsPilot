"""Explicit tenant configuration for offline evaluation runs.

Evaluation writes are owned by a dedicated synthetic tenant that the harness
provisions itself in its throwaway migrated database. The tenant is never a
global application default and is never used by the API, the MCP server or any
request path; it exists only so benchmark data has a well-formed owner.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from backend.app.auth.models import TenantContext
from backend.app.auth.tenant import is_valid_tenant_id

EVALUATION_TENANT_ENV = "OPSPILOT_EVALUATION_TENANT_ID"

# Documented evaluation-owned identifier. Override it with
# OPSPILOT_EVALUATION_TENANT_ID when an environment needs a different owner.
DEFAULT_EVALUATION_TENANT_ID = "evaluation"

EVALUATION_ACTOR_SUBJECT = "evaluation-harness"


@dataclass(frozen=True)
class EvaluationSettings:
    """Tenant identity used only by evaluation-owned writes."""

    tenant_id: str = field(
        default_factory=lambda: (
            os.getenv(EVALUATION_TENANT_ENV, "").strip() or DEFAULT_EVALUATION_TENANT_ID
        )
    )

    def tenant_context(self) -> TenantContext:
        """Return the trusted context for evaluation writes, or fail closed."""
        if not is_valid_tenant_id(self.tenant_id):
            raise ValueError("evaluation tenant id is invalid")
        return TenantContext(
            tenant_id=self.tenant_id, actor_subject=EVALUATION_ACTOR_SUBJECT
        )


def get_evaluation_settings() -> EvaluationSettings:
    return EvaluationSettings()
