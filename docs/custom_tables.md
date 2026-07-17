# Custom / Scoped Table Tools in ServiceNow MCP

**Dynamic by design:** CRUD tools accept any `table_name` string at runtime and call
`/api/now/table/{table_name}`. Nothing is hardcoded to a specific table
(including `x_imev_service_cen_demand` — that name is only an example).

Oriented to **custom and scoped tables** (`x_*` application-scoped,
`u_*` global custom), while still accepting any valid Table API table name.

Endpoint pattern (official Table API):

```text
GET|POST /api/now/table/{table_name}
GET|PATCH|DELETE /api/now/table/{table_name}/{sys_id}
```

Example for a scoped custom table:

```text
GET /api/now/table/x_imev_service_cen_demand?sysparm_limit=1
```

## Docs findings applied

From ServiceNow Table API / scoped-app guidance:

| Topic | Guidance |
|-------|----------|
| URL | `/api/now/table/{tableName}` — use the **full** API table name |
| Scoped naming | `x_[company]_[app]_[table]` (lowercase) |
| Global custom | Typically `u_*` |
| Web services | Table must allow web-service access or requests return **403** |
| ACLs | Table + field ACLs apply; unauthorized fields are omitted from responses |
| Writable fields | Most `sys_*` fields are system-managed and not writable via Table API |
| Query params | `sysparm_query`, `sysparm_fields`, `sysparm_limit`, `sysparm_offset`, `sysparm_display_value`, `sysparm_exclude_reference_link`, `sysparm_input_display_value` |
| Ordering | Append `ORDERBY` / `ORDERBYDESC` inside `sysparm_query` |

Use `list_custom_tables` to discover names, then `get_table_schema` for columns.

## Tools

### list_custom_tables

Discover `x_*` / `u_*` tables from `sys_db_object` at runtime.

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| name_contains | string | No | Substring filter on API name |
| include_scoped | bool | No | Include `x_*` (default true) |
| include_global_custom | bool | No | Include `u_*` (default true) |
| limit | int | No | Max tables (default 50) |
| offset | int | No | Pagination offset |

### list_table_records

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| table_name | string | Yes | **Any** table API name at runtime |
| query | string | No | Encoded `sysparm_query` |
| fields | string[] | No | `sysparm_fields` |
| limit | int | No | `sysparm_limit` (default 10) |
| offset | int | No | `sysparm_offset` |
| display_value | string | No | `true` / `false` / `all` |
| exclude_reference_link | bool | No | Default `true` (cleaner payloads) |
| order_by | string | No | Field; prefix `-` for descending |

Example (arbitrary scoped table):

```json
{
  "table_name": "x_imev_service_cen_demand",
  "limit": 1
}
```

Same tool works for any other table by changing `table_name` only.

### get_table_record / create_table_record / update_table_record / delete_table_record

Same pattern: pass any `table_name` + `sys_id` / `data` as needed. `sys_*` keys are stripped on write.

## Recommended workflow

1. `list_custom_tables` (optional) to discover scoped/custom names.
2. `get_table_schema` with the chosen table name.
3. `list_table_records` / `get_table_record` to read.
4. `create_table_record` / `update_table_record` / `delete_table_record` to write.

## Tool package

```bash
MCP_TOOL_PACKAGE=custom_tables
```

Also included in `full` and `schema_manager`.

## Troubleshooting 403 / empty results

1. On the table record: enable **Allow access to this table via web services**.
2. Ensure the integration user has table/field ACLs (create/read/write/delete as needed).
3. Use the full lowercase scoped name (`x_...`), not the label.
4. Prefer `sysparm_fields` to request only columns the user can read.
