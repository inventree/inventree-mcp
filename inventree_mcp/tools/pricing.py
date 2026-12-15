"""MCP tools for querying InvenTree pricing data.

Four kinds of pricing data, each with its own tools:

- Part pricing (get_part_pricing): InvenTree's cached cost/price summary for
  one part - min/max BOM cost, purchase cost, supplier price, internal
  cost, variant cost, sale price and sale history, and an overall range.
- Sale price breaks: the part's selling price at quantity thresholds.
- Internal price breaks: the part's internal (transfer) cost at quantity
  thresholds.
- Supplier price breaks: a supplier part's purchase price at quantity
  thresholds - list by base part to compare suppliers.

Every price is returned as an amount plus its own currency field; amounts
are not converted between currencies.

Version handling: core PR #13034 (API v562, InvenTree 1.7.0) moved the
part pricing views from part.api to a new pricing app with new URLs, and
put the first three kinds behind a new 'pricing' role (previously the
'part' role). The class names didn't change, so each tool resolves its view
from whichever module the running core has - see _pricing_view(). Supplier
price breaks didn't move and follow the 'purchase_order' role.
"""

from __future__ import annotations

from typing import Any

from ..mcp_server import mcp
from ..proxy import call_view
from ..view_resolution import resolve_view, resolve_view_moved
from ._common import build_query_params

# Newest first - see the module docstring.
PRICING_VIEW_MODULES = ("pricing.api", "part.api")

# URL prefixes for the sale/internal price break endpoints, by whether the
# running core has the pricing app.
_PRICE_BREAK_PREFIX = {True: "/api/pricing", False: "/api/part"}


def _pricing_view(class_name: str) -> tuple[type | None, bool]:
    """Resolve a pricing view class from whichever module the running core has.

    Returns:
        (view class or None, whether it came from the newer pricing app) -
        the latter picks the matching URL, which also moved.
    """
    view_cls = resolve_view_moved(class_name, PRICING_VIEW_MODULES)
    in_pricing_app = view_cls is not None and view_cls.__module__ == "pricing.api"
    return view_cls, in_pricing_app


def _part_pricing_path(part_id: int, in_pricing_app: bool) -> str:
    if in_pricing_app:
        return f"/api/pricing/part/{part_id}/"
    return f"/api/part/{part_id}/pricing/"


@mcp.tool()
async def get_part_pricing(part_id: int) -> dict:
    """Get the cached pricing summary for a single part.

    Returns min/max ranges (each an amount, with the summary's `currency`)
    for every pricing source InvenTree tracks: `bom_cost_*` (sum of the
    assembly's BOM), `purchase_cost_*` (historical purchase orders),
    `internal_cost_*` (internal price breaks), `supplier_price_*` (supplier
    price breaks), `variant_cost_*` (the part's variants), `sale_price_*`
    (sale price breaks) and `sale_history_*` (historical sales orders),
    plus manual `override_*` values and the combined `overall_min`/
    `overall_max`. Any of these is null when there's no data for it.

    This is a cache InvenTree recalculates in the background: `updated` is
    when it was last calculated and `scheduled_for_update` whether a
    recalculation is pending. A part that has never been priced returns
    all-null values rather than an error. For the underlying quantity
    breaks, use list_part_sale_price_breaks,
    list_part_internal_price_breaks or list_supplier_price_breaks.

    Args:
        part_id: the Part's database ID (not a pricing record ID).

    Raises:
        ToolError: no part exists with that ID, or the caller doesn't have
            permission to view pricing.
    """
    view_cls, in_pricing_app = _pricing_view("PartPricingDetail")

    return await call_view(
        view_cls,
        "GET",
        _part_pricing_path(part_id, in_pricing_app),
        pk=part_id,
    )


async def _list_part_price_breaks(
    list_class: str,
    url_part: str,
    part: int | None,
    ordering: str | None,
    filters: dict[str, Any] | None,
    limit: int,
    offset: int,
) -> dict:
    base: dict[str, Any] = {}
    if part is not None:
        base["part"] = part
    if ordering is not None:
        base["ordering"] = ordering

    view_cls, in_pricing_app = _pricing_view(list_class)

    return await call_view(
        view_cls,
        "GET",
        f"{_PRICE_BREAK_PREFIX[in_pricing_app]}/{url_part}/",
        query_params=build_query_params(base, filters, limit, offset),
    )


async def _get_part_price_break(
    detail_class: str, url_part: str, price_break_id: int
) -> dict:
    view_cls, in_pricing_app = _pricing_view(detail_class)

    return await call_view(
        view_cls,
        "GET",
        f"{_PRICE_BREAK_PREFIX[in_pricing_app]}/{url_part}/{price_break_id}/",
        pk=price_break_id,
    )


