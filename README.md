# InvenTreeMCP

[![PyPI](https://img.shields.io/pypi/v/inventree-mcp)](https://pypi.org/project/inventree-mcp/)
[![CI](https://github.com/inventree/inventree-mcp/actions/workflows/ci.yaml/badge.svg)](https://github.com/inventree/inventree-mcp/actions/workflows/ci.yaml)
[![codecov](https://codecov.io/gh/inventree/inventree-mcp/graph/badge.svg)](https://codecov.io/gh/inventree/inventree-mcp)

An MCP (Model Context Protocol) server for InvenTree, exposed as an InvenTree plugin. It lets MCP
clients (Claude, other MCP-aware agents) query InvenTree inventory data over a Streamable HTTP
endpoint.

## Design

Every tool is a thin wrapper around InvenTree's own REST API view classes (see
[`inventree_mcp/proxy.py`](inventree_mcp/proxy.py)), dispatched as the authenticated caller - MCP
requests go through exactly the same permission checks, filtering, and serialization as the regular
REST API. Tool code never queries the Django ORM directly.

Currently read-only - see [Available tools](#available-tools). Once write tools land, the
`MCP_READ_ONLY` setting (see Configuration) will block them by default regardless of the calling
user's permissions.

Each tool's `outputSchema` and filter/ordering options are derived live from InvenTree's own
serializers and views (not hand-maintained), so they can't drift as InvenTree evolves. Call
`describe_filters(resource)` to see what's available for a given resource. The set of tools an MCP
client sees is also filtered to what the calling user can actually use - though every call is still
permission-checked in full regardless of what was advertised.

## Available tools

Each supported model has a `list_*` tool (search, filter, sort, paginate) and a `get_*` tool (one
record by ID) - except the part pricing summary, which has only a `get_*` tool. Pass the resource name to `describe_filters` to see that model's search fields,
filters, ordering fields, and optional fields.

| Model | Tools | `describe_filters` resource | Notes |
| --- | --- | --- | --- |
| Part | `list_parts`, `get_part` | `part` | |
| Part category | `list_categories`, `get_category` | `category` | |
| BOM item | `list_bom_items`, `get_bom_item` | `bom_item` | |
| BOM substitute | `list_bom_substitutes`, `get_bom_substitute` | `bom_substitute` | |
| Stock item | `list_stock_items`, `get_stock_item` | `stock` | |
| Stock location | `list_locations`, `get_location` | `location` | |
| Stock tracking entry | `list_stock_tracking`, `get_stock_tracking` | `stock_tracking` | Unavailable from InvenTree API v566, which removed stock tracking in favour of the audit log |
| Part test template | `list_part_test_templates`, `get_part_test_template` | `part_test_template` | Includes tests inherited from template parts |
| Stock test result | `list_stock_test_results`, `get_stock_test_result` | `stock_test_result` | |
| Company | `list_companies`, `get_company` | `company` | |
| Contact | `list_contacts`, `get_contact` | `contact` | |
| Address | `list_addresses`, `get_address` | `address` | |
| Manufacturer part | `list_manufacturer_parts`, `get_manufacturer_part` | `manufacturer_part` | |
| Supplier part | `list_supplier_parts`, `get_supplier_part` | `supplier_part` | |
| Purchase order | `list_purchase_orders`, `get_purchase_order` | `purchase_order` | |
| Purchase order line | `list_purchase_order_lines`, `get_purchase_order_line` | `purchase_order_line` | |
| Sales order | `list_sales_orders`, `get_sales_order` | `sales_order` | |
| Sales order line | `list_sales_order_lines`, `get_sales_order_line` | `sales_order_line` | |
| Sales order allocation | `list_sales_order_allocations`, `get_sales_order_allocation` | `sales_order_allocation` | |
| Return order | `list_return_orders`, `get_return_order` | `return_order` | |
| Return order line | `list_return_order_lines`, `get_return_order_line` | `return_order_line` | |
| Build order | `list_build_orders`, `get_build_order` | `build_order` | |
| Build line | `list_build_lines`, `get_build_line` | `build_line` | |
| Build item (allocation) | `list_build_items`, `get_build_item` | `build_item` | |
| Attachment | `list_attachments`, `get_attachment` | `attachment` | Any model's attachments |
| Parameter | `list_parameters`, `get_parameter` | `parameter` | Any model's parameters |
| Parameter template | `list_parameter_templates`, `get_parameter_template` | `parameter_template` | |
| Part pricing summary | `get_part_pricing` | `part_pricing` | Cached min/max cost and price ranges per source; needs the pricing role (part role before InvenTree 1.7) |
| Sale price break | `list_part_sale_price_breaks`, `get_part_sale_price_break` | `sale_price_break` | Needs the pricing role (part role before InvenTree 1.7) |
| Internal price break | `list_part_internal_price_breaks`, `get_part_internal_price_break` | `internal_price_break` | Needs the pricing role (part role before InvenTree 1.7) |
| Supplier price break | `list_supplier_price_breaks`, `get_supplier_price_break` | `supplier_price_break` | List by `part` to compare suppliers |
| Project code | `list_project_codes`, `get_project_code` | `project_code` | |
| Report template | `list_report_templates`, `get_report_template` | `report_template` | Listing and reading only - not printing |
| Label template | `list_label_templates`, `get_label_template` | `label_template` | Listing and reading only - not printing |
| Audit log entry | `list_audit_log`, `get_audit_log_entry` | `audit_log` | Staff users only; requires InvenTree 1.7.0 or later |

Two utility tools don't read records:

| Tool | Purpose |
| --- | --- |
| `describe_filters(resource)` | Describe a resource's search fields, filters, ordering fields, and optional fields |
| `make_web_link(model_type, model_id)` | Build a link to a record's page in the InvenTree web UI - for parts, categories, stock items, locations, companies, manufacturer and supplier parts, and purchase, sales, return and build orders |

## Setup

### 1. Install the plugin

Install via the InvenTree plugin manager, or via pip:

```bash
pip install inventree-mcp
```

Then enable the plugin under **Admin > Plugins**, and configure its settings (see
Configuration below).

### 2. Create a token for your MCP client

Create an InvenTree API token for your MCP client.

### 3. Configure your MCP client

The endpoint is `<your-inventree-server>/plugin/inventree-mcp/mcp/`, using Streamable HTTP
transport with an `Authorization: Token <token>` header.

For a client that supports remote Streamable HTTP servers directly, add:

```json
{
  "mcpServers": {
    "inventree": {
      "url": "https://<your-inventree-server>/plugin/inventree-mcp/mcp/",
      "headers": {
        "Authorization": "Token <your-api-token>"
      }
    }
  }
}
```

For a client that only supports local (stdio) servers, bridge it with
[`mcp-remote`](https://www.npmjs.com/package/mcp-remote)

*Note: You will need to have node available on your system path*

```json
{
  "mcpServers": {
    "inventree": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote@latest",
        "https://<your-inventree-server>/plugin/inventree-mcp/mcp/",
        "--header",
        "Authorization: Token <your-api-token>"
      ]
    }
  }
}
```

*Note: On Windows, you may need to substitute `npx` with `C:\\PROGRA~1\\nodejs\\npx.cmd` in the command field.*

In a setup where the server is running a self-signed certificate, you may need to use the following `env` arguments to disable certificate verification:

```json
"args": [
  ...
],
"env": {
  "NODE_TLS_REJECT_UNAUTHORIZED": "0"
}
```

## Configuration

Under **Settings > Plugin Settings**:

- **Require Authentication** (`REQUIRE_AUTH`, default `True`): reject unauthenticated requests.
  Only disable for local testing.
- **Read Only** (`MCP_READ_ONLY`, default `True`): block all write actions via MCP, regardless of
  the calling user's permissions. A plugin-wide kill switch, independent of per-user roles.

## Authentication

Access follows the calling user's normal InvenTree role assignments. Supported auth methods:

- An InvenTree API token: `Authorization: Token <token>`.
- Basic auth (username/password).
- An OAuth2 bearer token: `Authorization: Bearer <token>`. A scoped token (e.g. `r:view:part`)
  narrows access *below* the underlying user's roles - useful for issuing an agent a tightly-scoped
  token without creating a separate low-privilege user.

Session/cookie auth is not supported (not meaningful for a machine client).
