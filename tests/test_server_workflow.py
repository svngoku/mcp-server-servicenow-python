"""
Tests for the ServiceNow MCP server workflow management integration.

These exercise the MCP surface the server actually exposes under protocol revision
2026-07-28: the `tools/list` and `tools/call` handlers on the low-level Server. The
previous version of this file asserted on FastMCP `@tool` decorator calls, an
architecture this server has not used since it moved to the low-level Server.
"""

import unittest

from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig
from tests.mcp_helpers import build_server, call_tool, list_tools, patch_tool_impl

WORKFLOW_TOOLS = [
    "list_workflows",
    "get_workflow_details",
    "list_workflow_versions",
    "get_workflow_activities",
    "create_workflow",
    "update_workflow",
    "activate_workflow",
    "deactivate_workflow",
    "add_workflow_activity",
    "update_workflow_activity",
    "delete_workflow_activity",
    "reorder_workflow_activities",
]


class TestServerWorkflow(unittest.TestCase):
    """Tests for the ServiceNow MCP server workflow management integration."""

    def setUp(self):
        """Set up test fixtures."""
        self.server_config = ServerConfig(
            instance_url="https://test.service-now.com",
            auth=AuthConfig(
                type=AuthType.BASIC,
                basic=BasicAuthConfig(username="test_user", password="test_password"),
            ),
        )
        self.server = build_server(self.server_config)

    def test_workflow_tools_are_exposed(self):
        """Every workflow tool is advertised by tools/list."""
        listed = {tool.name for tool in list_tools(self.server).tools}
        for name in WORKFLOW_TOOLS:
            self.assertIn(name, listed, f"Expected {name} to be exposed by tools/list")

    def test_workflow_tools_have_object_schemas(self):
        """Each workflow tool advertises a JSON Schema object as its input schema."""
        by_name = {tool.name: tool for tool in list_tools(self.server).tools}
        for name in WORKFLOW_TOOLS:
            schema = by_name[name].input_schema
            self.assertEqual(schema.get("type"), "object", f"{name} schema is not an object")
            self.assertTrue(by_name[name].description, f"{name} has no description")

    def test_workflow_tool_dispatches_to_implementation(self):
        """tools/call parses arguments and forwards them to the tool implementation."""
        captured = {}

        def fake_list_workflows(config, auth_manager, params):
            captured["params"] = params
            return {"success": True, "workflows": [{"sys_id": "wf1", "name": "Approval"}]}

        patch_tool_impl(self.server, "list_workflows", fake_list_workflows)
        result = call_tool(self.server, "list_workflows", {"limit": 7})

        self.assertFalse(result.is_error)
        self.assertEqual(result.result_type, "complete")
        self.assertEqual(captured["params"].limit, 7)


if __name__ == "__main__":
    unittest.main()
