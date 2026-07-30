"""
Tests for the ServiceNow MCP server integration with catalog functionality.

These exercise the MCP surface the server actually exposes under protocol revision
2026-07-28: the `tools/list` and `tools/call` handlers on the low-level Server. The
previous version of this file called `_register_tools()` / `_register_resources()`,
which are not part of this class.
"""

import json
import unittest

from tests.mcp_helpers import (
    build_server,
    call_tool,
    call_tool_via_client,
    list_tools,
    list_tools_via_client,
    patch_tool_impl,
)

CATALOG_TOOLS = [
    "list_catalog_items",
    "get_catalog_item",
    "list_catalog_categories",
]


class TestServerCatalog(unittest.TestCase):
    """Test cases for the server integration with catalog functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.server = build_server()

    def test_catalog_tools_are_exposed(self):
        """Catalog tools are advertised by tools/list."""
        listed = {tool.name for tool in list_tools(self.server).tools}
        for name in CATALOG_TOOLS:
            self.assertIn(name, listed, f"Expected {name} to be exposed by tools/list")

    def test_tools_list_is_deterministic_and_unique(self):
        """tools/list has a stable order and no duplicate names."""
        names = [tool.name for tool in list_tools(self.server).tools]

        self.assertEqual(names, sorted(names), "tools/list is not in deterministic order")
        self.assertEqual(len(names), len(set(names)), "tools/list contains duplicate names")

    def test_tools_list_is_cacheable_over_the_protocol(self):
        """A client observes the SEP-2549 cache hints on tools/list.

        Asserted through a real client because the SDK dispatcher, not the handler,
        fills ttlMs/cacheScope from the server-wide CACHE_HINTS.
        """
        result = list_tools_via_client(self.server)

        self.assertEqual(result.result_type, "complete")
        self.assertEqual(result.ttl_ms, 60_000)
        self.assertEqual(result.cache_scope, "public")

    def test_list_catalog_items_tool(self):
        """The list_catalog_items tool dispatches and serializes its result."""
        captured = {}

        def fake_impl(config, auth_manager, params):
            captured["params"] = params
            return {
                "success": True,
                "message": "Retrieved 1 catalog items",
                "items": [{"sys_id": "item1", "name": "Laptop"}],
            }

        patch_tool_impl(self.server, "list_catalog_items", fake_impl)
        result = call_tool(self.server, "list_catalog_items", {"limit": 5})

        self.assertFalse(result.is_error)
        payload = json.loads(result.content[0].text)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["items"][0]["name"], "Laptop")
        self.assertEqual(captured["params"].limit, 5)

    def test_get_catalog_item_tool(self):
        """The get_catalog_item tool dispatches with its required argument."""

        def fake_impl(config, auth_manager, params):
            return {
                "success": True,
                "message": "Retrieved catalog item: Laptop",
                "data": {"sys_id": params.item_id, "name": "Laptop"},
            }

        patch_tool_impl(self.server, "get_catalog_item", fake_impl)
        result = call_tool(self.server, "get_catalog_item", {"item_id": "item1"})

        self.assertFalse(result.is_error)
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["data"]["sys_id"], "item1")

    def test_list_catalog_categories_tool(self):
        """The list_catalog_categories tool dispatches and serializes its result."""

        def fake_impl(config, auth_manager, params):
            return {
                "success": True,
                "message": "Retrieved 1 catalog categories",
                "categories": [{"sys_id": "cat1", "title": "Hardware"}],
            }

        patch_tool_impl(self.server, "list_catalog_categories", fake_impl)
        result = call_tool(self.server, "list_catalog_categories", {})

        self.assertFalse(result.is_error)
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["categories"][0]["title"], "Hardware")

    def test_invalid_arguments_are_visible_to_the_model(self):
        """Validation failures come back as isError results, not sanitized RPC errors.

        MCP 2.x hides the detail of a raised exception from the model, so the server
        must return the message in the result for the model to be able to correct itself.
        """
        result = call_tool(self.server, "get_catalog_item", {})

        self.assertTrue(result.is_error)
        self.assertIn("Invalid arguments", result.content[0].text)


class TestServerToolDispatchContract(unittest.TestCase):
    """Protocol-level guarantees of the tools/call handler."""

    def setUp(self):
        self.server = build_server()

    def test_tool_implementations_run_off_the_event_loop(self):
        """Blocking ServiceNow I/O must not execute on the transport's event loop.

        Tool implementations use synchronous `requests`; running them inline would
        stall every other in-flight request for the duration of the round trip.
        """
        import threading

        handler_thread = threading.current_thread().ident
        seen = {}

        def fake_impl(config, auth_manager, params):
            seen["thread"] = threading.current_thread().ident
            return {"ok": True}

        patch_tool_impl(self.server, "list_catalog_items", fake_impl)
        result = call_tool(self.server, "list_catalog_items", {})

        self.assertFalse(result.is_error)
        self.assertIn("thread", seen)
        self.assertNotEqual(
            seen["thread"], handler_thread,
            "tool implementation ran on the calling/event-loop thread",
        )

    def test_unserializable_result_is_reported_as_an_error(self):
        """A result the client cannot read is a failure, not a success.

        Guards against reporting `isError: False` while the payload is an
        error-shaped blob the caller would treat as real data.
        """

        class Unserializable:
            def model_dump(self):
                raise RuntimeError("boom")

        patch_tool_impl(
            self.server, "list_catalog_items",
            lambda config, auth_manager, params: Unserializable(),
        )
        result = call_tool(self.server, "list_catalog_items", {})

        self.assertTrue(result.is_error)
        self.assertIn("Serialization failed", result.content[0].text)

    def test_build_server_ignores_ambient_tool_package(self):
        """Test setup must not depend on the developer's MCP_TOOL_PACKAGE."""
        import os
        from unittest.mock import patch as _patch

        with _patch.dict(os.environ, {"MCP_TOOL_PACKAGE": "none"}):
            server = build_server()
        self.assertEqual(server.current_package_name, "full")
        self.assertIn("list_catalog_items", server.served_tool_names)

    def test_tools_call_works_through_the_real_dispatcher(self):
        """Covers the Server(on_call_tool=...) wiring, not just the handler body.

        The direct-invocation helpers would still pass if the handler were never
        registered with the low-level Server.
        """
        result = call_tool_via_client(
            self.server, "list_tool_packages", {"random_string": "x"}
        )

        self.assertFalse(result.is_error)
        self.assertEqual(result.result_type, "complete")
        self.assertEqual(json.loads(result.content[0].text)["current_package"], "full")


if __name__ == "__main__":
    unittest.main()
