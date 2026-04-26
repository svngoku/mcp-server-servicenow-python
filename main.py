"""
ServiceNow MCP Server - Alpic-Ready Streamable HTTP Transport

This module provides a FastMCP-based entrypoint for the ServiceNow MCP server
using Streamable HTTP transport, compatible with Alpic deployment.

Usage:
    uv run main.py

Environment variables:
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

import inspect
import json
import logging
import os
from functools import wraps
from typing import Any, Callable, Dict, Type

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

from servicenow_mcp.server import ServiceNowMCP, serialize_tool_output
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


def create_tool_wrapper(
    tool_name: str,
    impl_func: Callable,
    params_model: Type[BaseModel],
    description: str,
    server_instance: ServiceNowMCP,
) -> Callable:
    """
    Create a FastMCP-compatible wrapper function from an existing ServiceNow tool.

    The wrapper dynamically constructs a function signature matching the Pydantic
    model fields so that FastMCP can generate the correct JSON schema.
    """
    # Build inspect.Parameter list from Pydantic model fields
    parameters = []
    annotations: Dict[str, Any] = {}

    for field_name, field_info in params_model.model_fields.items():
        default = field_info.default
        annotation = field_info.annotation

        if default is ... or default is inspect.Parameter.empty:
            param = inspect.Parameter(
                name=field_name,
                kind=inspect.Parameter.KEYWORD_ONLY,
                default=inspect.Parameter.empty,
                annotation=annotation,
            )
        else:
            param = inspect.Parameter(
                name=field_name,
                kind=inspect.Parameter.KEYWORD_ONLY,
                default=default,
                annotation=annotation,
            )
        parameters.append(param)
        annotations[field_name] = annotation

    # Add return annotation
    annotations["return"] = str

    sig = inspect.Signature(parameters)

    @wraps(impl_func)
    def wrapper(**kwargs: Any) -> str:
        """Auto-generated FastMCP tool wrapper."""
        params = params_model(**kwargs)
        result = impl_func(server_instance.config, server_instance.auth_manager, params)
        return serialize_tool_output(result, tool_name)

    # Assign metadata for FastMCP schema generation
    wrapper.__name__ = tool_name
    wrapper.__doc__ = description
    wrapper.__signature__ = sig  # type: ignore[attr-defined]
    wrapper.__annotations__ = annotations

    return wrapper


def create_list_tool_packages_wrapper(server_instance: ServiceNowMCP) -> Callable:
    """Create a FastMCP wrapper for the list_tool_packages introspection tool."""
    parameters = [
        inspect.Parameter(
            name="random_string",
            kind=inspect.Parameter.KEYWORD_ONLY,
            default="",
            annotation=str,
        ),
    ]
    sig = inspect.Signature(parameters)

    @wraps(server_instance._list_tool_packages_impl)
    def wrapper(random_string: str = "") -> str:
        """List available tool packages and the currently loaded one."""
        result = server_instance._list_tool_packages_impl()
        return json.dumps(result, indent=2)

    wrapper.__name__ = "list_tool_packages"
    wrapper.__doc__ = "Lists available tool packages and the currently loaded one."
    wrapper.__signature__ = sig  # type: ignore[attr-defined]
    wrapper.__annotations__ = {"random_string": str, "return": str}

    return wrapper


def build_fastmcp_server(config: ServerConfig) -> FastMCP:
    """
    Build a FastMCP server instance with all enabled ServiceNow tools registered.
    """
    mcp = FastMCP("ServiceNow MCP", stateless_http=True)
    server_instance = ServiceNowMCP(config)

    logger.info(
        f"Loading package '{server_instance.current_package_name}' "
        f"with {len(server_instance.enabled_tool_names)} tools."
    )

    # Register enabled tools
    for tool_name, definition in server_instance.tool_definitions.items():
        if tool_name not in server_instance.enabled_tool_names:
            continue

        impl_func, params_model, _, description, _ = definition
        wrapper = create_tool_wrapper(
            tool_name=tool_name,
            impl_func=impl_func,
            params_model=params_model,
            description=description,
            server_instance=server_instance,
        )
        mcp.add_tool(wrapper, name=tool_name, description=description)
        logger.debug(f"Registered tool: {tool_name}")

    # Register introspection tool if not in 'none' package
    if server_instance.current_package_name != "none":
        list_pkg_wrapper = create_list_tool_packages_wrapper(server_instance)
        mcp.add_tool(
            list_pkg_wrapper,
            name="list_tool_packages",
            description="Lists available tool packages and the currently loaded one.",
        )
        logger.debug("Registered tool: list_tool_packages")

    total_tools = len(server_instance.enabled_tool_names)
    if server_instance.current_package_name != "none":
        total_tools += 1  # list_tool_packages
    logger.info(f"FastMCP server built with {total_tools} tools.")
    return mcp


def main() -> None:
    """Main entrypoint for the Alpic-ready ServiceNow MCP server."""
    load_dotenv()

    if os.getenv("SERVICENOW_DEBUG", "false").lower() == "true":
        logging.getLogger().setLevel(logging.DEBUG)
        logger.info("Debug logging enabled.")

    config = create_config_from_env()
    logger.info(f"Initializing ServiceNow MCP server for instance: {config.instance_url}")

    mcp = build_fastmcp_server(config)

    # Run with Streamable HTTP transport (Alpic-compatible)
    port = int(os.getenv("PORT", "3000"))
    logger.info(f"Starting Streamable HTTP server on port {port}...")
    mcp.run(transport="streamable-http", port=port)


if __name__ == "__main__":
    main()
