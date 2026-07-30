"""
ServiceNow MCP Server

This module provides the main implementation of the ServiceNow MCP server.
"""

import importlib.metadata
import json
import logging
import os
from typing import Any, Dict, List, Union

import anyio.to_thread
import mcp.types as types
import yaml
from mcp import MCPError
from mcp.server import CacheHint, Server, ServerRequestContext
from pydantic import ValidationError

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.tools.knowledge_base import (
    create_category as create_kb_category_tool,
)
from servicenow_mcp.tools.knowledge_base import (
    list_categories as list_kb_categories_tool,
)
from servicenow_mcp.utils.config import ServerConfig
from servicenow_mcp.utils.tool_utils import get_tool_definitions

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Define path for the configuration file
TOOL_PACKAGE_CONFIG_PATH = os.getenv("TOOL_PACKAGE_CONFIG_PATH", "config/tool_packages.yaml")

# SEP-2549 (protocol revision 2026-07-28): results of the cacheable methods carry
# freshness hints, defaulting to ttlMs=0/private (i.e. uncacheable). This server's tool
# list and identity are fixed at process start by MCP_TOOL_PACKAGE and are identical for
# every caller, so both are safe for shared intermediaries to cache ("public").
# Set here rather than on each result: the SDK only fills fields a handler left unset,
# so these constructor hints stay the single source of truth.
CACHE_HINTS = {
    "tools/list": CacheHint(ttl_ms=60_000, scope="public"),
    "server/discover": CacheHint(ttl_ms=60_000, scope="public"),
}

SERVER_INSTRUCTIONS = (
    "Tools for reading and modifying ServiceNow records (incidents, changes, catalog, "
    "knowledge base, and more). The available tool set is determined by the "
    "MCP_TOOL_PACKAGE environment variable; call `list_tool_packages` to see which "
    "package is loaded."
)


def _package_version() -> str:
    """Best-effort version of this distribution, for the MCP server identity."""
    try:
        return importlib.metadata.version("servicenow-mcp")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0+unknown"


class ToolSerializationError(Exception):
    """Raised when a tool's result cannot be serialized for transport.

    Signalled as an exception rather than an error-shaped payload so a failure can
    never be returned to the client as a successful result.
    """


def serialize_tool_output(result: Any, tool_name: str) -> str:
    """Serializes tool output to a string, preferably JSON indented.

    Raises:
        ToolSerializationError: If the result cannot be serialized.
    """
    try:
        if isinstance(result, str):
            # If it's already a string, assume it's intended as such
            # Try to parse/re-dump JSON for consistent formatting if it looks like JSON
            try:
                parsed = json.loads(result)
                return json.dumps(parsed, indent=2)
            except json.JSONDecodeError:
                return result  # Return as is if not valid JSON
        elif isinstance(result, dict):
            # Dump dicts to JSON
            return json.dumps(result, indent=2)
        elif hasattr(result, "model_dump_json"):  # Pydantic v2
            # Prefer Pydantic v2 model_dump_json
            # The indent argument might not be supported by all versions/models,
            # so we might need to dump to dict first if indent is crucial.
            try:
                return result.model_dump_json(indent=2)
            except TypeError:  # Handle case where indent is not supported
                return json.dumps(result.model_dump(), indent=2)
        elif hasattr(result, "model_dump"):  # Pydantic v2 fallback
            # Fallback to Pydantic v2 model_dump -> dict -> json
            return json.dumps(result.model_dump(), indent=2)
        elif hasattr(result, "dict"):  # Pydantic v1
            # Fallback to Pydantic v1 dict -> json
            return json.dumps(result.dict(), indent=2)
        else:
            # Absolute fallback: convert to string
            logger.warning(
                f"Could not serialize result for tool '{tool_name}' to JSON, falling back to str(). Type: {type(result)}"
            )
            return str(result)
    except Exception as e:
        logger.error(f"Error during serialization for tool '{tool_name}': {e}", exc_info=True)
        raise ToolSerializationError(f"Serialization failed for tool {tool_name}: {e}") from e


