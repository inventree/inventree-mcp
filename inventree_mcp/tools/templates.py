"""MCP tools for querying InvenTree report and label templates.

Report templates render a document (PDF) for a record - e.g. a purchase
order or a build order's traveller - and label templates render a label for
one, such as a stock item or a location. Each template targets one model
type and may further restrict which records of that type it applies to (its
`filters` field).

Read-only: these tools list and inspect templates, they don't print. Read
access needs no dedicated role - any authenticated user can read templates
(only staff may change them) - and an OAuth2 token needs only the general
'g:read' scope.

The `template` field of each result is the media URL of the template source
file, not its contents.

`model_type` here is the lowercase model class name (e.g. "stockitem",
"purchaseorder") - not the "app_label.modelname" form list_parameters uses,
nor the short form list_attachments uses.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..mcp_server import mcp
from ..proxy import call_view
from ..view_resolution import resolve_view
from ._common import build_query_params


def _template_list_params(
    search: str | None,
    model_type: str | None,
    items: list[int] | None,
    enabled: bool | None,
    ordering: str | None,
    filters: dict[str, Any] | None,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    base: dict[str, Any] = {}

    if search is not None:
        base["search"] = search
    if model_type is not None:
        base["model_type"] = model_type
    if items:
        # Core silently ignores `items` without `model_type` (it can't tell
        # which table the IDs refer to), which would return every template
        # instead of only the matching ones - reject that instead.
        if model_type is None:
            raise ToolError(
                "`items` needs `model_type` too, naming the kind of record the "
                "IDs belong to (e.g. model_type='stockitem')."
            )
        base["items"] = ",".join(str(int(item)) for item in items)
    if enabled is not None:
        base["enabled"] = enabled
    if ordering is not None:
        base["ordering"] = ordering

    return build_query_params(base, filters, limit, offset)


@mcp.tool()
async def list_report_templates(
    search: str | None = None,
    model_type: str | None = None,
    items: list[int] | None = None,
    enabled: bool | None = None,
    ordering: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """List report templates (PDF documents rendered for a record).

    Returns a paginated envelope: {count, next, previous, results}. Each
    entry in `results` has the same shape as get_report_template's return
    value - use its `pk` field with get_report_template to fetch full detail
    for one of them.

    To find which reports can be produced for particular records, pass both
    `model_type` and `items`, e.g. model_type="purchaseorder", items=[12]
    returns only templates whose own filters accept purchase order 12.

    Args:
        search: free-text search against name/description.
        model_type: only templates for this kind of record - the lowercase
            model class name, e.g. "part", "stockitem", "build",
            "purchaseorder", "salesorder". Call
            describe_filters("report_template") and check the choices of
            its model_type filter for the full list on this server.
        items: record IDs (of `model_type`) the template must apply to -
            requires model_type.
        enabled: only enabled (true) or disabled (false) templates.
        ordering: field to sort results by ('-' prefix for descending, omit
            it for ascending). Call describe_filters("report_template") and
            check its ordering_fields list for valid values - an
            unrecognized field is silently ignored (no error, no sort)
            rather than rejected.
        filters: additional filter parameters beyond the named arguments
            above - call describe_filters("report_template") to see what's
            available, e.g. filters={"landscape": true}.
        limit: maximum number of results to return - defaults to 100 (the
            maximum) to minimize round trips for large result sets; pass a
            smaller value to page through results in smaller batches.
        offset: pagination offset.
    """
    params = _template_list_params(
        search, model_type, items, enabled, ordering, filters, limit, offset
    )

    return await call_view(
        resolve_view("report.api", "ReportTemplateList"),
        "GET",
        "/api/report/template/",
        query_params=params,
    )


@mcp.tool()
async def get_report_template(
    report_template_id: int, filters: dict[str, Any] | None = None
) -> dict:
    """Get full detail for a single report template by its ID.

    Returns the same object shape as one entry in list_report_templates's
    `results` array. Get a valid ID from list_report_templates (its `pk`
    field) if you don't already have one.

    Args:
        report_template_id: the ReportTemplate's database ID.
        filters: optional-field toggles beyond what's returned by default -
            call describe_filters("report_template") and check its
            optional_fields.

    Raises:
        ToolError: no report template exists with that ID, or the caller
            doesn't have permission to view it.
    """
    return await call_view(
        resolve_view("report.api", "ReportTemplateDetail"),
        "GET",
        f"/api/report/template/{report_template_id}/",
        pk=report_template_id,
        query_params=filters,
    )


@mcp.tool()
async def list_label_templates(
    search: str | None = None,
    model_type: str | None = None,
    items: list[int] | None = None,
    enabled: bool | None = None,
    ordering: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """List label templates (labels rendered for a record, e.g. a stock item).

    Returns a paginated envelope: {count, next, previous, results}. Each
    entry in `results` has the same shape as get_label_template's return
    value - use its `pk` field with get_label_template to fetch full detail
    for one of them. `width`/`height` are the label size in mm.

    To find which labels can be produced for particular records, pass both
    `model_type` and `items`, e.g. model_type="stockitem", items=[5, 6]
    returns only templates whose own filters accept both stock items.

    Args:
        search: free-text search against name/description.
        model_type: only templates for this kind of record - the lowercase
            model class name, e.g. "part", "stockitem", "stocklocation".
            Call describe_filters("label_template") and check the choices
            of its model_type filter for the full list on this server.
        items: record IDs (of `model_type`) the template must apply to -
            requires model_type.
        enabled: only enabled (true) or disabled (false) templates.
        ordering: field to sort results by ('-' prefix for descending, omit
            it for ascending). Call describe_filters("label_template") and
            check its ordering_fields list for valid values - an
            unrecognized field is silently ignored (no error, no sort)
            rather than rejected.
        filters: additional filter parameters beyond the named arguments
            above - call describe_filters("label_template") to see what's
            available.
        limit: maximum number of results to return - defaults to 100 (the
            maximum) to minimize round trips for large result sets; pass a
            smaller value to page through results in smaller batches.
        offset: pagination offset.
    """
    params = _template_list_params(
        search, model_type, items, enabled, ordering, filters, limit, offset
    )

    return await call_view(
        resolve_view("report.api", "LabelTemplateList"),
        "GET",
        "/api/label/template/",
        query_params=params,
    )


@mcp.tool()
async def get_label_template(
    label_template_id: int, filters: dict[str, Any] | None = None
) -> dict:
    """Get full detail for a single label template by its ID.

    Returns the same object shape as one entry in list_label_templates's
    `results` array. Get a valid ID from list_label_templates (its `pk`
    field) if you don't already have one.

    Args:
        label_template_id: the LabelTemplate's database ID.
        filters: optional-field toggles beyond what's returned by default -
            call describe_filters("label_template") and check its
            optional_fields.

    Raises:
        ToolError: no label template exists with that ID, or the caller
            doesn't have permission to view it.
    """
    return await call_view(
        resolve_view("report.api", "LabelTemplateDetail"),
        "GET",
        f"/api/label/template/{label_template_id}/",
        pk=label_template_id,
        query_params=filters,
    )
