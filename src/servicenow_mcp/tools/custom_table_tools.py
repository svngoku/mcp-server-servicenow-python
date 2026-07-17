"""
Custom / scoped table tools for the ServiceNow MCP server.

Targets custom tables (scoped ``x_*`` and global ``u_*``) via the Table API:

    /api/now/table/{table_name}

Official docs notes applied here:
- Use the full table API name (e.g. ``x_imev_service_cen_demand``).
- Scoped table names are lowercase and include the application scope prefix.
- Table API access still requires web-service access on the table plus ACLs.
- Common query params: sysparm_query, sysparm_fields, sysparm_limit,
  sysparm_offset, sysparm_display_value, sysparm_exclude_reference_link,
  sysparm_input_display_value.
- System fields prefixed with ``sys_`` are generally not writable via Table API.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Union

import requests
from pydantic import BaseModel, Field, field_validator

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.utils.config import ServerConfig

logger = logging.getLogger(__name__)

# Letters, digits, underscore — covers OOB, u_ global custom, and x_ scoped tables
_TABLE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_SYS_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_NAME_CONTAINS_PATTERN = re.compile(r"^[a-zA-Z0-9_]+$")

_ACL_HINT = (
    "If this is a scoped/custom table, confirm: (1) Allow access to this table "
    "via web services is enabled, (2) the integration user passes table/field ACLs, "
    "and (3) you are using the full lowercase table name (e.g. x_imev_service_cen_demand)."
)


def _validate_table_name(table_name: str) -> str:
    """Normalize and validate a ServiceNow table name."""
    if not table_name or not isinstance(table_name, str):
        raise ValueError("table_name is required")

    normalized = table_name.strip().lower()
    if not _TABLE_NAME_PATTERN.match(normalized):
        raise ValueError(
            f"Invalid table name '{table_name}'. "
            "Use lowercase alphanumeric characters and underscores only "
            "(scoped custom: 'x_imev_service_cen_demand'; global custom: 'u_my_table')."
        )
    return normalized


def _validate_sys_id(sys_id: str) -> str:
    """Validate a ServiceNow sys_id before interpolating it into request URLs."""
    if not sys_id or not isinstance(sys_id, str):
        raise ValueError("sys_id is required")

    normalized = sys_id.strip().lower()
    if any(char in normalized for char in ("/", "?", "#")):
        raise ValueError(
            f"Invalid sys_id '{sys_id}'. "
            "Must not contain URL path or fragment characters (/ ? #)."
        )
    if not _SYS_ID_PATTERN.fullmatch(normalized):
        raise ValueError(
            f"Invalid sys_id '{sys_id}'. "
            "Must be a 32-character hexadecimal identifier."
        )
    return normalized


def _validate_name_contains(value: Optional[str]) -> Optional[str]:
    """Validate name_contains; reject unsupported characters instead of rewriting."""
    if value is None:
        return None

    stripped = value.strip()
    if not stripped:
        return None

    if not _NAME_CONTAINS_PATTERN.fullmatch(stripped):
        raise ValueError(
            f"Invalid name_contains '{value}'. "
            "Use alphanumeric characters and underscores only."
        )
    return stripped


def _is_custom_or_scoped_table(table_name: str) -> bool:
    """Return True for scoped (x_) or global-custom (u_) table names."""
    return table_name.startswith("x_") or table_name.startswith("u_")


def _strip_non_writable_sys_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Remove typically non-writable system fields from create/update payloads.

    ServiceNow auto-manages most ``sys_*`` fields; sending them can cause
    ignored values or update failures. Keep ``sys_id`` out as well (identity
    comes from the URL path on update).
    """
    return {key: value for key, value in data.items() if not key.startswith("sys_")}


