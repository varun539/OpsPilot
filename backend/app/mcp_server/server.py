"""Standalone OpsPilot MCP server.

Two transports are supported and the choice is always explicit:

- ``stdio`` (default): local process isolation, no network surface.
- ``streamable-http``: authenticated, stateful StreamableHTTP for remote
  clients. It refuses to start unless the deployment provides validated JWT
  resource-server configuration and a private bind address.

Tenant identity never lives on the server object or in a process global. The
SDK's authenticated request context is the only source, read per invocation.
"""

from __future__ import annotations

import logging
import sys

from mcp.server.auth.provider import TokenVerifier
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    TransportSecuritySettings,
)

from backend.app.auth.config import AuthSettings, validate_runtime_configuration
from backend.app.auth.jwt import JWTVerifier
from backend.app.mcp_server.auth import JWTTokenVerifierAdapter
from backend.app.mcp_server.config import MCPTransportConfig, transport_config_from_env
from backend.app.mcp_server.dependencies import MCPDependencies, create_dependencies
from backend.app.mcp_server.tools import register_tools

logger = logging.getLogger("opspilot.mcp")

_SERVER_DESCRIPTION = "Controlled OpsPilot diagnostic, retrieval, and incident tools."
_SERVER_INSTRUCTIONS = (
    "Use these tools to run deterministic diagnostics and to read or create "
    "incidents, tickets, and investigations through controlled service "
    "operations. Incident data is always scoped to the authenticated tenant."
)


def create_server(
    deps: MCPDependencies | None = None,
    *,
    transport_config: MCPTransportConfig | None = None,
    auth_settings: AuthSettings | None = None,
    jwt_verifier: JWTVerifier | None = None,
    token_verifier: TokenVerifier | None = None,
) -> MCPServer:
    """Create and configure the OpsPilot MCP server for the selected transport."""
    config = transport_config if transport_config is not None else transport_config_from_env()
    if deps is None:
        deps = create_dependencies(transport_mode=config.transport)
    # The server is the single source of truth for transport policy, so tool
    # authorization can never be looser than the transport actually served.
    deps.transport_mode = config.transport

    auth_kwargs = {}
    if config.is_remote:
        settings = auth_settings if auth_settings is not None else AuthSettings()
        validate_runtime_configuration(settings)
        config.validate(settings)
        verifier = token_verifier
        if verifier is None:
            canonical_verifier = jwt_verifier or JWTVerifier(settings)
            verifier = JWTTokenVerifierAdapter(
                canonical_verifier,
                resource_server_url=config.resource_server_url,
            )
        auth_kwargs = {
            "auth": config.sdk_auth_settings(settings),
            "token_verifier": verifier,
        }

    server = MCPServer(
        name="opspilot",
        title="OpsPilot MCP Server",
        description=_SERVER_DESCRIPTION,
        instructions=_SERVER_INSTRUCTIONS,
        log_level="WARNING",
        **auth_kwargs,
    )
    register_tools(server, deps)
    return server


def create_streamable_http_app(server: MCPServer, config: MCPTransportConfig):
    """Build the stateful StreamableHTTP ASGI app for ``server``.

    Statefulness is required: tenant-owned operations need a session that is
    bound to the credential that created it, which stateless mode cannot
    provide.
    """
    if not config.is_remote:
        raise RuntimeError("StreamableHTTP app requires the streamable-http transport")
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=config.resolved_allowed_hosts(),
        allowed_origins=config.resolved_allowed_origins(),
    )
    return server.streamable_http_app(
        streamable_http_path=config.path,
        json_response=config.json_response,
        stateless_http=False,
        max_request_body_size=DEFAULT_MAX_REQUEST_BODY_SIZE,
        session_idle_timeout=config.session_idle_timeout,
        max_sessions=config.max_sessions,
        transport_security=transport_security,
        host=config.host,
    )


def main() -> None:
    """Run the MCP server over the configured transport."""
    # Keep application logs on stderr so stdout remains protocol-safe.
    logging.basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = transport_config_from_env()
    if config.is_remote:
        # Validation happens before any socket is bound or session is created.
        settings = AuthSettings()
        validate_runtime_configuration(settings)
        config.validate(settings)
        deps = create_dependencies(transport_mode=config.transport)
        server = create_server(
            deps, transport_config=config, auth_settings=settings
        )
        app = create_streamable_http_app(server, config)
        logger.warning(
            "OpsPilot MCP StreamableHTTP listening on %s:%s%s",
            config.host,
            config.port,
            config.path,
        )
        import uvicorn

        # TLS is terminated by the deployment's trusted termination layer; this
        # process only ever binds an internal/private interface.
        uvicorn.run(app, host=config.host, port=config.port, log_level="warning")
        return

    server = create_server(transport_config=config)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
