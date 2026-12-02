"""Controlled MCP integration layer for OpsPilot."""

from __future__ import annotations

from .auth import (
    JWTTokenVerifierAdapter,
    MCPAuthContext,
    get_mcp_auth_context,
    require_mcp_role,
    require_mcp_tenant,
)
from .config import MCPTransportConfig, transport_config_from_env
from .dependencies import MCPDependencies, create_dependencies
from .server import create_server, create_streamable_http_app

__all__ = [
    "JWTTokenVerifierAdapter",
    "MCPAuthContext",
    "MCPDependencies",
    "MCPTransportConfig",
    "create_dependencies",
    "create_server",
    "create_streamable_http_app",
    "get_mcp_auth_context",
    "require_mcp_role",
    "require_mcp_tenant",
    "transport_config_from_env",
]
