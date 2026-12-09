"""Keycloak administration access boundary (release hardening, 29M.2.2).

The production template separates two Keycloak listeners:

* the public authentication hostname, which serves the ``opspilot`` realm OIDC
  surface only and denies every administration path unconditionally, and
* a private administration listener on container port 8444, published by
  Compose as ``127.0.0.1:8444:8444`` and reached through an SSH tunnel.

``KC_HOSTNAME_ADMIN`` is *not* an access control: Keycloak's own documentation
states that it does not restrict the administration REST API on the frontend
hostname. These tests therefore assert the reverse-proxy policy, the Compose
port bindings and - when Docker and the pinned ``caddy:2`` image are available -
the real routing behaviour of ``deploy/Caddyfile`` against a mock upstream.

The behavioural tests are opt-in because they start containers:

    OPSPILOT_RUN_KEYCLOAK_EDGE_TESTS=1 pytest tests/test_keycloak_admin_surface.py

They never contact a real Keycloak and never use a published port on a public
interface.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CADDYFILE = ROOT / "deploy" / "Caddyfile"
COMPOSE = ROOT / "compose.production.yaml"
ENV_TEMPLATE = ROOT / ".env.production.example"
DEPLOYMENT_DOC = ROOT / "docs" / "deployment.md"

ADMIN_PUBLICATION = "127.0.0.1:8444:8444"

PUBLIC_DENIED_PATHS = (
    "/admin",
    "/admin/",
    "/admin/master/console/",
    "/admin/realms/master/users",
    "/admin/realms/opspilot/users",
    "/realms/master",
    "/realms/master/",
    "/realms/master/protocol/openid-connect/token",
    "/resources/master/admin/keycloak.v2/js/app.js",
)

PUBLIC_ALLOWED_PATHS = (
    "/realms/opspilot/.well-known/openid-configuration",
    "/realms/opspilot/protocol/openid-connect/certs",
    "/realms/opspilot/protocol/openid-connect/auth?client_id=opspilot-frontend&response_type=code",
    "/.well-known/openid-configuration",
    "/resources/3pd0g/login/keycloak.v2/css/styles.css",
    "/robots.txt",
)


# ---------------------------------------------------------------------------
# Caddyfile helpers
# ---------------------------------------------------------------------------


def _top_level_blocks(text: str) -> list[tuple[str, str]]:
    """Split a Caddyfile into ``(address, body)`` top-level blocks."""
    blocks: list[tuple[str, str]] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.endswith("{") and not stripped.startswith("#"):
            address = stripped[:-1].strip()
            depth = 1
            body: list[str] = []
            index += 1
            while index < len(lines) and depth:
                line = lines[index]
                depth += line.count("{") - line.count("}")
                if depth > 0:
                    body.append(line)
                index += 1
            blocks.append((address, "\n".join(body)))
        else:
            index += 1
    return blocks


def _block(text: str, address: str) -> str:
    for candidate, body in _top_level_blocks(text):
        if candidate == address:
            return body
    raise AssertionError(f"no top-level block for site address {address!r}")


def _admin_block(text: str) -> tuple[str, str]:
    for candidate, body in _top_level_blocks(text):
        if candidate.endswith(":8444"):
            return candidate, body
    raise AssertionError("no private administration listener on port 8444")


def _directives(body: str) -> list[str]:
    """Return the directive lines of a block, comments and braces removed."""
    directives: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped == "}":
            continue
        directives.append(stripped)
    return directives


def _matcher_paths(body: str, matcher: str) -> tuple[str, ...]:
    match = re.search(rf"^\s*{re.escape(matcher)}\s+path\s+(.+)$", body, re.MULTILINE)
    assert match, f"matcher {matcher} has no path argument"
    return tuple(match.group(1).split())


def _caddyfile() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


def _compose() -> dict:
    yaml = pytest.importorskip("yaml", reason="PyYAML is required for Compose assertions")
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _env_template() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in ENV_TEMPLATE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


# ---------------------------------------------------------------------------
# Public listener policy
# ---------------------------------------------------------------------------


def test_public_listener_denies_administration_paths_before_proxying():
    body = _block(_caddyfile(), "{$OPSPILOT_AUTH_HOST}")

    denied = _matcher_paths(body, "@adminPaths")
    for required in (
        "/admin",
        "/admin/*",
        "/realms/master",
        "/realms/master/*",
        "/resources/master",
        "/resources/master/*",
    ):
        assert required in denied, f"public listener does not deny {required}"

    deny_index = body.index("respond @adminPaths")
    assert "404" in body[deny_index : deny_index + 80]
    proxy_index = body.index("reverse_proxy @oidcSurface")
    assert deny_index < proxy_index, "the admin deny rule must run before the OIDC allowlist"


def test_public_listener_is_a_default_deny_allowlist():
    body = _block(_caddyfile(), "{$OPSPILOT_AUTH_HOST}")

    assert set(_matcher_paths(body, "@oidcSurface")) == {
        "/realms/*",
        "/.well-known/*",
        "/resources/*",
        "/robots.txt",
    }
    # A terminal 404 after the only proxy rule means unnamed paths never reach
    # Keycloak, including any future administration endpoint.
    directives = _directives(body)
    assert directives[-1] == 'respond "Not Found" 404'
    assert any(directive.startswith("reverse_proxy @oidcSurface") for directive in directives)
    assert directives.index("reverse_proxy @oidcSurface keycloak:8080") == len(directives) - 2


def test_public_listener_does_not_use_a_source_ip_boundary():
    body = _block(_caddyfile(), "{$OPSPILOT_AUTH_HOST}")

    directives = _directives(body)
    assert not [line for line in directives if "remote_ip" in line], (
        "Docker published-port NAT rewrites the peer address, so remote_ip cannot "
        "be the administration boundary"
    )
    assert not [line for line in directives if "admin-auth" in line]


# ---------------------------------------------------------------------------
# Private listener
# ---------------------------------------------------------------------------


def test_private_listener_exists_and_keeps_the_full_admin_surface():
    address, body = _admin_block(_caddyfile())

    assert address == "{$OPSPILOT_AUTH_ADMIN_HOST}:8444"
    assert "tls internal" in body, "ACME cannot succeed for a loopback-only listener"
    assert "reverse_proxy keycloak:8080" in body
    # The console needs the admin REST API, the master realm login flow and the
    # theme resources, so this listener must not path-filter.
    directives = _directives(body)
    assert not [line for line in directives if line.startswith(("respond", "@"))]
    assert directives[-1] == "reverse_proxy keycloak:8080"


def test_private_listener_is_not_reachable_through_the_public_tls_port():
    text = _caddyfile()
    public_addresses = [address for address, _ in _top_level_blocks(text)]
    assert "8444" not in " ".join(public_addresses[1:]).replace(
        "{$OPSPILOT_AUTH_ADMIN_HOST}:8444", ""
    )

    adapted = _adapted_caddyfile()
    https_servers = [
        server
        for server in adapted["apps"]["http"]["servers"].values()
        if ":443" in server.get("listen", [])
    ]
    assert https_servers, "no :443 listener in the adapted configuration"
    hosts = json.dumps(https_servers)
    assert "admin-auth" not in hosts, "the admin hostname must not be served on :443"


def test_admin_listener_uses_an_internal_certificate_issuer():
    adapted = _adapted_caddyfile()
    policies = adapted["apps"]["tls"]["automation"]["policies"]

    admin = [policy for policy in policies if "admin-auth.example.com" in policy["subjects"]]
    assert admin, "no certificate policy for the administration hostname"
    assert [issuer["module"] for issuer in admin[0]["issuers"]] == ["internal"]
    assert ":8444" in json.dumps(
        [
            server.get("listen")
            for server in adapted["apps"]["http"]["servers"].values()
            if ":8444" in json.dumps(server.get("listen"))
        ]
    )


# ---------------------------------------------------------------------------
# Compose and network exposure
# ---------------------------------------------------------------------------


def test_admin_port_is_published_on_loopback_only():
    ports = _compose()["services"]["caddy"]["ports"]

    assert ADMIN_PUBLICATION in ports, "the admin listener must be published on 127.0.0.1"
    for published in ports:
        if "8444" in published:
            assert published.startswith("127.0.0.1:"), (
                f"{published} would expose the administration listener on a public interface"
            )


def test_caddy_is_the_only_service_publishing_ports():
    services = _compose()["services"]
    publishing = {name for name, service in services.items() if service.get("ports")}

    assert publishing == {"caddy"}, f"unexpected published ports: {sorted(publishing)}"
    assert set(services["caddy"]["ports"]) == {
        "80:80",
        "443:443",
        "443:443/udp",
        ADMIN_PUBLICATION,
    }


def test_keycloak_postgres_and_backend_are_not_published():
    services = _compose()["services"]

    assert "ports" not in services["keycloak"]
    assert services["keycloak"]["expose"] == ["8080"]
    assert "ports" not in services["postgres"]
    assert services["postgres"]["expose"] == ["5432"]
    assert "ports" not in services["backend"]
    assert services["backend"]["expose"] == ["8000"]


def test_management_port_9000_is_never_published_or_proxied():
    text = _caddyfile()
    compose_text = COMPOSE.read_text(encoding="utf-8")

    assert "9000" not in text, "the Keycloak management interface must not be proxied"
    assert "9000" not in compose_text.replace("management port 9000", "")
    assert "KC_HTTP_MANAGEMENT_PORT" not in compose_text


def test_keycloak_advertises_a_separate_admin_hostname():
    environment = _compose()["services"]["keycloak"]["environment"]

    assert environment["KC_HOSTNAME"] == "${OPSPILOT_PUBLIC_AUTH_URL:?set OPSPILOT_PUBLIC_AUTH_URL}"
    assert environment["KC_HOSTNAME_ADMIN"] == (
        "${OPSPILOT_PUBLIC_AUTH_ADMIN_URL:?set OPSPILOT_PUBLIC_AUTH_ADMIN_URL}"
    )
    # Hostname v2 ignores KC_HOSTNAME_STRICT when a full URL is configured.
    assert "KC_HOSTNAME_STRICT" not in environment
    assert environment["KC_PROXY_HEADERS"] == "xforwarded"


def test_admin_hostname_matches_the_published_port():
    values = _env_template()
    admin_url = values["OPSPILOT_PUBLIC_AUTH_ADMIN_URL"]

    assert admin_url == f"https://{values['OPSPILOT_AUTH_ADMIN_HOST']}:8444"
    assert values["OPSPILOT_PUBLIC_AUTH_URL"] == f"https://{values['OPSPILOT_AUTH_HOST']}"
    assert ":8444" not in values["OPSPILOT_PUBLIC_AUTH_URL"]
    assert _compose()["services"]["caddy"]["environment"]["OPSPILOT_AUTH_ADMIN_HOST"].startswith(
        "${OPSPILOT_AUTH_ADMIN_HOST"
    )


def test_public_issuer_and_jwks_url_are_unchanged():
    values = _env_template()
    issuer = values["OPSPILOT_AUTH_ISSUER"]

    assert issuer == f"{values['OPSPILOT_PUBLIC_AUTH_URL']}/realms/opspilot"
    assert values["OPSPILOT_AUTH_JWKS_URL"] == (
        f"{issuer}/protocol/openid-connect/certs"
    )
    assert ":8444" not in values["OPSPILOT_AUTH_JWKS_URL"]


def test_deployment_docs_describe_the_tunnel_and_the_hostname_limitation():
    doc = DEPLOYMENT_DOC.read_text(encoding="utf-8")

    assert "ssh -N -L 8444:127.0.0.1:8444" in doc
    assert "127.0.0.1:8444:8444" in doc
    assert "KC_HOSTNAME_ADMIN" in doc
    assert "does not" in doc and "access control" in doc


# ---------------------------------------------------------------------------
# Adapted Caddyfile (needs the pinned image; no containers are started)
# ---------------------------------------------------------------------------


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check, timeout=120
    )


def _image_available(image: str) -> bool:
    return _docker("image", "inspect", image, check=False).returncode == 0


def _docker_daemon_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    return _docker("info", check=False).returncode == 0


requires_docker = pytest.mark.skipif(
    not _docker_daemon_ok(),
    reason="docker daemon not available",
)


@pytest.fixture(scope="module")
def adapted_caddyfile() -> dict:
    if not _image_available("caddy:2"):
        pytest.skip("pinned caddy:2 image not available locally")
    return _adapt(_caddyfile())


def _adapted_caddyfile() -> dict:
    if not _docker_daemon_ok() or not _image_available("caddy:2"):
        pytest.skip("pinned caddy:2 image not available locally")
    return _adapt(_caddyfile())


def _adapt(caddyfile: str) -> dict:
    result = _docker(
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
        *_env_args(),
        "caddy:2",
        "caddy",
        "adapt",
        "--config",
        "/etc/caddy/Caddyfile",
        "--adapter",
        "caddyfile",
    )
    return json.loads(result.stdout)


def _env_args(domain: str = "example.com") -> list[str]:
    args: list[str] = []
    for key, value in {
        "OPSPILOT_API_HOST": f"api.{domain}",
        "OPSPILOT_AUTH_HOST": f"auth.{domain}",
        "OPSPILOT_AUTH_ADMIN_HOST": f"admin-auth.{domain}",
        "OPSPILOT_ACME_EMAIL": "ops@example.com",
    }.items():
        args += ["-e", f"{key}={value}"]
    return args


def test_caddyfile_validates_with_the_pinned_image():
    if not _docker_daemon_ok() or not _image_available("caddy:2"):
        pytest.skip("pinned caddy:2 image not available locally")

    result = _docker(
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
        *_env_args(),
        "caddy:2",
        "caddy",
        "validate",
        "--config",
        "/etc/caddy/Caddyfile",
        "--adapter",
        "caddyfile",
    )
    assert "Valid configuration" in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# Behavioural routing tests against a mock Keycloak upstream
# ---------------------------------------------------------------------------

RUN_EDGE = os.environ.get("OPSPILOT_RUN_KEYCLOAK_EDGE_TESTS") == "1"

needs_containers = pytest.mark.skipif(
    not RUN_EDGE,
    reason="set OPSPILOT_RUN_KEYCLOAK_EDGE_TESTS=1 to start the Caddy test stack",
)
needs_images = pytest.mark.skipif(
    not (_docker_daemon_ok() and _image_available("caddy:2") and _image_available("nginx:alpine")),
    reason="caddy:2 and nginx:alpine images are required",
)

MOCK_UPSTREAM_CONF = """
server {
    listen 8080;
    server_name _;
    default_type text/plain;
    add_header X-Mock-Upstream "keycloak" always;
    add_header X-Mock-Upstream-Host $host always;
    add_header X-Mock-Upstream-Uri $request_uri always;
    return 200 "KEYCLOAK-UPSTREAM";
}
"""

ADMIN_HOST = "admin-auth.localhost"
AUTH_HOST = "auth.localhost"
API_HOST = "api.localhost"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _request(port: int, sni: str, host_header: str, path: str) -> tuple[int, dict[str, str], str]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection(("127.0.0.1", port), timeout=10)
    with context.wrap_socket(raw, server_hostname=sni) as conn:
        conn.sendall(
            f"GET {path} HTTP/1.0\r\nHost: {host_header}\r\nConnection: close\r\n\r\n".encode()
        )
        payload = b""
        while chunk := conn.recv(65536):
            payload += chunk
    head, _, body = payload.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers[name.decode().lower()] = value.strip().decode()
    return status, headers, body.decode("utf-8", "replace")


class _EdgeStack:
    def __init__(self) -> None:
        suffix = uuid.uuid4().hex[:8]
        self.network = f"opspilot-edge-test-{suffix}"
        self.https_port = _free_port()
        self.admin_port = _free_port()
        self.mock = f"opspilot-edge-test-upstream-{suffix}"
        self.edge = f"opspilot-edge-test-caddy-{suffix}"

    def start(self, tmp_path: Path) -> None:
        conf = tmp_path / "mock-keycloak.conf"
        conf.write_text(MOCK_UPSTREAM_CONF, encoding="utf-8")
        self._run("network", "create", self.network)
        self._run(
            "run",
            "-d",
            "--name",
            self.mock,
            "--network",
            self.network,
            "--network-alias",
            "keycloak",
            "-v",
            f"{conf}:/etc/nginx/conf.d/default.conf:ro",
            "nginx:alpine",
        )
        self._run(
            "run",
            "-d",
            "--name",
            self.edge,
            "--network",
            self.network,
            "-p",
            f"127.0.0.1:{self.https_port}:443",
            "-p",
            f"127.0.0.1:{self.admin_port}:8444",
            "-v",
            f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            *_env_args("localhost"),
            "caddy:2",
            "caddy",
            "run",
            "--config",
            "/etc/caddy/Caddyfile",
            "--adapter",
            "caddyfile",
        )
        self._wait_ready()

    def _wait_ready(self) -> None:
        deadline = time.time() + 45
        last: Exception | None = None
        while time.time() < deadline:
            try:
                status, _, _ = _request(
                    self.https_port,
                    AUTH_HOST,
                    AUTH_HOST,
                    "/realms/opspilot/.well-known/openid-configuration",
                )
                if status == 200:
                    return
            except (OSError, ValueError) as error:  # server still starting
                last = error
            time.sleep(0.5)
        logs = self._run("logs", self.edge, check=False).stdout[-2000:]
        raise AssertionError(f"edge stack did not become ready: {last}\n{logs}")

    def published_ports(self) -> str:
        return self._run("port", self.edge).stdout

    def stop(self) -> None:
        for resource in (self.edge, self.mock):
            self._run("rm", "-f", resource, check=False)
        self._run("network", "rm", self.network, check=False)

    def _run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=check, timeout=180
        )


@pytest.fixture(scope="module")
def edge_stack(tmp_path_factory: pytest.TempPathFactory):
    stack = _EdgeStack()
    try:
        stack.start(tmp_path_factory.mktemp("edge"))
        yield stack
    finally:
        stack.stop()


@needs_containers
@needs_images
def test_admin_port_is_bound_to_loopback_in_the_running_stack(edge_stack: _EdgeStack):
    published = edge_stack.published_ports()

    assert "8444/tcp -> 127.0.0.1:" in published
    assert "0.0.0.0:8444" not in published
    assert ":::8444" not in published


@needs_containers
@needs_images
@pytest.mark.parametrize("path", PUBLIC_ALLOWED_PATHS)
def test_public_listener_serves_the_oidc_surface(edge_stack: _EdgeStack, path: str):
    status, headers, body = _request(edge_stack.https_port, AUTH_HOST, AUTH_HOST, path)

    assert status == 200, f"{path} was not proxied to Keycloak"
    assert headers.get("x-mock-upstream") == "keycloak"
    assert body == "KEYCLOAK-UPSTREAM"


@needs_containers
@needs_images
@pytest.mark.parametrize("path", PUBLIC_DENIED_PATHS)
def test_public_listener_denies_administration_paths(edge_stack: _EdgeStack, path: str):
    status, headers, body = _request(edge_stack.https_port, AUTH_HOST, AUTH_HOST, path)

    assert status == 404, f"{path} was answered with {status}"
    assert "x-mock-upstream" not in headers, f"{path} reached the upstream"
    assert body.strip() == "Not Found"


@needs_containers
@needs_images
@pytest.mark.parametrize(
    "path",
    [
        "//admin/realms/master/users",
        "/admin/realms/master/users/",
        "/realms/opspilot/../../admin/realms/master/users",
        "/realms/opspilot/%2e%2e/%2e%2e/admin/realms/master/users",
        "/realms/opspilot/..%2f..%2fadmin/realms/master/users",
        "/admin%2frealms%2fmaster%2fusers",
        "/%61dmin/realms/master/users",
        "/realms/%6daster/protocol/openid-connect/token",
        "/realms/./master/protocol/openid-connect/token",
        "/ADMIN/realms/master/users",
        "/Realms/Master/protocol/openid-connect/token",
        "/resources/master/../master/admin/keycloak.v2/js/app.js",
        "/./admin/realms/master/users",
    ],
)
def test_public_listener_resists_path_normalisation_bypasses(
    edge_stack: _EdgeStack, path: str
):
    status, headers, _ = _request(edge_stack.https_port, AUTH_HOST, AUTH_HOST, path)

    assert "x-mock-upstream" not in headers, f"{path} reached the upstream"
    assert status == 404, f"{path} was answered with {status}"


@needs_containers
@needs_images
@pytest.mark.parametrize(
    "path",
    [
        "/admin/",
        "/admin/master/console/",
        "/admin/realms/master/users",
        "/admin/realms/opspilot/clients",
        "/realms/master/protocol/openid-connect/auth?client_id=security-admin-console",
        "/realms/master/protocol/openid-connect/token",
        "/resources/3pd0g/admin/keycloak.v2/assets/main.js",
    ],
)
def test_private_listener_serves_the_admin_console_and_api(edge_stack: _EdgeStack, path: str):
    status, headers, body = _request(edge_stack.admin_port, ADMIN_HOST, ADMIN_HOST, path)

    assert status == 200, f"{path} was not proxied to Keycloak"
    assert headers.get("x-mock-upstream") == "keycloak"
    assert headers.get("x-mock-upstream-host") == ADMIN_HOST
    assert body == "KEYCLOAK-UPSTREAM"


@needs_containers
@needs_images
@pytest.mark.parametrize("host", [API_HOST, AUTH_HOST])
def test_private_listener_rejects_other_hostnames(edge_stack: _EdgeStack, host: str):
    # Caddy answers a Host that matches no site on this listener with its
    # default empty response. That is a denial, not a route: the request must
    # never reach Keycloak.
    status, headers, body = _request(
        edge_stack.admin_port, host, host, "/admin/realms/master/users"
    )

    assert "x-mock-upstream" not in headers, f"{host} reached the administration upstream on :8444"
    assert body == "", f"{host} received content from the administration listener"
    assert status in (200, 404), f"unexpected status {status} for an unrelated host"


@needs_containers
@needs_images
def test_admin_hostname_on_the_public_https_port_is_not_served(edge_stack: _EdgeStack):
    # The admin hostname is not a :443 site, so the public TLS port has no
    # route for it. Caddy answers with an empty response; Keycloak is never
    # contacted.
    status, headers, body = _request(
        edge_stack.https_port, ADMIN_HOST, ADMIN_HOST, "/admin/realms/master/users"
    )

    assert "x-mock-upstream" not in headers
    assert body == ""
    assert status in (200, 404)
