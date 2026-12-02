"""Tenant retrieval settings endpoints.

Secure per-tenant retrieval configuration API.
All endpoints require authenticated tenant context.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from backend.app.api.dependencies import require_admin, require_viewer
from backend.app.api.schemas import RetrievalSettingsResponse, RetrievalSettingsUpdateRequest
from backend.app.auth.dependencies import get_tenant_context
from backend.app.auth.models import TenantContext
from backend.app.retrieval_scope import PRODUCTION_ISOLATION_GATE
from backend.app.tenant_registry import (
    TenantRegistry,
    TenantReadinessGate,
    evaluate_tenant_readiness,
)
from backend.app.incidents.database import app_db_path
from backend.app.tenant_retrieval_settings import get_tenant_retrieval_settings_service

router = APIRouter(tags=["tenant-retrieval"])


def _get_db_path(request: Request) -> Path:
    """Get the database path from app state."""
    db_path = getattr(request.app.state, "db_path", None)
    if db_path is None:
        db_path = app_db_path()
    if not db_path:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database not configured")
    return Path(db_path)


def get_settings_service(request: Request) -> Any:
    """Get the tenant retrieval settings service from app state or create one."""
    service = getattr(request.app.state, "tenant_retrieval_settings_service", None)
    if service is None:
        service = get_tenant_retrieval_settings_service(_get_db_path(request))
        request.app.state.tenant_retrieval_settings_service = service
    return service


def get_tenant_registry(request: Request) -> TenantRegistry:
    """Get the tenant registry from app state or create one."""
    registry = getattr(request.app.state, "tenant_registry", None)
    if registry is None:
        registry = TenantRegistry(_get_db_path(request))
        request.app.state.tenant_registry = registry
    return registry


def get_vector_store(request: Request) -> Any:
    """Get the vector store from app state for readiness checks."""
    return getattr(request.app.state, "vector_store", None)


@router.get(
    "/tenant/retrieval-settings",
    response_model=RetrievalSettingsResponse,
    summary="Get the authenticated tenant's retrieval settings and readiness",
)
def get_retrieval_settings(
    request: Request,
    principal: Any = Depends(require_viewer),
    tenant: TenantContext = Depends(get_tenant_context),
    settings_service: Any = Depends(get_settings_service),
    registry: TenantRegistry = Depends(get_tenant_registry),
    store: Any = Depends(get_vector_store),
) -> RetrievalSettingsResponse:
    """Return the retrieval settings for the authenticated tenant.

    Requires viewer role or higher. Returns only the authenticated tenant's settings.
    Does not accept a tenant ID from URL, query string, or request body.
    """
    settings = settings_service.get_settings(tenant, registry=registry)

    # Evaluate full readiness including tenant lifecycle and indexed knowledge
    readiness = evaluate_tenant_readiness(
        tenant,
        registry=registry,
        store=store,
        gate_open=PRODUCTION_ISOLATION_GATE.enabled,
        settings_service=settings_service,
    )

    return RetrievalSettingsResponse(
        tenant_id=settings.tenant_id,
        retrieval_enabled=settings.retrieval_enabled,
        updated_at=settings.updated_at,
        updated_by=settings.updated_by,
        tenant_status=readiness.status,
        tenant_active=readiness.active,
        has_indexed_knowledge=readiness.record_count > 0,
        retrieval_ready=readiness.ready,
        retrieval_reason=readiness.reason,
        global_kill_switch_open=PRODUCTION_ISOLATION_GATE.enabled,
    )


@router.patch(
    "/tenant/retrieval-settings",
    response_model=RetrievalSettingsResponse,
    summary="Update the authenticated tenant's retrieval settings",
)
def update_retrieval_settings(
    request: Request,
    body: RetrievalSettingsUpdateRequest,
    principal: Any = Depends(require_admin),
    tenant: TenantContext = Depends(get_tenant_context),
    settings_service: Any = Depends(get_settings_service),
    registry: TenantRegistry = Depends(get_tenant_registry),
    store: Any = Depends(get_vector_store),
) -> RetrievalSettingsResponse:
    """Update the retrieval setting for the authenticated tenant.

    Requires admin role. Accepts only the retrieval_enabled boolean.
    Rejects tenant_id in the request body (enforced by schema extra='forbid').
    Updates only the current authenticated tenant's settings.
    Does not allow tenant settings to modify the global production kill switch.
    """
    # Update the setting
    settings = settings_service.update_settings(
        tenant=tenant,
        retrieval_enabled=body.retrieval_enabled,
        actor_subject=tenant.actor_subject,
        registry=registry,
    )

    # Return updated settings with full readiness evaluation
    readiness = evaluate_tenant_readiness(
        tenant,
        registry=registry,
        store=store,
        gate_open=PRODUCTION_ISOLATION_GATE.enabled,
        settings_service=settings_service,
    )

    return RetrievalSettingsResponse(
        tenant_id=settings.tenant_id,
        retrieval_enabled=settings.retrieval_enabled,
        updated_at=settings.updated_at,
        updated_by=settings.updated_by,
        tenant_status=readiness.status,
        tenant_active=readiness.active,
        has_indexed_knowledge=readiness.record_count > 0,
        retrieval_ready=readiness.ready,
        retrieval_reason=readiness.reason,
        global_kill_switch_open=PRODUCTION_ISOLATION_GATE.enabled,
    )