@mcp.tool()
async def list_part_sale_price_breaks(
    part: int | None = None,
    ordering: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """List sale price breaks: a part's selling price at quantity thresholds.

    Returns a paginated envelope: {count, next, previous, results}. Each
    entry has `part`, `quantity` (the minimum quantity the price applies
    from), `price` and `price_currency` - use its `pk` field with
    get_part_sale_price_break to fetch one by ID. Results are ordered by
    quantity unless `ordering` says otherwise.

    Args:
        part: restrict to price breaks for this Part ID.
        ordering: "quantity" or "price" ('-' prefix for descending).
        filters: additional filter parameters beyond the named arguments
            above - call describe_filters("sale_price_break") to see
            what's available.
        limit: maximum number of results to return - defaults to 100 (the
            maximum) to minimize round trips for large result sets; pass a
            smaller value to page through results in smaller batches.
        offset: pagination offset.
    """
    return await _list_part_price_breaks(
        "PartSalePriceList", "sale-price", part, ordering, filters, limit, offset
    )


@mcp.tool()
async def get_part_sale_price_break(price_break_id: int) -> dict:
    """Get a single sale price break by its ID.

    Returns the same object shape as one entry in
    list_part_sale_price_breaks's `results` array.

    Args:
        price_break_id: the sale price break's database ID.

    Raises:
        ToolError: no sale price break exists with that ID, or the caller
            doesn't have permission to view pricing.
    """
    return await _get_part_price_break(
        "PartSalePriceDetail", "sale-price", price_break_id
    )


@mcp.tool()
async def list_part_internal_price_breaks(
    part: int | None = None,
    ordering: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """List internal price breaks: a part's internal cost at quantity thresholds.

    Internal pricing is what a part costs to use within the organization
    (e.g. charged between departments), as opposed to its sale price.

    Returns a paginated envelope: {count, next, previous, results}. Each
    entry has `part`, `quantity` (the minimum quantity the price applies
    from), `price` and `price_currency` - use its `pk` field with
    get_part_internal_price_break to fetch one by ID. Results are ordered
    by quantity unless `ordering` says otherwise.

    Args:
        part: restrict to price breaks for this Part ID.
        ordering: "quantity" or "price" ('-' prefix for descending).
        filters: additional filter parameters beyond the named arguments
            above - call describe_filters("internal_price_break") to see
            what's available.
        limit: maximum number of results to return - defaults to 100 (the
            maximum) to minimize round trips for large result sets; pass a
            smaller value to page through results in smaller batches.
        offset: pagination offset.
    """
    return await _list_part_price_breaks(
        "PartInternalPriceList",
        "internal-price",
        part,
        ordering,
        filters,
        limit,
        offset,
    )


@mcp.tool()
async def get_part_internal_price_break(price_break_id: int) -> dict:
    """Get a single internal price break by its ID.

    Returns the same object shape as one entry in
    list_part_internal_price_breaks's `results` array.

    Args:
        price_break_id: the internal price break's database ID.

    Raises:
        ToolError: no internal price break exists with that ID, or the
            caller doesn't have permission to view pricing.
    """
    return await _get_part_price_break(
        "PartInternalPriceDetail", "internal-price", price_break_id
    )


@mcp.tool()
async def list_supplier_price_breaks(
    part: int | None = None,
    supplier_part: int | None = None,
    supplier: int | None = None,
    search: str | None = None,
    ordering: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """List supplier price breaks: purchase prices at quantity thresholds.

    Each price break belongs to a supplier part (one supplier's offering of
    a part). To compare suppliers for a part, pass `part` - that returns
    every supplier's breaks for it; add filters={"supplier_detail": true}
    to include each supplier's name.

    Returns a paginated envelope: {count, next, previous, results}. Each
    entry has `part` (the SupplierPart ID - not the Part ID), `quantity`
    (the minimum quantity the price applies from), `price` and
    `price_currency` - use its `pk` field with get_supplier_price_break to
    fetch one by ID. Results are ordered by quantity unless `ordering` says
    otherwise.

    Args:
        part: restrict to price breaks for supplier parts of this Part ID.
        supplier_part: restrict to price breaks for this SupplierPart ID.
        supplier: restrict to price breaks from this supplier (Company ID).
        search: free-text search against supplier SKU, supplier name, and
            the part's name/IPN.
        ordering: field to sort results by ('-' prefix for descending), e.g.
            "price". Call describe_filters("supplier_price_break") and check
            its ordering_fields list for valid values - an unrecognized
            field is silently ignored (no error, no sort) rather than
            rejected.
        filters: additional filter parameters beyond the named arguments
            above - call describe_filters("supplier_price_break") to see
            what's available, including optional_fields such as
            part_detail/supplier_detail.
        limit: maximum number of results to return - defaults to 100 (the
            maximum) to minimize round trips for large result sets; pass a
            smaller value to page through results in smaller batches.
        offset: pagination offset.
    """
    base: dict[str, Any] = {}
    if part is not None:
        base["base_part"] = part
    if supplier_part is not None:
        base["part"] = supplier_part
    if supplier is not None:
        base["supplier"] = supplier
    if search is not None:
        base["search"] = search
    if ordering is not None:
        base["ordering"] = ordering

    return await call_view(
        resolve_view("company.api", "SupplierPriceBreakList"),
        "GET",
        "/api/company/price-break/",
        query_params=build_query_params(base, filters, limit, offset),
    )


@mcp.tool()
async def get_supplier_price_break(
    price_break_id: int, filters: dict[str, Any] | None = None
) -> dict:
    """Get a single supplier price break by its ID.

    Returns the same object shape as one entry in list_supplier_price_breaks's
    `results` array.

    Args:
        price_break_id: the supplier price break's database ID.
        filters: optional-field toggles beyond what's returned by default -
            call describe_filters("supplier_price_break") and check its
            optional_fields, e.g. filters={"supplier_detail": true}.

    Raises:
        ToolError: no supplier price break exists with that ID, or the
            caller doesn't have permission to view it.
    """
    return await call_view(
        resolve_view("company.api", "SupplierPriceBreakDetail"),
        "GET",
        f"/api/company/price-break/{price_break_id}/",
        pk=price_break_id,
        query_params=filters,
    )
