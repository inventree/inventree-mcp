"""Attach dynamically-derived output schemas to registered MCP tools.

MCPServer only derives a tool's outputSchema from its Python return type
annotation (see schema_introspection.py's module docstring for why that
doesn't work for us). There's no public MCPServer API to supply a schema
directly - @mcp.tool() / mcp.add_tool() only accept a `structured_output`
bool, not a schema override - so this reaches into the tool registry after
normal registration and sets Tool.fn_metadata.output_schema directly.

Tool.output_schema is a @cached_property reading fn_metadata.output_schema,
so this only works if it runs before anything has read a given tool's
output_schema for the first time - true here, since apply() runs at import
time (see mcp_server.py), before any real request can occur. This is pinned
to current MCPServer internals (_tool_manager, fn_metadata); re-verify by
hand if the `mcp` package version changes.

fn_metadata.output_model must also be set alongside output_schema: MCPServer
validates every *actual* tool result against output_model at call time
(func_metadata.py's convert_result(), independent of what output_schema
merely declares), and asserts if a schema is set with no model - a real
tool call raises "Output model must be set if output schema is defined"
otherwise. We deliberately use a fully permissive RootModel[dict[str, Any]]
here rather than a model matching our inferred schema field-for-field:
schema_introspection's mapping is a best-effort translation, not guaranteed
exact, and validating real InvenTree API responses against our own
possibly-imperfect guess could reject genuinely correct data. The declared
outputSchema (informative, shown to clients) and the runtime validation
model (permissive, never rejects real data) are deliberately decoupled.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from build.serializers import BuildItemSerializer, BuildLineSerializer, BuildSerializer
from common.serializers import (
    AttachmentSerializer,
    ParameterSerializer,
    ParameterTemplateSerializer,
    ProjectCodeSerializer,
)
from company.serializers import (
    AddressSerializer,
    CompanySerializer,
    ContactSerializer,
    ManufacturerPartSerializer,
    SupplierPartSerializer,
    SupplierPriceBreakSerializer,
)
from order.serializers import (
    PurchaseOrderLineItemSerializer,
    PurchaseOrderSerializer,
    ReturnOrderLineItemSerializer,
    ReturnOrderSerializer,
    SalesOrderAllocationSerializer,
    SalesOrderLineItemSerializer,
    SalesOrderSerializer,
)
from part.serializers import (
    BomItemSerializer,
    BomItemSubstituteSerializer,
    CategorySerializer,
    PartSerializer,
    PartTestTemplateSerializer,
)
from pydantic import RootModel
from report.serializers import LabelTemplateSerializer, ReportTemplateSerializer
from stock.serializers import (
    LocationSerializer,
    StockItemSerializer,
    StockItemTestResultSerializer,
)

from .mcp_server import mcp
from .schema_introspection import paginated_schema, serializer_schema

_PERMISSIVE_OUTPUT_MODEL = RootModel[dict[str, Any]]


# The part pricing serializers moved here in InvenTree 1.7.0 (core PR
# #13034) - newest first, same as tools/pricing.py's PRICING_VIEW_MODULES.
_PRICING_SERIALIZER_MODULES = ("pricing.serializers", "part.serializers")


def _optional_schemas(
    module_path: str | tuple[str, ...],
    class_name: str,
    list_tool: str | None,
    get_tool: str,
) -> dict[str, dict[str, Any]]:
    """Output schemas for a list/get tool pair whose serializer may not exist.

    For serializers that only exist on some InvenTree core versions - a
    module-level import (as for every serializer above) would break plugin
    load entirely where it's missing. Falls back to an unconstrained object
    schema there; the tools themselves report as unavailable via
    view_resolution.resolve_view(). Covers:

    - audit.serializers.AuditLogEntrySerializer: the 'audit' app only
      exists from InvenTree 1.7.0.
    - stock.serializers.StockTrackingSerializer: removed from newer
      InvenTree core versions, along with the StockItemTracking model.
    - The part pricing serializers, which moved from part.serializers to
      pricing.serializers in InvenTree 1.7.0 - pass a tuple of modules,
      newest first, and the first one that has the class is used.

    list_tool is None for a resource with only a get tool.
    """
    module_paths = (module_path,) if isinstance(module_path, str) else module_path
    serializer_class = None
    for path in module_paths:
        try:
            serializer_class = getattr(import_module(path), class_name)
            break
        except (ImportError, AttributeError):
            continue

    if serializer_class is None:
        schemas = {get_tool: {"type": "object"}}
        if list_tool is not None:
            schemas[list_tool] = {"type": "object"}
        return schemas

    schemas = {get_tool: serializer_schema(serializer_class)}
    if list_tool is not None:
        schemas[list_tool] = paginated_schema(serializer_class)
    return schemas


_OUTPUT_SCHEMAS = {
    "list_parts": paginated_schema(PartSerializer),
    "get_part": serializer_schema(PartSerializer),
    "list_categories": paginated_schema(CategorySerializer),
    "get_category": serializer_schema(CategorySerializer),
    "list_stock_items": paginated_schema(StockItemSerializer),
    "get_stock_item": serializer_schema(StockItemSerializer),
    "list_locations": paginated_schema(LocationSerializer),
    "get_location": serializer_schema(LocationSerializer),
    "list_purchase_orders": paginated_schema(PurchaseOrderSerializer),
    "get_purchase_order": serializer_schema(PurchaseOrderSerializer),
    "list_purchase_order_lines": paginated_schema(PurchaseOrderLineItemSerializer),
    "get_purchase_order_line": serializer_schema(PurchaseOrderLineItemSerializer),
    "list_sales_orders": paginated_schema(SalesOrderSerializer),
    "get_sales_order": serializer_schema(SalesOrderSerializer),
    "list_sales_order_lines": paginated_schema(SalesOrderLineItemSerializer),
    "get_sales_order_line": serializer_schema(SalesOrderLineItemSerializer),
    "list_sales_order_allocations": paginated_schema(SalesOrderAllocationSerializer),
    "get_sales_order_allocation": serializer_schema(SalesOrderAllocationSerializer),
    "list_build_orders": paginated_schema(BuildSerializer),
    "get_build_order": serializer_schema(BuildSerializer),
    "list_build_lines": paginated_schema(BuildLineSerializer),
    "get_build_line": serializer_schema(BuildLineSerializer),
    "list_build_items": paginated_schema(BuildItemSerializer),
    "get_build_item": serializer_schema(BuildItemSerializer),
    "list_companies": paginated_schema(CompanySerializer),
    "get_company": serializer_schema(CompanySerializer),
    "list_contacts": paginated_schema(ContactSerializer),
    "get_contact": serializer_schema(ContactSerializer),
    "list_addresses": paginated_schema(AddressSerializer),
    "get_address": serializer_schema(AddressSerializer),
    "list_manufacturer_parts": paginated_schema(ManufacturerPartSerializer),
    "get_manufacturer_part": serializer_schema(ManufacturerPartSerializer),
    "list_supplier_parts": paginated_schema(SupplierPartSerializer),
    "get_supplier_part": serializer_schema(SupplierPartSerializer),
    "list_bom_items": paginated_schema(BomItemSerializer),
    "get_bom_item": serializer_schema(BomItemSerializer),
    "list_bom_substitutes": paginated_schema(BomItemSubstituteSerializer),
    "get_bom_substitute": serializer_schema(BomItemSubstituteSerializer),
    "list_attachments": paginated_schema(AttachmentSerializer),
    "get_attachment": serializer_schema(AttachmentSerializer),
    "list_parameters": paginated_schema(ParameterSerializer),
    "get_parameter": serializer_schema(ParameterSerializer),
    "list_parameter_templates": paginated_schema(ParameterTemplateSerializer),
    "get_parameter_template": serializer_schema(ParameterTemplateSerializer),
    "list_return_orders": paginated_schema(ReturnOrderSerializer),
    "get_return_order": serializer_schema(ReturnOrderSerializer),
    "list_return_order_lines": paginated_schema(ReturnOrderLineItemSerializer),
    "get_return_order_line": serializer_schema(ReturnOrderLineItemSerializer),
    **_optional_schemas(
        "stock.serializers",
        "StockTrackingSerializer",
        "list_stock_tracking",
        "get_stock_tracking",
    ),
    "list_part_test_templates": paginated_schema(PartTestTemplateSerializer),
    "get_part_test_template": serializer_schema(PartTestTemplateSerializer),
    "list_stock_test_results": paginated_schema(StockItemTestResultSerializer),
    "get_stock_test_result": serializer_schema(StockItemTestResultSerializer),
    "list_project_codes": paginated_schema(ProjectCodeSerializer),
    "get_project_code": serializer_schema(ProjectCodeSerializer),
    **_optional_schemas(
        _PRICING_SERIALIZER_MODULES,
        "PartPricingSerializer",
        None,
        "get_part_pricing",
    ),
    **_optional_schemas(
        _PRICING_SERIALIZER_MODULES,
        "PartSalePriceSerializer",
        "list_part_sale_price_breaks",
        "get_part_sale_price_break",
    ),
    **_optional_schemas(
        _PRICING_SERIALIZER_MODULES,
        "PartInternalPriceSerializer",
        "list_part_internal_price_breaks",
        "get_part_internal_price_break",
    ),
    "list_supplier_price_breaks": paginated_schema(SupplierPriceBreakSerializer),
    "get_supplier_price_break": serializer_schema(SupplierPriceBreakSerializer),
    "list_report_templates": paginated_schema(ReportTemplateSerializer),
    "get_report_template": serializer_schema(ReportTemplateSerializer),
    "list_label_templates": paginated_schema(LabelTemplateSerializer),
    "get_label_template": serializer_schema(LabelTemplateSerializer),
    **_optional_schemas(
        "audit.serializers",
        "AuditLogEntrySerializer",
        "list_audit_log",
        "get_audit_log_entry",
    ),
    "make_web_link": {
        "type": "object",
        "properties": {
            "web_url": {"type": ["string", "null"], "format": "uri"},
            "error": {"type": "string"},
        },
    },
}


def apply() -> None:
    """Attach each tool's computed output schema to its registered Tool object."""
    for name, schema in _OUTPUT_SCHEMAS.items():
        tool = mcp._tool_manager.get_tool(name)
        if tool is not None:
            tool.fn_metadata.output_schema = schema
            tool.fn_metadata.output_model = _PERMISSIVE_OUTPUT_MODEL
