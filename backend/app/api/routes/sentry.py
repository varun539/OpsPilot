"""Sentry webhook ingestion endpoint.

``POST /api/v1/integrations/sentry/webhook`` receives Sentry webhook
deliveries. Sentry cannot use OpsPilot's normal OIDC bearer token, so the
endpoint authenticates deliveries with the official Sentry webhook signature
(HMAC-SHA256 over the raw request body) instead.

Tenant ownership is resolved exclusively from trusted server-side
configuration; nothing in the request body or headers selects a tenant.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from backend.app.api.dependencies import get_incident_service
from backend.app.incidents import IncidentService
from backend.app.integrations.sentry.config import SentryIntegrationConfig
from backend.app.integrations.sentry.service import SentryReceiver

router = APIRouter(prefix="/integrations/sentry", tags=["sentry"])


def _build_receiver(service: IncidentService) -> SentryReceiver:
    config = SentryIntegrationConfig.from_env()
    return SentryReceiver(service=service, config=config)


@router.post(
    "/webhook",
    summary="Receive a Sentry webhook delivery",
)
async def sentry_webhook(
    request: Request,
    service: IncidentService = Depends(get_incident_service),
) -> Any:
    receiver = _build_receiver(service)
    body = await request.body()
    status_code, result = receiver.receive(
        body=body,
        headers=request.headers,
        request_id=getattr(request.state, "request_id", None),
    )
    return JSONResponse(status_code=status_code, content=result)
