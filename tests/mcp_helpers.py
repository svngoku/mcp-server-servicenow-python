"""
Shared helpers for driving the ServiceNow MCP server's protocol handlers in tests.

Under MCP 2.x the low-level handlers are coroutines taking (context, params) and
returning complete result models, so tests drive them through anyio rather than
calling decorator-registered functions.
"""

import os
from typing import Any, Callable, Dict, Union
from unittest.mock import patch

import anyio
import mcp.types as types

from servicenow_mcp.server import ServiceNowMCP
from servicenow_mcp.utils.config import ServerConfig

# Config for a server that is never actually contacted; tool implementations are
# patched out in tests that exercise dispatch.
DEFAULT_TEST_CONFIG: Dict[str, Any] = {
    "instance_url": "https://example.service-now.com",
    "auth": {
        "type": "basic",
        "basic": {"username": "admin", "password": "password"},
    },
}


def build_server(
    config: Union[Dict, ServerConfig, None] = None,
    *,
    tool_package: str = "full",
) -> ServiceNowMCP:
    """Build a ServiceNowMCP controller for tests.

    `MCP_TOOL_PACKAGE` is pinned for the duration of construction. `ServiceNowMCP`
    reads it eagerly to decide which tools to expose, so inheriting it from the
    caller's environment would make these tests depend on the developer's shell.
    """
    with patch.dict(os.environ, {"MCP_TOOL_PACKAGE": tool_package}):
        return ServiceNowMCP(DEFAULT_TEST_CONFIG if config is None else config)


def list_tools(server: ServiceNowMCP) -> types.ListToolsResult:
    """Invoke the server's tools/list handler."""
    return anyio.run(server._list_tools_impl, None, None)


def call_tool(server: ServiceNowMCP, name: str, arguments: Dict[str, Any]) -> types.CallToolResult:
    """Invoke the server's tools/call handler."""
    params = types.CallToolRequestParams(name=name, arguments=arguments)
    return anyio.run(server._call_tool_impl, None, params)


def list_tools_via_client(server: ServiceNowMCP) -> types.ListToolsResult:
    """Fetch tools/list through a real MCP client over the in-memory transport.

    Goes through the SDK dispatcher, so protocol-level decoration the handler does not
    perform itself (cache hints, server identity stamping) is applied as a client would
    observe it. Calling the handler directly bypasses all of that.
    """

    async def _run() -> types.ListToolsResult:
        from mcp import Client

        async with Client(server.mcp_server, mode="2026-07-28") as client:
            return await client.list_tools()

    return anyio.run(_run)


def call_tool_via_client(
    server: ServiceNowMCP, name: str, arguments: Dict[str, Any]
) -> types.CallToolResult:
    """Call a tool through a real MCP client over the in-memory transport.

    Unlike `call_tool`, this goes through the SDK dispatcher, so it also covers the
    `Server(on_call_tool=...)` wiring and protocol-level result decoration.
    """

    async def _run() -> types.CallToolResult:
        from mcp import Client

        async with Client(server.mcp_server, mode="2026-07-28") as client:
            return await client.call_tool(name, arguments)

    return anyio.run(_run)


def patch_tool_impl(server: ServiceNowMCP, tool_name: str, impl: Callable) -> None:
    """Swap the implementation callable for one tool on this server instance.

    The tool registry captures implementation references at import time, so patching
    the source module has no effect on an already-built server; the registry entry is
    replaced instead. `get_tool_definitions` returns a fresh dict per server, so this
    does not leak between tests.
    """
    definition = server.tool_definitions[tool_name]
    server.tool_definitions[tool_name] = (impl,) + tuple(definition[1:])
