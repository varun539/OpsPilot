"""API exception handling and error responses."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.app.api.middleware import sanitize_request_id
from backend.app.auth.exceptions import AuthConfigurationError, InvalidTokenError
from backend.app.incidents.exceptions import (
    DatabaseWriteError,
    DuplicateRecordError,
    ImmutableFieldError,
    IncidentError,
    IncidentNotFoundError,
    InvalidInputError,
    InvalidStateTransitionError,
    InvestigationNotFoundError,
    MissingTenantContextError,
    TenantBoundaryError,
    TenantSchemaNotReadyError,
    TicketNotFoundError,
    UnknownTenantError,
)
from backend.app.orchestration.exceptions import (
    AIServiceUnavailableError,
    InvestigationResumeError,
    InvestigationStartError,
    OrchestrationError,
)


def _request_id(request: Request) -> str:
    existing = getattr(request.state, "request_id", None)
    if existing:
        return sanitize_request_id(existing)
    value = sanitize_request_id(request.headers.get("X-Request-ID"))
    request.state.request_id = value
    return value


def _error_response(
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content={
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
            }
        },
    )


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        request_id = _request_id(request)
        code = "http_error"
        if exc.status_code == 401:
            code = "unauthorized"
        elif exc.status_code == 403:
            code = "forbidden"
        elif exc.status_code == 404:
            code = "not_found"
        elif exc.status_code == 429:
            code = "rate_limited"
        # Preserve protocol headers such as Retry-After for 429 responses.
        return _error_response(
            exc.status_code, code, str(exc.detail), request_id, headers=exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = _request_id(request)
        return _error_response(422, "validation_error", "request validation failed", request_id)

    @app.exception_handler(IncidentNotFoundError)
    async def incident_not_found_handler(
        request: Request, exc: IncidentNotFoundError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(404, "not_found", "record not found", rid)

    @app.exception_handler(TicketNotFoundError)
    async def ticket_not_found_handler(request: Request, exc: TicketNotFoundError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(404, "not_found", "record not found", rid)

    @app.exception_handler(InvestigationNotFoundError)
    async def investigation_not_found_handler(
        request: Request, exc: InvestigationNotFoundError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(404, "not_found", "record not found", rid)

    @app.exception_handler(InvalidInputError)
    async def invalid_input_handler(request: Request, exc: InvalidInputError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(400, "invalid_input", str(exc), rid)

    @app.exception_handler(InvalidStateTransitionError)
    async def invalid_transition_handler(
        request: Request, exc: InvalidStateTransitionError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(409, "conflict", str(exc), rid)

    @app.exception_handler(DuplicateRecordError)
    async def duplicate_handler(request: Request, exc: DuplicateRecordError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(409, "conflict", "duplicate record", rid)

    @app.exception_handler(UnknownTenantError)
    async def unknown_tenant_handler(request: Request, exc: UnknownTenantError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(403, "forbidden", "tenant not provisioned", rid)

    @app.exception_handler(TenantBoundaryError)
    async def tenant_boundary_handler(request: Request, exc: TenantBoundaryError) -> JSONResponse:
        # A cross-tenant reference is indistinguishable from a missing record.
        rid = _request_id(request)
        return _error_response(404, "not_found", "record not found", rid)

    @app.exception_handler(ImmutableFieldError)
    async def immutable_field_handler(request: Request, exc: ImmutableFieldError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(409, "conflict", "conflict", rid)

    @app.exception_handler(TenantSchemaNotReadyError)
    async def tenant_schema_not_ready_handler(
        request: Request, exc: TenantSchemaNotReadyError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(503, "service_unavailable", "service temporarily unavailable", rid)

    @app.exception_handler(MissingTenantContextError)
    async def missing_tenant_context_handler(
        request: Request, exc: MissingTenantContextError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(500, "internal_error", "internal server error", rid)

    @app.exception_handler(DatabaseWriteError)
    async def database_write_handler(request: Request, exc: DatabaseWriteError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(500, "internal_error", "internal server error", rid)

    @app.exception_handler(IncidentError)
    async def incident_error_handler(request: Request, exc: IncidentError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(400, "incident_error", "incident operation failed", rid)

    @app.exception_handler(InvestigationStartError)
    async def investigation_start_handler(
        request: Request, exc: InvestigationStartError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(502, "investigation_failed", str(exc), rid)

    @app.exception_handler(AIServiceUnavailableError)
    async def ai_unavailable_handler(
        request: Request, exc: AIServiceUnavailableError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(503, "ai_unavailable", str(exc), rid)

    @app.exception_handler(InvestigationResumeError)
    async def investigation_resume_handler(
        request: Request, exc: InvestigationResumeError
    ) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(502, "resume_failed", str(exc), rid)

    @app.exception_handler(OrchestrationError)
    async def orchestration_handler(request: Request, exc: OrchestrationError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(500, "orchestration_error", "investigation failed", rid)

    @app.exception_handler(AuthConfigurationError)
    async def auth_config_handler(request: Request, exc: AuthConfigurationError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(401, "unauthorized", "authentication not configured", rid)

    @app.exception_handler(InvalidTokenError)
    async def invalid_token_handler(request: Request, exc: InvalidTokenError) -> JSONResponse:
        rid = _request_id(request)
        return _error_response(401, "unauthorized", "invalid or expired token", rid)

    @app.exception_handler(Exception)
    async def unexpected_handler(request: Request, exc: Exception) -> JSONResponse:
        # Preserve diagnostics in server logs; avoid stack trace to client.
        rid = _request_id(request)
        return _error_response(500, "internal_error", "internal server error", rid)