def _format_http_error(exc: requests.RequestException, table_name: str) -> str:
    """Build a useful error message, with ACL/web-service hints on 403."""
    status_code: Optional[int] = None
    body_excerpt = ""

    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status_code = exc.response.status_code
        try:
            body_excerpt = str(exc.response.text)[:500]
        except Exception:
            body_excerpt = ""

    message = f"{exc}"
    if status_code is not None:
        message = f"HTTP {status_code}: {exc}"
    if body_excerpt:
        message = f"{message} | response: {body_excerpt}"

    if status_code in (401, 403) or (
        _is_custom_or_scoped_table(table_name) and status_code in (404, 403)
    ):
        message = f"{message} | hint: {_ACL_HINT}"

    return message


class ListCustomTablesParams(BaseModel):
    """Parameters for discovering custom/scoped tables at runtime (dynamic)."""

    name_contains: Optional[str] = Field(
        None,
        description=(
            "Optional substring filter on the table API name "
            "(e.g. 'demand' matches x_imev_service_cen_demand)."
        ),
    )
    include_scoped: bool = Field(
        True,
        description="Include application-scoped tables (name starts with x_)",
    )
    include_global_custom: bool = Field(
        True,
        description="Include global custom tables (name starts with u_)",
    )
    limit: int = Field(50, description="Maximum number of tables to return", ge=1, le=1000)
    offset: int = Field(0, description="Pagination offset", ge=0)

    @field_validator("name_contains")
    @classmethod
    def validate_name_contains(cls, value: Optional[str]) -> Optional[str]:
        return _validate_name_contains(value)


class ListTableRecordsParams(BaseModel):
    """Parameters for listing records from a ServiceNow table (esp. custom/scoped)."""

    table_name: str = Field(
        ...,
        description=(
            "DYNAMIC: any ServiceNow table API name at runtime — not hardcoded. "
            "Pass any scoped (x_...) or custom (u_...) table, e.g. "
            "'x_imev_service_cen_demand' or any other x_/u_ table on the instance."
        ),
    )
    query: Optional[str] = Field(
        None,
        description=(
            "Encoded query (sysparm_query). Case-sensitive field names/operators. "
            "Operators: =, !=, LIKE, STARTSWITH, ENDSWITH. Combine with ^ (AND) "
            "or ^OR (OR). Example: 'active=true^short_descriptionLIKEdemand'."
        ),
    )
    fields: Optional[List[str]] = Field(
        None,
        description=(
            "sysparm_fields: comma-separated columns to return. "
            "Invalid fields are ignored by ServiceNow. ACL-blocked fields are omitted."
        ),
    )
    limit: int = Field(
        10,
        description="sysparm_limit: max records to return (applied before ACL filtering).",
        ge=1,
        le=10000,
    )
    offset: int = Field(0, description="sysparm_offset: pagination start index", ge=0)
    display_value: Optional[str] = Field(
        None,
        description=(
            "sysparm_display_value: 'true' (display), 'false' (raw DB), or 'all' (both). "
            "Default is false."
        ),
    )
    exclude_reference_link: bool = Field(
        True,
        description=(
            "sysparm_exclude_reference_link: when true, omit Table API link objects "
            "on reference fields (cleaner payloads for agents)."
        ),
    )
    order_by: Optional[str] = Field(
        None,
        description=(
            "Order by field appended to sysparm_query as ORDERBY / ORDERBYDESC. "
            "Prefix with '-' for descending (e.g. '-sys_created_on')."
        ),
    )

    @field_validator("table_name")
    @classmethod
    def validate_table_name(cls, value: str) -> str:
        return _validate_table_name(value)


class GetTableRecordParams(BaseModel):
    """Parameters for retrieving one record from a ServiceNow table."""

    table_name: str = Field(
        ...,
        description=(
            "DYNAMIC: any table API name at runtime (x_* scoped, u_* custom, or OOB)."
        ),
    )
    sys_id: str = Field(..., description="sys_id of the record to retrieve")
    fields: Optional[List[str]] = Field(
        None,
        description="sysparm_fields: columns to return",
    )
    display_value: Optional[str] = Field(
        None,
        description="sysparm_display_value: 'true', 'false', or 'all'",
    )
    exclude_reference_link: bool = Field(
        True,
        description="sysparm_exclude_reference_link",
    )

    @field_validator("table_name")
    @classmethod
    def validate_table_name(cls, value: str) -> str:
        return _validate_table_name(value)

    @field_validator("sys_id")
    @classmethod
    def validate_sys_id(cls, value: str) -> str:
        return _validate_sys_id(value)


