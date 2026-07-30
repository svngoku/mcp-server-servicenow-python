"""
ServiceNow MCP Server - Streamable HTTP entrypoint

Serves the ServiceNow MCP server over the Streamable HTTP transport, suitable for
container/Alpic deployment.

This shares the single ServiceNowMCP tool registry with the stdio entrypoint
(`servicenow_mcp.cli`) rather than re-registering tools through a second
framework, so the two transports cannot drift apart.

Under protocol revision 2026-07-28 this endpoint is stateless: there is no
initialize handshake and no Mcp-Session-Id, so any instance can serve any request
and no sticky routing or shared session store is required. The SDK transport
still serves pre-2026 clients on the same endpoint.

Usage:
    uv run main.py

Environment variables:
    HOST - Address to bind (default: 0.0.0.0)
    PORT - Port to listen on (default: 3000)
    MCP_HTTP_PATH - HTTP path to serve MCP on (default: /mcp)
    SERVICENOW_INSTANCE_URL - ServiceNow instance URL
    SERVICENOW_USERNAME - ServiceNow username
    SERVICENOW_PASSWORD - ServiceNow password
    SERVICENOW_AUTH_TYPE - Authentication type (basic, oauth, api_key)
    SERVICENOW_CLIENT_ID - OAuth client ID
    SERVICENOW_CLIENT_SECRET - OAuth client secret
    SERVICENOW_TOKEN_URL - OAuth token URL
    SERVICENOW_API_KEY - API key
    SERVICENOW_API_KEY_HEADER - API key header name (default: X-ServiceNow-API-Key)
    SERVICENOW_DEBUG - Enable debug mode (true/false)
    MCP_TOOL_PACKAGE - Tool package to load (default: full)
"""

import logging
import os

import uvicorn
from dotenv import load_dotenv
from mcp.server.transport_security import TransportSecuritySettings

from servicenow_mcp.server import ServiceNowMCP
from servicenow_mcp.utils.config import (
    ApiKeyConfig,
    AuthConfig,
    AuthType,
    BasicAuthConfig,
    OAuthConfig,
    ServerConfig,
)

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def create_config_from_env() -> ServerConfig:
    """Create ServerConfig from environment variables."""
    instance_url = os.getenv("SERVICENOW_INSTANCE_URL")
    if not instance_url:
        raise ValueError("SERVICENOW_INSTANCE_URL environment variable is required")

    auth_type = os.getenv("SERVICENOW_AUTH_TYPE", "basic").lower()
    debug = os.getenv("SERVICENOW_DEBUG", "false").lower() == "true"
    timeout = int(os.getenv("SERVICENOW_TIMEOUT", "30"))

    if auth_type == "basic":
        username = os.getenv("SERVICENOW_USERNAME")
        password = os.getenv("SERVICENOW_PASSWORD")
        if not username or not password:
            raise ValueError("SERVICENOW_USERNAME and SERVICENOW_PASSWORD are required for basic auth")
        auth = AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username=username, password=password),
        )
    elif auth_type == "oauth":
        client_id = os.getenv("SERVICENOW_CLIENT_ID")
        client_secret = os.getenv("SERVICENOW_CLIENT_SECRET")
        username = os.getenv("SERVICENOW_USERNAME")
        password = os.getenv("SERVICENOW_PASSWORD")
        token_url = os.getenv("SERVICENOW_TOKEN_URL", f"{instance_url}/oauth_token.do")
        if not client_id or not client_secret or not username or not password:
            raise ValueError("OAuth requires SERVICENOW_CLIENT_ID, SERVICENOW_CLIENT_SECRET, SERVICENOW_USERNAME, SERVICENOW_PASSWORD")
        auth = AuthConfig(
            type=AuthType.OAUTH,
            oauth=OAuthConfig(
                client_id=client_id,
                client_secret=client_secret,
                username=username,
                password=password,
                token_url=token_url,
            ),
        )
    elif auth_type == "api_key":
        api_key = os.getenv("SERVICENOW_API_KEY")
        if not api_key:
            raise ValueError("SERVICENOW_API_KEY is required for api_key auth")
        header_name = os.getenv("SERVICENOW_API_KEY_HEADER", "X-ServiceNow-API-Key")
        auth = AuthConfig(
            type=AuthType.API_KEY,
            api_key=ApiKeyConfig(api_key=api_key, header_name=header_name),
        )
    else:
        raise ValueError(f"Unsupported auth type: {auth_type}")

    script_path = os.getenv("SCRIPT_EXECUTION_API_RESOURCE_PATH")

    return ServerConfig(
        instance_url=instance_url,
        auth=auth,
        debug=debug,
        timeout=timeout,
        script_execution_api_resource_path=script_path,
    )


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _transport_security(host: str) -> TransportSecuritySettings | None:
    """Resolve Host/Origin validation settings for the bind address.

    Returning None lets the SDK apply its own default, which enables DNS-rebinding
    protection scoped to localhost for a loopback bind. For a non-loopback bind the
    SDK applies no protection, so an allowlist has to be supplied explicitly via
    MCP_ALLOWED_HOSTS / MCP_ALLOWED_ORIGINS (comma-separated, `host:*` patterns
    accepted) if the endpoint is reachable beyond a trusted network boundary.
    """
    allowed_hosts = [h for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    allowed_origins = [o for o in os.getenv("MCP_ALLOWED_ORIGINS", "").split(",") if o.strip()]

    if allowed_hosts or allowed_origins:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[h.strip() for h in allowed_hosts],
            allowed_origins=[o.strip() for o in allowed_origins],
        )

    if host not in LOOPBACK_HOSTS:
        logger.warning(
            "Binding %s: the MCP endpoint accepts tool calls from any client that can "
            "reach it, using this server's ServiceNow credentials. This server does not "
            "authenticate callers, so restrict access at the network boundary and set "
            "MCP_ALLOWED_HOSTS / MCP_ALLOWED_ORIGINS to enable Host/Origin validation.",
            host,
        )
    return None


def build_http_app(config: ServerConfig, *, host: str, debug: bool = False):
    """
    Build the Starlette app serving the ServiceNow MCP server over Streamable HTTP.

    Tools come from the same ServiceNowMCP registry the stdio entrypoint uses.

    `host` is forwarded to the SDK because it decides transport security defaults:
    for a loopback host the SDK auto-enables DNS-rebinding protection scoped to
    localhost, which would reject the external requests a container must accept.
    """
    controller = ServiceNowMCP(config)

    logger.info(
        f"Serving package '{controller.current_package_name}' with "
        f"{len(controller.served_tool_names)} tools."
    )

    return controller.mcp_server.streamable_http_app(
        streamable_http_path=os.getenv("MCP_HTTP_PATH", "/mcp"),
        host=host,
        transport_security=_transport_security(host),
        debug=debug,
    )


def main() -> None:
    """Main entrypoint for the HTTP-served ServiceNow MCP server."""
    load_dotenv()

    debug = os.getenv("SERVICENOW_DEBUG", "false").lower() == "true"
    if debug:
        logging.getLogger().setLevel(logging.DEBUG)
        logger.info("Debug logging enabled.")

    config = create_config_from_env()
    logger.info(f"Initializing ServiceNow MCP server for instance: {config.instance_url}")

    # Loopback by default: this endpoint is unauthenticated, so binding every
    # interface has to be a deliberate choice. Deployments that need external
    # reachability set HOST explicitly (the Dockerfile sets HOST=0.0.0.0).
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "3000"))

    app = build_http_app(config, host=host, debug=debug)

    logger.info(f"Starting Streamable HTTP server on {host}:{port}...")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
