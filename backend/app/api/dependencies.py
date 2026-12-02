"""API dependencies for services and authentication.

Tenant resolution has exactly one implementation, in
:mod:`backend.app.auth.dependencies`. It is re-exported here so route modules
keep a stable import path while every route, test override and direct caller
resolves the same dependency function object.
"""

from __future__ import annotations

from fastapi import Request

from backend.app.auth.dependencies import (
    get_current_principal,
    require_admin,
    require_operator,
    require_tenant,
    require_viewer,
)
from backend.app.incidents import IncidentService

__all__ = [
    "get_incident_service",
    "get_current_principal",
    "require_viewer",
    "require_operator",
    "require_admin",
    "require_tenant",
]


def get_incident_service(request: Request) -> IncidentService:
    return request.app.state.incident_service
