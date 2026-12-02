"""Authenticated MCP identity and authorization adapters.

This module bridges the MCP SDK's authenticated transport to OpsPilot's
canonical JWT verification and tenant/role policy. Identity is read from the
SDK-supported auth context for the current request; Authorization headers are
never parsed here, no tenant identity is stored globally, and no tenant
ContextVar is used as a repository authorization substitute.

Every tool invocation resolves its own identity from the SDK context. The
contextvar the SDK sets is task-local, so concurrent calls for different
tenants cannot overwrite each other, and invocation cleanup releases the
request-scoped context.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier

from backend.app.auth.dependencies import has_minimum_role, tenant_context_from_principal
from backend.app.auth.exceptions import (
    AuthConfigurationError,
    InvalidTokenError,
    TenantContextError,
)
from backend.app.auth.jwt import JWTVerifier
from backend.app.auth.models import Principal, TenantContext
from backend.app.mcp_server.exceptions import MCPToolError

logger = logging.getLogger("opspilot.mcp.auth")

# Private claim namespace used to carry the already-validated principal from
# the SDK token verifier to the tool invocation.
_PRINCIPAL_CLAIM = "opspilot_principal"

AUTHENTICATION_REQUIRED = "authentication required"
INSUFFICIENT_PERMISSIONS = "insufficient permissions"
TENANT_CONTEXT_REQUIRED = "tenant context required"


@dataclass(frozen=True)
class MCPAuthContext:
    """Request-local authenticated identity for one MCP invocation."""

    principal: Principal
    tenant: TenantContext | None


class JWTTokenVerifierAdapter(TokenVerifier):
    """SDK ``TokenVerifier`` adapter over the canonical ``JWTVerifier``.

    The existing verifier remains the single JWT implementation: it enforces
    signature, expiry, not-before, issuer, audience, required claims, role
    normalization and tenant claim validation. This adapter only maps the
    validated ``Principal`` into the SDK result and annotates the token's
    principal components so SDK session ownership distinguishes tenants.
    """

    def __init__(
        self,
        jwt_verifier: JWTVerifier,
        *,
        resource_server_url: str | None = None,
    ) -> None:
        self._jwt_verifier = jwt_verifier
        self._resource_server_url = resource_server_url

    @property
    def jwt_verifier(self) -> JWTVerifier:
        return self._jwt_verifier

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            principal = self._jwt_verifier.verify(token)
        except (InvalidTokenError, AuthConfigurationError) as exc:
            # Only the exception type is logged: never the token or its claims.
            logger.info("MCP token verification failed: %s", type(exc).__name__)
            return None
        except Exception:
            logger.exception("MCP token verification failed")
            return None

        tenant_id = principal.tenant_id
        subject = principal.subject
        # Tenant is part of the SDK's principal components so two tenants that
        # share a subject value still own distinct sessions.
        client_id = f"{tenant_id}:{subject}" if tenant_id else subject
        claims: dict[str, Any] = {
            _PRINCIPAL_CLAIM: {
                "subject": subject,
                "roles": list(principal.roles),
                "scopes": list(principal.scopes),
                "tenant_id": tenant_id,
            },
            "iss": self._jwt_verifier.settings.issuer,
        }
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=list(principal.scopes),
            expires_at=None,
            resource=self._resource_server_url,
            subject=subject,
            claims=claims,
        )


def _principal_from_access_token(token: AccessToken) -> Principal:
    """Rebuild the validated Principal from the SDK token. Never re-verifies."""
    claims = token.claims or {}
    raw = claims.get(_PRINCIPAL_CLAIM)
    if not isinstance(raw, dict):
        raise MCPToolError(AUTHENTICATION_REQUIRED)
    subject = raw.get("subject")
    if not isinstance(subject, str) or not subject:
        raise MCPToolError(AUTHENTICATION_REQUIRED)
    roles = raw.get("roles")
    scopes = raw.get("scopes")
    tenant_id = raw.get("tenant_id")
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        raise MCPToolError(AUTHENTICATION_REQUIRED)
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise MCPToolError(AUTHENTICATION_REQUIRED)
    if tenant_id is not None and not isinstance(tenant_id, str):
        raise MCPToolError(AUTHENTICATION_REQUIRED)
    return Principal(
        subject=subject,
        roles=list(roles),
        scopes=list(scopes),
        tenant_id=tenant_id,
    )


def get_mcp_auth_context(*, allow_unauthenticated: bool = False) -> MCPAuthContext | None:
    """Resolve request-local MCP identity from the SDK auth context.

    ``None`` is returned only when unauthenticated use is explicitly allowed by
    the transport policy (local STDIO development). Authenticated transports
    fail closed: the SDK middleware rejects the request before it reaches a
    tool, and this check is the second boundary inside the tool.
    """
    token = get_access_token()
    if token is None:
        if allow_unauthenticated:
            return None
        raise MCPToolError(AUTHENTICATION_REQUIRED)
    principal = _principal_from_access_token(token)

    tenant: TenantContext | None = None
    if principal.tenant_id is not None:
        try:
            tenant = tenant_context_from_principal(principal)
        except TenantContextError:
            # A malformed claim was already rejected during verification. Keep
            # the principal for safe attribution, but tenant-owned tools fail.
            tenant = None
    return MCPAuthContext(principal=principal, tenant=tenant)


def require_mcp_role(
    minimum_role: str,
    *,
    allow_unauthenticated: bool = False,
) -> MCPAuthContext | None:
    """Require a verified principal with ``minimum_role`` or fail closed."""
    context = get_mcp_auth_context(allow_unauthenticated=allow_unauthenticated)
    if context is None:
        return None
    if not has_minimum_role(context.principal.roles, minimum_role):
        raise MCPToolError(INSUFFICIENT_PERMISSIONS)
    return context


def require_mcp_tenant(*, minimum_role: str | None = None) -> TenantContext:
    """Require a verified principal and its valid tenant context.

    There is no unauthenticated path and no fallback tenant: a STDIO invocation
    without an authenticated identity fails exactly like a token without a
    tenant claim.
    """
    context = get_mcp_auth_context(allow_unauthenticated=False)
    if context is None or context.tenant is None:
        raise MCPToolError(TENANT_CONTEXT_REQUIRED)
    if minimum_role is not None and not has_minimum_role(
        context.principal.roles, minimum_role
    ):
        raise MCPToolError(INSUFFICIENT_PERMISSIONS)
    return context.tenant
