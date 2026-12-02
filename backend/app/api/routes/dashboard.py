"""Read-only dashboard and approval-queue endpoints.

Every endpoint resolves the authenticated tenant context and reads through
tenant-scoped service methods. No route touches the repository directly and no
aggregate or listing is computed across tenants.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from backend.app.api.dependencies import get_incident_service, require_tenant, require_viewer
from backend.app.api.schemas import ApprovalQueueItem, DashboardStats
from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.incidents.models import Investigation

router = APIRouter(tags=["dashboard"])


@router.get(
    "/dashboard/stats",
    response_model=DashboardStats,
    summary="Retrieve aggregate incident, ticket, and investigation statistics",
)
def get_dashboard_stats(
    service: IncidentService = Depends(get_incident_service),
    principal: Any = Depends(require_viewer),
    tenant: TenantContext = Depends(require_tenant),
) -> DashboardStats:
    # Every KPI is aggregated after a tenant filter inside the service layer.
    return DashboardStats(**service.dashboard_stats(tenant=tenant))


@router.get(
    "/approvals",
    response_model=list[ApprovalQueueItem],
    summary="List approvals with incident and investigation context",
)
def list_approvals(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: IncidentService = Depends(get_incident_service),
    principal: Any = Depends(require_viewer),
    tenant: TenantContext = Depends(require_tenant),
) -> list[ApprovalQueueItem]:
    # The queue and both parent lookups are tenant-scoped in the service layer.
    items = service.approval_queue(
        tenant=tenant, status=status_filter, limit=limit, offset=offset
    )
    return [ApprovalQueueItem(**item) for item in items]


@router.get(
    "/investigations",
    response_model=list[Investigation],
    summary="List investigations across incidents",
)
def list_investigations(
    status_filter: str | None = Query(default=None, alias="status"),
    workflow_status: str | None = Query(default=None),
    incident_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    service: IncidentService = Depends(get_incident_service),
    principal: Any = Depends(require_viewer),
    tenant: TenantContext = Depends(require_tenant),
) -> list[Investigation]:
    # The investigation list is tenant-scoped at the repository layer.
    return service.list_all_investigations(
        tenant=tenant,
        limit=limit,
        offset=offset,
        status=status_filter,
        workflow_status=workflow_status,
        incident_id=incident_id,
    )
