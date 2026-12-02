"""Transport and runtime configuration for the OpsPilot MCP server.

Transport selection is explicit. Local STDIO stays the default so existing
client configuration keeps working; the authenticated remote transport
(StreamableHTTP, stateful) must be selected on purpose and refuses to start
unless the deployment supplies valid authentication configuration.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlparse

from mcp.server.auth.settings import AuthSettings as SDKAuthSettings

from backend.app.auth.config import AuthSettings

TRANSPORTS = ("stdio", "streamable-http")

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_ANY_ADDRESS_HOSTS = {"0.0.0.0", "::", ""}


def _split(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _is_loopback_host(host: str) -> bool:
    host = (host or "").strip().lower()
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


def _is_private_host(host: str) -> bool:
    """Whether ``host`` names a loopback or RFC1918/ULA internal interface."""
    host = (host or "").strip().lower()
    if not host:
        return False
    if _is_loopback_host(host):
        return True
    if host.startswith("10.") or host.startswith("192.168."):
        return True
    if host.startswith("172."):
        parts = host.split(".")
        if len(parts) >= 2 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return True
    # IPv6 unique local addresses (fc00::/7).
    return host.startswith("fc") or host.startswith("fd")


@dataclass(frozen=True)
class MCPTransportConfig:
    """Explicit transport configuration for the standalone MCP server."""

    transport: str = field(
        default_factory=lambda: os.getenv("OPSPILOT_MCP_TRANSPORT", "stdio").strip().lower()
    )
    host: str = field(default_factory=lambda: os.getenv("OPSPILOT_MCP_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("OPSPILOT_MCP_PORT", "8000")))
    path: str = field(default_factory=lambda: os.getenv("OPSPILOT_MCP_PATH", "/mcp"))
    resource_server_url: str | None = field(
        default_factory=lambda: os.getenv("OPSPILOT_MCP_RESOURCE_SERVER_URL") or None
    )
    allowed_hosts: tuple[str, ...] = field(
        default_factory=lambda: _split(os.getenv("OPSPILOT_MCP_ALLOWED_HOSTS"))
    )
    allowed_origins: tuple[str, ...] = field(
        default_factory=lambda: _split(os.getenv("OPSPILOT_MCP_ALLOWED_ORIGINS"))
    )
    json_response: bool = field(
        default_factory=lambda: os.getenv("OPSPILOT_MCP_JSON_RESPONSE", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    session_idle_timeout: float | None = 1800.0
    max_sessions: int | None = 10_000

    @property
    def is_remote(self) -> bool:
        return self.transport == "streamable-http"

    def configuration_errors(self, auth_settings: AuthSettings) -> list[str]:
        """Return startup-blocking problems. Never includes secret values."""
        errors: list[str] = []
        if self.transport not in TRANSPORTS:
            errors.append(
                "OPSPILOT_MCP_TRANSPORT must be one of " + ", ".join(TRANSPORTS)
            )
            return errors

        if not self.is_remote:
            return errors

        if not (1 <= int(self.port) <= 65535):
            errors.append("OPSPILOT_MCP_PORT must be between 1 and 65535")
        if not self.path.startswith("/") or any(
            character in self.path for character in ("?", "#", " ", "\t")
        ):
            errors.append("OPSPILOT_MCP_PATH must be an absolute path without a query or fragment")
        host = (self.host or "").strip().lower()
        if host in _ANY_ADDRESS_HOSTS:
            errors.append(
                "OPSPILOT_MCP_HOST must name a private or loopback interface, not a wildcard bind"
            )
        elif not _is_private_host(host):
            errors.append("OPSPILOT_MCP_HOST must be a loopback or private interface")

        if not auth_settings.production_configured():
            errors.append(
                "StreamableHTTP MCP requires OPSPILOT_AUTH_ISSUER, "
                "OPSPILOT_AUTH_AUDIENCE and OPSPILOT_AUTH_JWKS_URL"
            )
        if not self.resource_server_url:
            errors.append("StreamableHTTP MCP requires OPSPILOT_MCP_RESOURCE_SERVER_URL")
        else:
            parsed = urlparse(self.resource_server_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                errors.append("OPSPILOT_MCP_RESOURCE_SERVER_URL must be an absolute http(s) URL")
            elif parsed.scheme != "https" and not _is_loopback_host(
                (parsed.hostname or "").lower()
            ):
                errors.append(
                    "OPSPILOT_MCP_RESOURCE_SERVER_URL must use https outside loopback"
                )
        return errors

    def validate(self, auth_settings: AuthSettings) -> None:
        errors = self.configuration_errors(auth_settings)
        if errors:
            raise RuntimeError(
                "invalid OpsPilot MCP configuration: " + "; ".join(errors)
            )

    def sdk_auth_settings(self, auth_settings: AuthSettings) -> SDKAuthSettings:
        """Build the SDK resource-server settings from validated app settings."""
        if self.configuration_errors(auth_settings):
            raise RuntimeError("invalid OpsPilot MCP configuration")
        return SDKAuthSettings(
            issuer_url=auth_settings.issuer,
            resource_server_url=self.resource_server_url,
            required_scopes=None,
            # The canonical JWT verifier already enforces the audience, so the
            # SDK must not apply a second, different resource check.
            validate_token_resource=False,
        )

    def resolved_allowed_hosts(self) -> list[str]:
        if self.allowed_hosts:
            return list(self.allowed_hosts)
        return [
            f"{self.host}:{self.port}",
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
            "[::1]:*",
        ]

    def resolved_allowed_origins(self) -> list[str]:
        if self.allowed_origins:
            return list(self.allowed_origins)
        return [
            f"http://{self.host}:{self.port}",
            f"https://{self.host}:{self.port}",
        ]


def transport_config_from_env(
    environ: Mapping[str, str] | None = None,
) -> MCPTransportConfig:
    """Read transport configuration from the process environment."""
    source = os.environ if environ is None else environ
    return MCPTransportConfig(
        transport=(source.get("OPSPILOT_MCP_TRANSPORT") or "stdio").strip().lower(),
        host=source.get("OPSPILOT_MCP_HOST") or "127.0.0.1",
        port=int(source.get("OPSPILOT_MCP_PORT") or "8000"),
        path=source.get("OPSPILOT_MCP_PATH") or "/mcp",
        resource_server_url=source.get("OPSPILOT_MCP_RESOURCE_SERVER_URL") or None,
        allowed_hosts=_split(source.get("OPSPILOT_MCP_ALLOWED_HOSTS")),
        allowed_origins=_split(source.get("OPSPILOT_MCP_ALLOWED_ORIGINS")),
        json_response=(source.get("OPSPILOT_MCP_JSON_RESPONSE") or "").strip().lower()
        in {"1", "true", "yes", "on"},
    )
