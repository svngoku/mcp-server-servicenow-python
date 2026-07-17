"""
Tests for ServiceNow custom / scoped table tools.
"""

import unittest
from unittest.mock import MagicMock, patch

import requests

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.tools.custom_table_tools import (
    CreateTableRecordParams,
    DeleteTableRecordParams,
    GetTableRecordParams,
    ListCustomTablesParams,
    ListTableRecordsParams,
    UpdateTableRecordParams,
    create_table_record,
    delete_table_record,
    get_table_record,
    list_custom_tables,
    list_table_records,
    update_table_record,
)
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig


class TestCustomTableTools(unittest.TestCase):
    """Test cases for custom / scoped table CRUD tools."""

    def setUp(self):
        self.auth_config = AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username="test", password="test"),
        )
        self.config = ServerConfig(
            instance_url="https://example.service-now.com",
            auth=self.auth_config,
            timeout=30,
        )
        self.auth_manager = MagicMock(spec=AuthManager)
        self.auth_manager.get_headers.return_value = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": "Basic dGVzdDp0ZXN0",
        }
        self.custom_table = "x_imev_service_cen_demand"
        self.sys_id = "0123456789abcdef0123456789abcdef"

    def test_invalid_table_name_rejected(self):
        with self.assertRaises(ValueError):
            ListTableRecordsParams(table_name="../etc/passwd")

    def test_invalid_sys_id_rejected(self):
        for bad in ("", "abc123", "missing", "abc/def", "abc?x=1", "abc#frag", "g" * 32):
            with self.subTest(sys_id=bad):
                with self.assertRaises(ValueError):
                    GetTableRecordParams(table_name=self.custom_table, sys_id=bad)
                with self.assertRaises(ValueError):
                    UpdateTableRecordParams(
                        table_name=self.custom_table,
                        sys_id=bad,
                        data={"state": "2"},
                    )
                with self.assertRaises(ValueError):
                    DeleteTableRecordParams(table_name=self.custom_table, sys_id=bad)

    def test_sys_id_normalized_to_lowercase(self):
        params = GetTableRecordParams(
            table_name=self.custom_table,
            sys_id="0123456789ABCDEF0123456789ABCDEF",
        )
        self.assertEqual(params.sys_id, self.sys_id)

    def test_invalid_name_contains_rejected(self):
        with self.assertRaises(ValueError):
            ListCustomTablesParams(name_contains="foo-bar")
        with self.assertRaises(ValueError):
            ListCustomTablesParams(name_contains="foo bar")

    def test_table_name_normalized_to_lowercase(self):
        params = ListTableRecordsParams(table_name="X_IMEV_SERVICE_CEN_DEMAND", limit=1)
        self.assertEqual(params.table_name, "x_imev_service_cen_demand")

    def test_arbitrary_scoped_table_names_accepted(self):
        """Any x_* / u_* name works — not limited to a fixed table."""
        for name in (
            "x_imev_service_cen_demand",
            "x_acme_legal_request",
            "u_my_global_custom",
            "incident",
        ):
            params = ListTableRecordsParams(table_name=name, limit=1)
            self.assertEqual(params.table_name, name)

    @patch("servicenow_mcp.tools.custom_table_tools.requests.get")
    def test_list_uses_runtime_table_in_url(self, mock_get):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"result": []}
        mock_get.return_value = mock_response

        other = "x_acme_other_table"
        list_table_records(
            self.config,
            self.auth_manager,
            ListTableRecordsParams(table_name=other, limit=1),
        )
        self.assertEqual(
            mock_get.call_args[0][0],
            f"{self.config.api_url}/table/{other}",
        )

    @patch("servicenow_mcp.tools.custom_table_tools.requests.get")
    def test_list_custom_tables_discovery(self, mock_get):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "result": [
                {"name": "x_imev_service_cen_demand", "label": "Demand", "sys_id": "1"},
                {"name": "u_custom_thing", "label": "Thing", "sys_id": "2"},
            ]
        }
        mock_get.return_value = mock_response

        result = list_custom_tables(
            self.config,
            self.auth_manager,
            ListCustomTablesParams(limit=50),
        )
        self.assertTrue(result.success)
        self.assertEqual(result.count, 2)
        self.assertEqual(
            mock_get.call_args[0][0],
            f"{self.config.api_url}/table/sys_db_object",
        )
        query = mock_get.call_args[1]["params"]["sysparm_query"]
        self.assertIn("nameSTARTSWITHx_", query)
        self.assertIn("nameSTARTSWITHu_", query)

    @patch("servicenow_mcp.tools.custom_table_tools.requests.get")
    def test_list_table_records_success(self, mock_get):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "result": [
                {"sys_id": "abc123", "number": "DEM0001", "short_description": "Demand 1"},
            ]
        }
        mock_get.return_value = mock_response

        params = ListTableRecordsParams(
            table_name=self.custom_table,
            limit=1,
            query="active=true",
        )
        result = list_table_records(self.config, self.auth_manager, params)

        self.assertTrue(result.success)
        self.assertTrue(result.is_custom_or_scoped)
        self.assertEqual(result.count, 1)
        self.assertEqual(result.table_name, self.custom_table)
        self.assertEqual(result.records[0]["number"], "DEM0001")

        mock_get.assert_called_once()
        call_args = mock_get.call_args
        self.assertEqual(
            call_args[0][0],
            f"{self.config.api_url}/table/{self.custom_table}",
        )
        self.assertEqual(call_args[1]["params"]["sysparm_limit"], "1")
        self.assertEqual(call_args[1]["params"]["sysparm_query"], "active=true")
        self.assertEqual(call_args[1]["params"]["sysparm_exclude_reference_link"], "true")

    @patch("servicenow_mcp.tools.custom_table_tools.requests.get")
    def test_list_table_records_with_order_by_desc(self, mock_get):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"result": []}
        mock_get.return_value = mock_response

        params = ListTableRecordsParams(
            table_name=self.custom_table,
            query="active=true",
            order_by="-sys_created_on",
        )
        list_table_records(self.config, self.auth_manager, params)

        query = mock_get.call_args[1]["params"]["sysparm_query"]
        self.assertIn("active=true", query)
        self.assertIn("ORDERBYDESCsys_created_on", query)

    @patch("servicenow_mcp.tools.custom_table_tools.requests.get")
    def test_list_table_records_failure(self, mock_get):
        mock_get.side_effect = requests.RequestException("connection error")

        params = ListTableRecordsParams(table_name=self.custom_table, limit=1)
        result = list_table_records(self.config, self.auth_manager, params)

        self.assertFalse(result.success)
        self.assertIn("connection error", result.message)

    @patch("servicenow_mcp.tools.custom_table_tools.requests.get")
    def test_list_table_records_forbidden_includes_acl_hint(self, mock_get):
        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.text = '{"error":{"message":"Operation Failed","detail":"ACL"}}'
        http_error = requests.HTTPError("403 Client Error", response=mock_response)
        mock_response.raise_for_status.side_effect = http_error
        mock_get.return_value = mock_response

        params = ListTableRecordsParams(table_name=self.custom_table, limit=1)
        result = list_table_records(self.config, self.auth_manager, params)

        self.assertFalse(result.success)
        self.assertEqual(result.status_code, 403)
        self.assertIn("Allow access to this table via web services", result.message)

    @patch("servicenow_mcp.tools.custom_table_tools.requests.get")
    def test_get_table_record_success(self, mock_get):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "result": {
                "sys_id": self.sys_id,
                "number": "DEM0001",
                "short_description": "Demand 1",
            }
        }
        mock_get.return_value = mock_response

        params = GetTableRecordParams(table_name=self.custom_table, sys_id=self.sys_id)
        result = get_table_record(self.config, self.auth_manager, params)

        self.assertTrue(result.success)
        self.assertEqual(result.sys_id, self.sys_id)
        self.assertEqual(result.record["number"], "DEM0001")
        self.assertEqual(
            mock_get.call_args[0][0],
            f"{self.config.api_url}/table/{self.custom_table}/{self.sys_id}",
        )

    @patch("servicenow_mcp.tools.custom_table_tools.requests.post")
    def test_create_table_record_success(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "result": {
                "sys_id": "fedcba9876543210fedcba9876543210",
                "number": "DEM0002",
                "short_description": "New demand",
            }
        }
        mock_post.return_value = mock_response

        params = CreateTableRecordParams(
            table_name=self.custom_table,
            data={
                "short_description": "New demand",
                "state": "1",
                "sys_created_by": "admin",  # should be stripped
            },
        )
        result = create_table_record(self.config, self.auth_manager, params)

        self.assertTrue(result.success)
        self.assertEqual(result.sys_id, "fedcba9876543210fedcba9876543210")
        self.assertEqual(result.record["number"], "DEM0002")
        self.assertEqual(
            mock_post.call_args[0][0],
            f"{self.config.api_url}/table/{self.custom_table}",
        )
        self.assertEqual(
            mock_post.call_args[1]["json"],
            {"short_description": "New demand", "state": "1"},
        )
        self.assertEqual(
            mock_post.call_args[1]["params"]["sysparm_input_display_value"],
            "false",
        )

    def test_create_table_record_empty_data(self):
        params = CreateTableRecordParams(table_name=self.custom_table, data={})
        result = create_table_record(self.config, self.auth_manager, params)
        self.assertFalse(result.success)
        self.assertIn("No writable field data", result.message)

    def test_create_table_record_only_sys_fields(self):
        params = CreateTableRecordParams(
            table_name=self.custom_table,
            data={"sys_id": "abc", "sys_created_on": "2024-01-01"},
        )
        result = create_table_record(self.config, self.auth_manager, params)
        self.assertFalse(result.success)
        self.assertIn("sys_*", result.message)

    @patch("servicenow_mcp.tools.custom_table_tools.requests.patch")
    def test_update_table_record_success(self, mock_patch):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "result": {
                "sys_id": self.sys_id,
                "state": "2",
            }
        }
        mock_patch.return_value = mock_response

        params = UpdateTableRecordParams(
            table_name=self.custom_table,
            sys_id=self.sys_id,
            data={"state": "2", "sys_updated_by": "admin"},
        )
        result = update_table_record(self.config, self.auth_manager, params)

        self.assertTrue(result.success)
        self.assertEqual(result.sys_id, self.sys_id)
        self.assertEqual(
            mock_patch.call_args[0][0],
            f"{self.config.api_url}/table/{self.custom_table}/{self.sys_id}",
        )
        self.assertEqual(mock_patch.call_args[1]["json"], {"state": "2"})

    @patch("servicenow_mcp.tools.custom_table_tools.requests.delete")
    def test_delete_table_record_success(self, mock_delete):
        mock_response = MagicMock()
        mock_response.status_code = 204
        mock_response.raise_for_status.return_value = None
        mock_delete.return_value = mock_response

        params = DeleteTableRecordParams(table_name=self.custom_table, sys_id=self.sys_id)
        result = delete_table_record(self.config, self.auth_manager, params)

        self.assertTrue(result.success)
        self.assertIn("deleted successfully", result.message)
        self.assertEqual(
            mock_delete.call_args[0][0],
            f"{self.config.api_url}/table/{self.custom_table}/{self.sys_id}",
        )

    @patch("servicenow_mcp.tools.custom_table_tools.requests.delete")
    def test_delete_table_record_failure(self, mock_delete):
        mock_delete.side_effect = requests.RequestException("not found")

        params = DeleteTableRecordParams(
            table_name=self.custom_table,
            sys_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )
        result = delete_table_record(self.config, self.auth_manager, params)

        self.assertFalse(result.success)
        self.assertIn("not found", result.message)


if __name__ == "__main__":
    unittest.main()