class CreateTableRecordParams(BaseModel):
    """Parameters for creating a record in a ServiceNow table."""

    table_name: str = Field(
        ...,
        description=(
            "DYNAMIC: any table API name at runtime (x_* scoped, u_* custom, or OOB)."
        ),
    )
    data: Dict[str, Any] = Field(
        ...,
        description=(
            "JSON body of field values. Do not include sys_* system fields; "
            "they are stripped automatically. "
            "Example: {'short_description': 'New demand', 'state': '1'}"
        ),
    )
    display_value: Optional[str] = Field(
        None,
        description="sysparm_display_value for the response payload",
    )
    input_display_value: bool = Field(
        False,
        description=(
            "sysparm_input_display_value: when true, treat input values as display "
            "values (e.g. reference display names, local-timezone dates)."
        ),
    )

    @field_validator("table_name")
    @classmethod
    def validate_table_name(cls, value: str) -> str:
        return _validate_table_name(value)


class UpdateTableRecordParams(BaseModel):
    """Parameters for updating a record in a ServiceNow table."""

    table_name: str = Field(
        ...,
        description=(
            "DYNAMIC: any table API name at runtime (x_* scoped, u_* custom, or OOB)."
        ),
    )
    sys_id: str = Field(..., description="sys_id of the record to update")
    data: Dict[str, Any] = Field(
        ...,
        description=(
            "JSON body of fields to patch. sys_* fields are stripped automatically."
        ),
    )
    display_value: Optional[str] = Field(
        None,
        description="sysparm_display_value for the response payload",
    )
    input_display_value: bool = Field(
        False,
        description="sysparm_input_display_value for interpreting request body values",
    )

    @field_validator("table_name")
    @classmethod
    def validate_table_name(cls, value: str) -> str:
        return _validate_table_name(value)

    @field_validator("sys_id")
    @classmethod
    def validate_sys_id(cls, value: str) -> str:
        return _validate_sys_id(value)


class DeleteTableRecordParams(BaseModel):
    """Parameters for deleting a record from a ServiceNow table."""

    table_name: str = Field(
        ...,
        description=(
            "DYNAMIC: any table API name at runtime (x_* scoped, u_* custom, or OOB)."
        ),
    )
    sys_id: str = Field(..., description="sys_id of the record to delete")

    @field_validator("table_name")
    @classmethod
    def validate_table_name(cls, value: str) -> str:
        return _validate_table_name(value)

    @field_validator("sys_id")
    @classmethod
    def validate_sys_id(cls, value: str) -> str:
        return _validate_sys_id(value)


class TableRecordResponse(BaseModel):
    """Response from custom / scoped table operations."""

    success: bool = Field(..., description="Whether the operation was successful")
    message: str = Field(..., description="Message describing the result")
    table_name: Optional[str] = Field(None, description="Table that was operated on")
    is_custom_or_scoped: Optional[bool] = Field(
        None,
        description="True when table_name starts with x_ (scoped) or u_ (global custom)",
    )
    sys_id: Optional[str] = Field(None, description="sys_id of the affected record")
    record: Optional[Dict[str, Any]] = Field(None, description="Record data when applicable")
    records: Optional[List[Dict[str, Any]]] = Field(
        None, description="List of records when listing"
    )
    count: Optional[int] = Field(None, description="Number of records returned when listing")
    status_code: Optional[int] = Field(None, description="HTTP status code when available")