class ServiceNowMCP:
    """
    ServiceNow MCP Server implementation.

    This class provides a Model Context Protocol (MCP) server for ServiceNow,
    allowing LLMs to interact with ServiceNow data and functionality.
    It supports loading specific tool packages via the MCP_TOOL_PACKAGE env var.
    """

    def __init__(self, config: Union[Dict, ServerConfig]):
        """
        Initialize the ServiceNow MCP server.

        Args:
            config: Server configuration, either as a dictionary or ServerConfig object.
        """
        if isinstance(config, dict):
            self.config = ServerConfig(**config)
        else:
            self.config = config

        self.auth_manager = AuthManager(self.config.auth, self.config.instance_url)
        self.name = "ServiceNow"

        self.package_definitions: Dict[str, List[str]] = {}
        self.enabled_tool_names: List[str] = []
        self.current_package_name: str = "none"

        # Get tool definitions, passing the aliased KB tool functions if needed.
        # Resolved before package selection so the latter can report names a package
        # asks for but no implementation provides.
        self.tool_definitions = get_tool_definitions(
            create_kb_category_tool, list_kb_categories_tool
        )

        self._load_package_config()
        self._determine_enabled_tools()

        # Handlers are constructor arguments in the MCP 2.x low-level API (they were
        # decorators in 1.x), so the tool registry above must be populated first.
        self.mcp_server = Server(
            self.name,
            version=_package_version(),
            instructions=SERVER_INSTRUCTIONS,
            cache_hints=CACHE_HINTS,
            on_list_tools=self._list_tools_impl,
            on_call_tool=self._call_tool_impl,
        )
        logger.info("Registered list_tools and call_tool handlers.")

    def _load_package_config(self):
        """Load tool package definitions from the YAML configuration file."""
        config_path = TOOL_PACKAGE_CONFIG_PATH
        if not os.path.isabs(config_path):
            config_path = os.path.join(os.path.dirname(__file__), "..", "..", config_path)
            config_path = os.path.abspath(config_path)

        try:
            with open(config_path, "r") as f:
                loaded_config = yaml.safe_load(f)
                if isinstance(loaded_config, dict):
                    self.package_definitions = loaded_config
                    logger.info(f"Successfully loaded tool package config from {config_path}")
                else:
                    logger.error(
                        f"Invalid format in {config_path}: Expected a dictionary, got {type(loaded_config)}. No packages loaded."
                    )
                    self.package_definitions = {}
        except FileNotFoundError:
            logger.error(
                f"Tool package config file not found at {config_path}. No packages loaded."
            )
            self.package_definitions = {}
        except yaml.YAMLError as e:
            logger.error(
                f"Error parsing tool package config file {config_path}: {e}. No packages loaded."
            )
            self.package_definitions = {}
        except Exception as e:
            logger.error(f"Unexpected error loading tool package config {config_path}: {e}")
            self.package_definitions = {}

    def _determine_enabled_tools(self):
        """Determine which tool package and tools to enable based on environment variable."""
        requested_package = os.getenv("MCP_TOOL_PACKAGE", "full").strip()

        if not requested_package:
            self.current_package_name = "full"
            logger.info("MCP_TOOL_PACKAGE is empty, defaulting to 'full' package.")
        elif requested_package in self.package_definitions:
            self.current_package_name = requested_package
            logger.info(f"MCP_TOOL_PACKAGE set to '{self.current_package_name}'.")
        else:
            self.current_package_name = "none"
            logger.warning(
                f"MCP_TOOL_PACKAGE '{requested_package}' is not a valid package name. "
                f"Valid packages: {list(self.package_definitions.keys())}. Loading 'none' package."
            )

        if self.package_definitions:
            self.enabled_tool_names = self.package_definitions.get(self.current_package_name, [])
        else:
            self.enabled_tool_names = []

        logger.info(
            f"Loading package '{self.current_package_name}' with {len(self.enabled_tool_names)} tools."
        )

        # A package may name tools that tool_utils does not define; those cannot be
        # served. Warn rather than dropping them silently. `list_tool_packages` is
        # excluded: it is implemented directly by this class, not via the registry.
        undefined = sorted(
            set(self.enabled_tool_names) - set(self.tool_definitions) - {"list_tool_packages"}
        )
        if undefined:
            logger.warning(
                f"Package '{self.current_package_name}' names {len(undefined)} tool(s) with no "
                f"implementation in tool_utils; they will not be served: {', '.join(undefined)}"
            )

    @property
    def served_tool_names(self) -> List[str]:
        """Names of the tools this server actually exposes, in `tools/list` order.

        Derived from the enabled package intersected with the tools that actually have
        definitions, so it can never disagree with what `tools/list` returns.

        Deduplicated: a package in `tool_packages.yaml` may list the same tool twice,
        and MCP tool names must be unique within `tools/list`.
        """
        names = {name for name in self.enabled_tool_names if name in self.tool_definitions}
        if self.current_package_name != "none":
            names.add("list_tool_packages")
        return sorted(names)

    async def _list_tools_impl(
        self,
        ctx: ServerRequestContext,
        params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        """
        Implementation for the tools/list MCP endpoint.

        Tools are emitted in a stable, name-sorted order. The 2026-07-28 spec says
        servers SHOULD return a deterministic order so clients can cache the list and
        LLM prompt caches stay warm; sorting makes that independent of the import order
        in `tool_utils`.

        `ttlMs`/`cacheScope` are deliberately not set here so the server-wide
        CACHE_HINTS apply (the SDK only fills fields a handler left unset).
        """
        tool_list: List[types.Tool] = []

        for tool_name in self.served_tool_names:
            if tool_name == "list_tool_packages":
                tool_list.append(
                    types.Tool(
                        name="list_tool_packages",
                        description="Lists available tool packages and the currently loaded one.",
                        inputSchema={
                            "type": "object",
                            "properties": {
                                "random_string": {
                                    "type": "string",
                                    "description": "Dummy parameter for no-parameter tools",
                                }
                            },
                            "required": ["random_string"],
                        },
                    )
                )
                continue

            _impl_func, params_model, _return_annotation, description, _serialization = (
                self.tool_definitions[tool_name]
            )
            try:
                schema = params_model.model_json_schema()
                tool_list.append(
                    types.Tool(name=tool_name, description=description, inputSchema=schema)
                )
            except Exception as e:
                logger.error(
                    f"Failed to generate schema for tool '{tool_name}': {e}", exc_info=True
                )

        logger.debug(f"Listing {len(tool_list)} tools for package '{self.current_package_name}'.")
        return types.ListToolsResult(tools=tool_list)

    @staticmethod
    def _text_result(text: str, *, is_error: bool = False) -> types.CallToolResult:
        """Build a CallToolResult carrying a single text block.

        MCP 2.x no longer auto-wraps a bare list of content blocks, so handlers must
        return the complete result model.
        """
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            isError=is_error,
        )

    async def _call_tool_impl(
        self,
        ctx: ServerRequestContext,
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        """
        Implementation for the tools/call MCP endpoint.

        Handles argument parsing, tool execution, and result serialization.

        Error handling note: MCP 2.x converts an uncaught exception into a *sanitized*
        JSON-RPC error, so the detail never reaches the model. Argument-validation and
        ServiceNow execution failures are therefore returned as `isError` results with
        the message intact, which is what lets the model correct a bad call. Only
        genuine protocol faults (a tool that does not exist for this client) raise
        MCPError.

        Args:
            ctx: Per-request server context supplied by the SDK.
            params: Validated `tools/call` request parameters.

        Returns:
            A CallToolResult containing the serialized tool output.

        Raises:
            MCPError: If the requested tool is unknown or not exposed by this package.
        """
        name = params.name
        arguments = params.arguments or {}
        logger.info(f"Received call_tool request for tool '{name}'")

        # Handle the introspection tool separately
        if name == "list_tool_packages":
            if self.current_package_name == "none":
                raise MCPError(
                    types.INVALID_PARAMS,
                    "Tool 'list_tool_packages' is not available in the 'none' package.",
                )
            result_dict = self._list_tool_packages_impl()
            return self._text_result(json.dumps(result_dict, indent=2))

        # Check if the tool exists and is enabled. Neither is listed in tools/list, so a
        # client reaching here is calling something that does not exist for it.
        if name not in self.tool_definitions:
            raise MCPError(types.INVALID_PARAMS, f"Unknown tool: {name}")
        if name not in self.enabled_tool_names:
            raise MCPError(
                types.INVALID_PARAMS,
                f"Tool '{name}' is not enabled in the current package "
                f"'{self.current_package_name}'.",
            )

        # Get tool definition (we don't need the serialization hint anymore)
        definition = self.tool_definitions[name]
        impl_func, params_model, _return_annotation, _description, _serialization = definition

        # Validate and parse arguments using the Pydantic model. Returned as an error
        # result rather than raised so the model can see what was wrong and retry.
        try:
            tool_params = params_model(**arguments)
            logger.debug(f"Parsed arguments for tool '{name}': {tool_params}")
        except ValidationError as e:
            logger.error(f"Invalid arguments for tool '{name}': {e}", exc_info=True)
            return self._text_result(f"Invalid arguments for tool '{name}': {e}", is_error=True)
        except Exception as e:
            logger.error(
                f"Unexpected error parsing arguments for tool '{name}': {e}", exc_info=True
            )
            return self._text_result(
                f"Failed to parse arguments for tool '{name}': {e}", is_error=True
            )

        # Execute the tool implementation function. Tool implementations use blocking
        # `requests` calls, and this handler runs on the transport's event loop, so
        # running them inline would stall every other in-flight request for the
        # duration of the ServiceNow round trip. Offload to a worker thread.
        try:
            result = await anyio.to_thread.run_sync(
                impl_func, self.config, self.auth_manager, tool_params
            )
            logger.debug(f"Raw result type from tool '{name}': {type(result)}")
        except Exception as e:
            logger.error(f"Error executing tool '{name}': {e}", exc_info=True)
            return self._text_result(f"Error during execution of tool '{name}': {e}", is_error=True)

        # Serialize the result to a string (preferably JSON) using the helper
        try:
            serialized_string = serialize_tool_output(result, name)
        except ToolSerializationError as e:
            # Reported as an error result: a result the client cannot read is not success.
            logger.error(f"Failed to serialize result of tool '{name}': {e}", exc_info=True)
            return self._text_result(str(e), is_error=True)

        logger.debug(f"Serialized value for tool '{name}': {serialized_string[:500]}...")

        return self._text_result(serialized_string)

    def _list_tool_packages_impl(self) -> Dict[str, Any]:
        """Implementation logic for the list_tool_packages tool."""
        available_packages = list(self.package_definitions.keys())
        return {
            "current_package": self.current_package_name,
            "available_packages": available_packages,
            "message": (
                f"Currently loaded package: '{self.current_package_name}'. "
                f"Set MCP_TOOL_PACKAGE env var to one of {available_packages} to switch."
            ),
        }

    def start(self) -> Server:
        """
        Prepares and returns the configured low-level MCP Server instance.

        The caller (e.g., cli.py) is responsible for obtaining the server
        instance from this method and running it within an appropriate
        async transport context (e.g., mcp.server.stdio.stdio_server).

        Returns:
            The configured mcp.server.lowlevel.Server instance.
        """
        logger.info(
            "ServiceNowMCP instance configured. Returning low-level server instance for external execution."
        )
        # The actual running of the server (server.run(...)) must happen
        # within an async context managed by the caller (e.g., using anyio
        # and a specific transport like stdio_server or SseServerTransport).
        return self.mcp_server
