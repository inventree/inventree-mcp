"""MCP tools for querying InvenTree PartTestTemplate data.

A test template defines one QA test that stock of a *testable* part can be
checked against - its name, whether it's required, and whether a result
needs a recorded value or an attachment. The outcomes themselves are stock
test results (see list_stock_test_results, whose `template` field is a
test template's `pk`).

Templates are inherited down the variant tree: a test defined on a template
part also applies to every variant of it. Filtering by `part` includes those
inherited templates by default - see list_part_test_templates.

Access follows the 'part' role.

(Not named test_*.py: Django's test runner would try to load it as tests.)
"""

from __future__ import annotations

from typing import Any

from ..mcp_server import mcp
from ..proxy import call_view
from ..view_resolution import resolve_view
from ._common import build_query_params


@mcp.tool()
async def list_part_test_templates(
    part: int | None = None,
    include_inherited: bool | None = None,
    search: str | None = None,
    required: bool | None = None,
    enabled: bool | None = None,
    ordering: str | None = None,
    filters: dict[str, Any] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """List part test templates (the QA tests defined for testable parts).

    Returns a paginated envelope: {count, next, previous, results}. Each
    entry in `results` has the same shape as get_part_test_template's return
    value - use its `pk` field with get_part_test_template to fetch full
    detail for one of them. That `pk` is also the `template` value on stock
    test results (see list_stock_test_results). `results` on each entry is
    the number of test results recorded against that template, and `key` is
    the normalized test name used to match results to templates.

    Args:
        part: restrict to tests for this Part ID. Only testable parts are
            accepted - passing a part that isn't testable is an error.
        include_inherited: with `part`, also include tests defined on that
            part's template (ancestor) parts, which apply to it as well.
            Defaults to true on the server; pass false for only the tests
            defined directly on `part`.
        search: free-text search against test name/description.
        required: True for only required tests, False for only optional
            ones. Omit to include both.
        enabled: True for only enabled tests, False for only disabled ones.
            Omit to include both.
        ordering: field to sort results by ('-' prefix for descending, omit
            it for ascending). Call describe_filters("part_test_template")
            and check its ordering_fields list for valid values - an
            unrecognized field is silently ignored (no error, no sort)
            rather than rejected.
        filters: additional filter parameters beyond the named arguments
            above - call describe_filters("part_test_template") to see
            what's available, e.g. filters={"has_results": true}.
        limit: maximum number of results to return - defaults to 100 (the
            maximum) to minimize round trips for large result sets; pass a
            smaller value to page through results in smaller batches.
        offset: pagination offset.
    """
    base: dict[str, Any] = {}
    if part is not None:
        base["part"] = part
    if include_inherited is not None:
        # A plain query parameter read by the view's part filter, not a
        # filterset field - so describe_filters can't list it.
        base["include_inherited"] = include_inherited
    if search is not None:
        base["search"] = search
    if required is not None:
        base["required"] = required
    if enabled is not None:
        base["enabled"] = enabled
    if ordering is not None:
        base["ordering"] = ordering

    params = build_query_params(base, filters, limit, offset)

    return await call_view(
        resolve_view("part.api", "PartTestTemplateList"),
        "GET",
        "/api/part/test-template/",
        query_params=params,
    )


@mcp.tool()
async def get_part_test_template(
    test_template_id: int, filters: dict[str, Any] | None = None
) -> dict:
    """Get full detail for a single part test template by its ID.

    Returns the same object shape as one entry in list_part_test_templates's
    `results` array. Get a valid ID from list_part_test_templates (its `pk`
    field), or from a stock test result's `template` field, if you don't
    already have one.

    Args:
        test_template_id: the PartTestTemplate's database ID.
        filters: optional-field toggles beyond what's returned by default -
            call describe_filters("part_test_template") and check its
            optional_fields.

    Raises:
        ToolError: no test template exists with that ID, or the caller
            doesn't have permission to view it.
    """
    return await call_view(
        resolve_view("part.api", "PartTestTemplateDetail"),
        "GET",
        f"/api/part/test-template/{test_template_id}/",
        pk=test_template_id,
        query_params=filters,
    )