def _build_query_params(
    *,
    fields: Optional[List[str]] = None,
    query: Optional[str] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    display_value: Optional[str] = None,
    order_by: Optional[str] = None,
    exclude_reference_link: Optional[bool] = None,
    input_display_value: Optional[bool] = None,
) -> Dict[str, Union[str, int]]:
    """Build Table API query parameters from documented sysparm_* options."""
    query_params: Dict[str, Union[str, int]] = {}

    if fields:
        query_params["sysparm_fields"] = ",".join(fields)
    if query:
        query_params["sysparm_query"] = query
    if limit is not None:
        query_params["sysparm_limit"] = str(limit)
    if offset is not None:
        query_params["sysparm_offset"] = str(offset)
    if display_value:
        query_params["sysparm_display_value"] = display_value
    if exclude_reference_link is not None:
        query_params["sysparm_exclude_reference_link"] = (
            "true" if exclude_reference_link else "false"
        )
    if input_display_value is not None:
        query_params["sysparm_input_display_value"] = (
            "true" if input_display_value else "false"
        )
    if order_by:
        order_clause = (
            f"ORDERBYDESC{order_by[1:]}" if order_by.startswith("-") else f"ORDERBY{order_by}"
        )
        existing_query = query_params.get("sysparm_query")
        if existing_query:
            query_params["sysparm_query"] = f"{existing_query}^{order_clause}"
        else:
            query_params["sysparm_query"] = order_clause

    return query_params


def _base_response(
    *,
    success: bool,
    message: str,
    table_name: str,
    **kwargs: Any,
) -> TableRecordResponse:
    return TableRecordResponse(
        success=success,
        message=message,
        table_name=table_name,
        is_custom_or_scoped=_is_custom_or_scoped_table(table_name),
        **kwargs,
    )


def list_custom_tables(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ListCustomTablesParams,
) -> TableRecordResponse:
    """
    Discover custom/scoped tables dynamically from ``sys_db_object``.

    Filters to ``x_*`` (scoped) and/or ``u_*`` (global custom) so callers can
    learn table names at runtime, then pass them into the CRUD tools.
    """
    if not params.include_scoped and not params.include_global_custom:
        return _base_response(
            success=False,
            message="Set include_scoped and/or include_global_custom to true",
            table_name="sys_db_object",
        )

    name_filters: List[str] = []
    if params.include_scoped:
        name_filters.append("nameSTARTSWITHx_")
    if params.include_global_custom:
        name_filters.append("nameSTARTSWITHu_")

    query_parts: List[str] = []
    if len(name_filters) == 1:
        query_parts.append(name_filters[0])
    else:
        query_parts.append("^OR".join(name_filters))

    if params.name_contains:
        # Validated on the params model — reject invalid chars, do not rewrite
        query_parts.append(f"nameLIKE{params.name_contains}")

    query_parts.append("ORDERBYname")
    sysparm_query = "^".join(query_parts)

    api_url = f"{config.api_url}/table/sys_db_object"
    query_params = {
        "sysparm_query": sysparm_query,
        "sysparm_fields": "name,label,super_class,sys_scope,sys_id",
        "sysparm_limit": str(params.limit),
        "sysparm_offset": str(params.offset),
        "sysparm_display_value": "all",
        "sysparm_exclude_reference_link": "true",
    }

    try:
        response = requests.get(
            api_url,
            params=query_params,
            headers=auth_manager.get_headers(),
            timeout=config.timeout,
        )
        response.raise_for_status()
        raw = response.json().get("result", [])

        tables: List[Dict[str, Any]] = []
        for row in raw:
            name = row.get("name")
            if isinstance(name, dict):
                name = name.get("value") or name.get("display_value")
            if not name:
                continue
            label = row.get("label")
            if isinstance(label, dict):
                label = label.get("display_value") or label.get("value")
            scope = row.get("sys_scope")
            if isinstance(scope, dict):
                scope = scope.get("display_value") or scope.get("value")
            tables.append(
                {
                    "name": name,
                    "label": label,
                    "sys_scope": scope,
                    "sys_id": row.get("sys_id")
                    if not isinstance(row.get("sys_id"), dict)
                    else row.get("sys_id", {}).get("value"),
                    "is_scoped": str(name).startswith("x_"),
                    "is_global_custom": str(name).startswith("u_"),
                }
            )

        return _base_response(
            success=True,
            message=(
                f"Found {len(tables)} custom/scoped table(s). "
                "Pass any returned 'name' as table_name to list/get/create/update/delete tools."
            ),
            table_name="sys_db_object",
            records=tables,
            count=len(tables),
            status_code=response.status_code,
        )
    except requests.RequestException as e:
        logger.error(f"Failed to list custom/scoped tables: {e}")
        status = (
            e.response.status_code
            if isinstance(e, requests.HTTPError) and e.response is not None
            else None
        )
        return _base_response(
            success=False,
            message=_format_http_error(e, "sys_db_object"),
            table_name="sys_db_object",
            status_code=status,
        )


def list_table_records(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: ListTableRecordsParams,
) -> TableRecordResponse:
    """
    List or query records from ANY ServiceNow table passed as ``table_name``.

    Dynamic: ``GET /api/now/table/{table_name}`` — table is not hardcoded.
    """
    api_url = f"{config.api_url}/table/{params.table_name}"
    query_params = _build_query_params(
        fields=params.fields,
        query=params.query,
        limit=params.limit,
        offset=params.offset,
        display_value=params.display_value,
        order_by=params.order_by,
        exclude_reference_link=params.exclude_reference_link,
    )

    try:
        response = requests.get(
            api_url,
            params=query_params,
            headers=auth_manager.get_headers(),
            timeout=config.timeout,
        )
        response.raise_for_status()

        result = response.json().get("result", [])
        return _base_response(
            success=True,
            message=f"Found {len(result)} record(s) in table '{params.table_name}'",
            table_name=params.table_name,
            records=result,
            count=len(result),
            status_code=response.status_code,
        )
    except requests.RequestException as e:
        logger.error(f"Failed to list records from table '{params.table_name}': {e}")
        status = (
            e.response.status_code
            if isinstance(e, requests.HTTPError) and e.response is not None
            else None
        )
        return _base_response(
            success=False,
            message=_format_http_error(e, params.table_name),
            table_name=params.table_name,
            status_code=status,
        )


def get_table_record(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: GetTableRecordParams,
) -> TableRecordResponse:
    """
    Get a single record by sys_id.

    ``GET /api/now/table/{table_name}/{sys_id}``
    """
    api_url = f"{config.api_url}/table/{params.table_name}/{params.sys_id}"
    query_params = _build_query_params(
        fields=params.fields,
        display_value=params.display_value,
        exclude_reference_link=params.exclude_reference_link,
    )

    try:
        response = requests.get(
            api_url,
            params=query_params or None,
            headers=auth_manager.get_headers(),
            timeout=config.timeout,
        )
        response.raise_for_status()

        result = response.json().get("result", {})
        return _base_response(
            success=True,
            message=f"Record retrieved from table '{params.table_name}'",
            table_name=params.table_name,
            sys_id=result.get("sys_id", params.sys_id),
            record=result,
            status_code=response.status_code,
        )
    except requests.RequestException as e:
        logger.error(
            f"Failed to get record '{params.sys_id}' from table '{params.table_name}': {e}"
        )
        status = (
            e.response.status_code
            if isinstance(e, requests.HTTPError) and e.response is not None
            else None
        )
        return _base_response(
            success=False,
            message=_format_http_error(e, params.table_name),
            table_name=params.table_name,
            sys_id=params.sys_id,
            status_code=status,
        )


def create_table_record(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: CreateTableRecordParams,
) -> TableRecordResponse:
    """
    Create a record in a ServiceNow table (esp. custom/scoped).

    ``POST /api/now/table/{table_name}``
    """
    payload = _strip_non_writable_sys_fields(params.data or {})
    if not payload:
        return _base_response(
            success=False,
            message=(
                "No writable field data provided for record creation "
                "(empty payload or only sys_* fields)"
            ),
            table_name=params.table_name,
        )

    api_url = f"{config.api_url}/table/{params.table_name}"
    query_params = _build_query_params(
        display_value=params.display_value,
        input_display_value=params.input_display_value,
    )

    try:
        response = requests.post(
            api_url,
            params=query_params or None,
            json=payload,
            headers=auth_manager.get_headers(),
            timeout=config.timeout,
        )
        response.raise_for_status()

        result = response.json().get("result", {})
        return _base_response(
            success=True,
            message=f"Record created successfully in table '{params.table_name}'",
            table_name=params.table_name,
            sys_id=result.get("sys_id"),
            record=result,
            status_code=response.status_code,
        )
    except requests.RequestException as e:
        logger.error(f"Failed to create record in table '{params.table_name}': {e}")
        status = (
            e.response.status_code
            if isinstance(e, requests.HTTPError) and e.response is not None
            else None
        )
        return _base_response(
            success=False,
            message=_format_http_error(e, params.table_name),
            table_name=params.table_name,
            status_code=status,
        )


def update_table_record(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: UpdateTableRecordParams,
) -> TableRecordResponse:
    """
    Update a record in a ServiceNow table (esp. custom/scoped).

    ``PATCH /api/now/table/{table_name}/{sys_id}``
    """
    payload = _strip_non_writable_sys_fields(params.data or {})
    if not payload:
        return _base_response(
            success=False,
            message=(
                "No writable field data provided for record update "
                "(empty payload or only sys_* fields)"
            ),
            table_name=params.table_name,
            sys_id=params.sys_id,
        )

    api_url = f"{config.api_url}/table/{params.table_name}/{params.sys_id}"
    query_params = _build_query_params(
        display_value=params.display_value,
        input_display_value=params.input_display_value,
    )

    try:
        response = requests.patch(
            api_url,
            params=query_params or None,
            json=payload,
            headers=auth_manager.get_headers(),
            timeout=config.timeout,
        )
        response.raise_for_status()

        result = response.json().get("result", {})
        return _base_response(
            success=True,
            message=f"Record updated successfully in table '{params.table_name}'",
            table_name=params.table_name,
            sys_id=result.get("sys_id", params.sys_id),
            record=result,
            status_code=response.status_code,
        )
    except requests.RequestException as e:
        logger.error(
            f"Failed to update record '{params.sys_id}' in table '{params.table_name}': {e}"
        )
        status = (
            e.response.status_code
            if isinstance(e, requests.HTTPError) and e.response is not None
            else None
        )
        return _base_response(
            success=False,
            message=_format_http_error(e, params.table_name),
            table_name=params.table_name,
            sys_id=params.sys_id,
            status_code=status,
        )


def delete_table_record(
    config: ServerConfig,
    auth_manager: AuthManager,
    params: DeleteTableRecordParams,
) -> TableRecordResponse:
    """
    Delete a record from a ServiceNow table (esp. custom/scoped).

    ``DELETE /api/now/table/{table_name}/{sys_id}``
    """
    api_url = f"{config.api_url}/table/{params.table_name}/{params.sys_id}"

    try:
        response = requests.delete(
            api_url,
            headers=auth_manager.get_headers(),
            timeout=config.timeout,
        )
        response.raise_for_status()

        return _base_response(
            success=True,
            message=(
                f"Record '{params.sys_id}' deleted successfully "
                f"from table '{params.table_name}'"
            ),
            table_name=params.table_name,
            sys_id=params.sys_id,
            status_code=response.status_code,
        )
    except requests.RequestException as e:
        logger.error(
            f"Failed to delete record '{params.sys_id}' from table '{params.table_name}': {e}"
        )
        status = (
            e.response.status_code
            if isinstance(e, requests.HTTPError) and e.response is not None
            else None
        )
        return _base_response(
            success=False,
            message=_format_http_error(e, params.table_name),
            table_name=params.table_name,
            sys_id=params.sys_id,
            status_code=status,
        )
